#!/usr/bin/env python3
"""
fix_and_validate_flow.py — make a Connect export importable, and prove it before you import.

Amazon Connect's import endpoint answers a malformed flow with "Failed to import
flow" and nothing else. That is a bad thing to discover at 11pm before a go-live
because one placeholder ARN was left pointing at UAT.

This does three separable jobs, in this order:

  1. Repair serialisation quirks the exporter introduces.
  2. Substitute environment-specific identifiers from a config file.
  3. Validate the flow as a graph and report every problem at once.

The three are deliberately decoupled. If substitution is partial, validation still
produces a clean report rather than compounding the first failure.

What it will not do: auto-patch a broken NextAction. A dangling reference means
the flow design is wrong, not that the file is formatted wrong, and silently
repointing it at something plausible is how you ship a call path nobody reviewed.

Python 3.8+, standard library only. No AWS credentials, no network calls.

Usage:
    python fix_and_validate_flow.py -i raw.json -c arns.json -o ready.json
    python fix_and_validate_flow.py -i raw.json --validate-only
    python fix_and_validate_flow.py -i raw.json -c arns.json --diff
"""

import argparse
import json
import re
import sys
from collections import deque
from pathlib import Path

__version__ = "1.0.0"

# Connect serialises some booleans as strings. They are syntactically valid JSON
# and semantically wrong, and the importer rejects them. Fixing at the string
# level avoids a parse/re-serialise round trip that can reorder keys and lose
# formatting the reviewer is diffing against.
BOOLEAN_STRING_KEYS = (
    "Enabled", "DisableCancel", "StoreInput", "Encrypted",
    "SecondaryPrompt", "IsPreview",
)

# Connect writes the analytics language as EN_US; the importer requires en-US.
LANGUAGE_PATTERN = re.compile(r'"AnalyticsLanguage"\s*:\s*"([A-Za-z]{2})_([A-Za-z]{2})"')


class FixError(Exception):
    """The input cannot be processed."""


# --------------------------------------------------------------------------
# Stage 1 — repair
# --------------------------------------------------------------------------

def repair_text(raw):
    """Apply string-level repairs. Returns (text, list of what changed)."""
    changes = []
    text = raw

    for key in BOOLEAN_STRING_KEYS:
        pattern = re.compile(r'("%s"\s*:\s*)"(true|false)"' % re.escape(key))
        text, n = pattern.subn(r"\1\2", text)
        if n:
            changes.append(f'unquoted {n} boolean value(s) for "{key}"')

    def lang(match):
        return '"AnalyticsLanguage": "%s-%s"' % (match.group(1).lower(), match.group(2).upper())

    text, n = LANGUAGE_PATTERN.subn(lang, text)
    if n:
        changes.append(f"normalised {n} AnalyticsLanguage value(s) to xx-XX form")

    return text, changes


# --------------------------------------------------------------------------
# Stage 2 — substitution
# --------------------------------------------------------------------------

def load_config(path):
    """Read the ARN config.

    Flat by design: environment promotion should be a one-file change that a
    reviewer can read in full.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except json.JSONDecodeError as exc:
        raise FixError(f"{path} is not valid JSON: {exc}") from exc
    except OSError as exc:
        raise FixError(f"cannot read config {path}: {exc}") from exc

    if not isinstance(cfg, dict):
        raise FixError("config must be a JSON object")
    return cfg


def build_substitutions(cfg):
    """Turn the config into an ordered list of (placeholder, replacement).

    Longest placeholder first, so ACCOUNT_ID_SECONDARY is never half-replaced by
    a rule for ACCOUNT_ID.
    """
    subs = []
    for key, value in cfg.items():
        # Keys starting with an underscore are notes for whoever edits the file.
        if key == "LAMBDAS" or key.startswith("_") or not isinstance(value, str):
            continue
        subs.append((key, value))

    for placeholder, actual in (cfg.get("LAMBDAS") or {}).items():
        subs.append((placeholder, actual))

    subs.sort(key=lambda kv: len(kv[0]), reverse=True)
    return subs


def substitute(text, subs):
    """Replace each placeholder. Returns (text, applied, unused)."""
    applied, unused = [], []
    for placeholder, actual in subs:
        count = text.count(placeholder)
        if count:
            text = text.replace(placeholder, actual)
            applied.append((placeholder, actual, count))
        else:
            unused.append(placeholder)
    return text, applied, unused


def find_remaining_placeholders(text):
    """Spot ALL_CAPS tokens that look like placeholders nobody substituted.

    Heuristic and deliberately noisy on the safe side: a leftover placeholder is
    the single most common cause of a failed import.
    """
    candidates = set(re.findall(r"\b(?:PLACEHOLDER|REPLACE|TODO|XXX)[A-Z0-9_]*\b", text))
    candidates |= {m for m in re.findall(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+){1,}\b", text)
                   if not m.startswith(("AWS_", "LAMBDA_ARN_PREFIX"))}
    # Connect's own vocabulary uses this shape; do not report it.
    known = {
        "NO_MATCHING_CONDITION", "NO_MATCHING_ERROR", "CONNECTION_TIME_LIMIT_EXCEEDED",
        "INVALID_PHONE_NUMBER", "NOT_FOUND", "TEXT_TO_SPEECH", "QUEUE_AT_CAPACITY",
        "NO_MATCHING_CONDITION_ERROR", "EN_US", "US_EAST", "SYSTEM_ERROR",
        "ALREADY_BLOCKED", "ACTIVE", "FROZEN", "BLOCKED", "CUSTOMER_INPUT",
    }
    return sorted(candidates - known)


# --------------------------------------------------------------------------
# Stage 3 — validation
# --------------------------------------------------------------------------

def transition_targets(action):
    """Every (target, label) this action can transition to."""
    out = []
    t = action.get("Transitions") or {}
    if t.get("NextAction"):
        out.append((t["NextAction"], "NextAction"))
    for cond in t.get("Conditions") or []:
        if cond.get("NextAction"):
            out.append((cond["NextAction"], "Condition"))
    for err in t.get("Errors") or []:
        if err.get("NextAction"):
            out.append((err["NextAction"], f"Error:{err.get('ErrorType', '?')}"))
    return out


def validate(flow):
    """Check the flow as a graph. Returns (errors, warnings, stats)."""
    errors, warnings = [], []

    actions = flow.get("Actions")
    if not isinstance(actions, list):
        return ["'Actions' is missing or is not a list"], [], {}

    identifiers = [a.get("Identifier") for a in actions]
    known = set(i for i in identifiers if i)

    missing_ids = sum(1 for i in identifiers if not i)
    if missing_ids:
        errors.append(f"{missing_ids} action(s) have no Identifier")

    duplicates = {i for i in known if identifiers.count(i) > 1}
    for dup in sorted(duplicates):
        errors.append(f"duplicate Identifier: {dup}")

    start = flow.get("StartAction")
    if not start:
        errors.append("no StartAction declared")
    elif start not in known:
        errors.append(f"StartAction {start} is not among the actions")

    # Dangling references — the failure this tool exists to catch.
    for action in actions:
        src = action.get("Identifier", "(unidentified)")
        if not action.get("Type"):
            errors.append(f"action {src} has no Type")
        for target, label in transition_targets(action):
            if target not in known:
                errors.append(f"{src} → {label} points at unknown action {target}")

    # Reachability from the start node.
    if start and start in known:
        by_id = {a.get("Identifier"): a for a in actions if a.get("Identifier")}
        seen, queue = {start}, deque([start])
        while queue:
            current = queue.popleft()
            for target, _ in transition_targets(by_id.get(current, {})):
                if target in known and target not in seen:
                    seen.add(target)
                    queue.append(target)
        for orphan in sorted(known - seen):
            warnings.append(f"unreachable from StartAction: {orphan} "
                            f"({by_id.get(orphan, {}).get('Type', '?')})")

    # A terminal block with no outgoing transition is fine; anything else is not.
    terminal_types = {"DisconnectParticipant", "EndFlowExecution", "TransferToFlow"}
    for action in actions:
        if action.get("Type") in terminal_types:
            continue
        if not transition_targets(action):
            warnings.append(f"{action.get('Identifier')} ({action.get('Type')}) "
                            "has no outgoing transition and is not a terminal block")

    stats = {
        "actions": len(actions),
        "edges": sum(len(transition_targets(a)) for a in actions),
        "reachable": len(seen) if start and start in known else 0,
    }
    return errors, warnings, stats


# --------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------

def process(raw_text, cfg=None):
    """Run repair, substitution and validation. Returns a result dict."""
    text, repairs = repair_text(raw_text)

    applied, unused = [], []
    if cfg:
        text, applied, unused = substitute(text, build_substitutions(cfg))

    try:
        flow = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FixError(f"output is not valid JSON after repair: {exc}") from exc

    errors, warnings, stats = validate(flow)
    leftovers = find_remaining_placeholders(text)

    return {
        "text": json.dumps(flow, indent=2, ensure_ascii=False),
        "flow": flow,
        "repairs": repairs,
        "applied": applied,
        "unused": unused,
        "leftovers": leftovers,
        "errors": errors,
        "warnings": warnings,
        "stats": stats,
    }


def report(result, verbose=True):
    """Print a human report. Returns True when the flow is importable."""
    ok = not result["errors"]

    if verbose:
        for change in result["repairs"]:
            print(f"  fixed    {change}")
        for placeholder, actual, count in result["applied"]:
            shown = actual if len(actual) <= 46 else actual[:43] + "…"
            print(f"  replaced {placeholder} → {shown}  ({count}×)")
        for placeholder in result["unused"]:
            print(f"  unused   config key {placeholder} matched nothing")

    for leftover in result["leftovers"]:
        print(f"  WARN     possible unsubstituted placeholder: {leftover}")
    for warning in result["warnings"]:
        print(f"  WARN     {warning}")
    for error in result["errors"]:
        print(f"  ERROR    {error}")

    s = result["stats"]
    if s:
        print(f"\n  {s['actions']} actions, {s['edges']} transitions, "
              f"{s['reachable']} reachable from start")
    print("  " + ("VALID — safe to import" if ok else "INVALID — do not import"))
    return ok


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Repair, substitute and validate an Amazon Connect contact flow.",
    )
    parser.add_argument("--input", "-i", required=True, help="raw contact-flow export")
    parser.add_argument("--config", "-c", help="ARN substitution config (see arns.json)")
    parser.add_argument("--output", "-o", help="write the import-ready flow here")
    parser.add_argument("--validate-only", action="store_true",
                        help="report only; never write an output file")
    parser.add_argument("--diff", action="store_true",
                        help="show a unified diff of what changed")
    parser.add_argument("--quiet", "-q", action="store_true", help="errors and warnings only")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    try:
        raw = Path(args.input).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"error: cannot read {args.input}: {exc}", file=sys.stderr)
        return 2

    cfg = None
    if args.config:
        try:
            cfg = load_config(args.config)
        except FixError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    try:
        result = process(raw, cfg)
    except FixError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    ok = report(result, verbose=not args.quiet)

    if args.diff:
        import difflib
        diff = difflib.unified_diff(
            raw.splitlines(), result["text"].splitlines(),
            fromfile=args.input, tofile="(processed)", lineterm="", n=2,
        )
        print("\n".join(diff))

    if args.output and not args.validate_only:
        if not ok:
            print("\nrefusing to write an invalid flow; fix the errors above "
                  "or re-run with --validate-only to inspect", file=sys.stderr)
            return 1
        Path(args.output).write_text(result["text"], encoding="utf-8")
        if not args.quiet:
            print(f"  wrote {args.output}")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
