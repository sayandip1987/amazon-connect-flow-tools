#!/usr/bin/env python3
"""
connect_flow_to_drawio.py — render an Amazon Connect contact flow as a draw.io diagram.

Amazon Connect exports a contact flow as a flat list of actions joined by UUID
references. Reviewing one in JSON means tracing NextAction identifiers by hand
across dozens of blocks, which is slow and error-prone in review.

This reads the export and writes a .drawio file you can open directly, or import
into diagrams.net.

Design decisions worth knowing:

  * Positions come from the export's own metadata, not from auto-layout. The
    Connect designer already holds a human-tuned arrangement, and reusing those
    coordinates means the diagram matches what the author sees in the console.
    Auto-layout (Dagre, ELK) was considered and rejected: it reorders blocks and
    makes the two views harder to hold side by side.
  * Coordinates are normalised so the top-left sits at (40, 40). The designer
    canvas allows negative positions, and a diagram that opens off-screen is
    worse than no diagram.
  * An error edge pointing at the same node as the default transition is
    suppressed. Without this, a busy flow renders as spaghetti and the real
    error paths stop standing out.

Python 3.8+, standard library only. No AWS credentials, no network calls.

Usage:
    python connect_flow_to_drawio.py --input flow.json --output flow.drawio
    python connect_flow_to_drawio.py --input flow.json            # writes flow.drawio
    python connect_flow_to_drawio.py --input flow.json --stdout   # XML to stdout
"""

import argparse
import html
import json
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

__version__ = "1.0.0"

# --------------------------------------------------------------------------
# Presentation
# --------------------------------------------------------------------------

# Fill colour by action type. Grouping follows what the block does, so a reader
# can see the shape of a flow before reading a single label.
TYPE_COLOURS = {
    # Configuration — blue
    "UpdateContactRecordingBehavior": "#dae8fc",
    "UpdateContactTextToSpeechVoice": "#dae8fc",
    "UpdateFlowLoggingBehavior": "#dae8fc",
    "UpdateContactTargetQueue": "#dae8fc",
    "UpdateContactEventHooks": "#dae8fc",
    # Lambda — purple
    "InvokeLambdaFunction": "#e1d5e7",
    # Attributes — green
    "UpdateContactAttributes": "#d5e8d4",
    # Branching and interaction — yellow
    "Compare": "#fff2cc",
    "CheckContactAttributes": "#fff2cc",
    "GetParticipantInput": "#fff2cc",
    "GetUserInput": "#fff2cc",
    "MessageParticipant": "#fff2cc",
    "PlayPrompt": "#fff2cc",
    # Loop — orange
    "Loop": "#ffe6cc",
    # Terminal and transfer — red/pink
    "TransferContactToQueue": "#f8cecc",
    "TransferToFlow": "#f8cecc",
    "DisconnectParticipant": "#f8cecc",
    "EndFlowExecution": "#f8cecc",
}
DEFAULT_COLOUR = "#f5f5f5"

STROKE_FOR_FILL = {
    "#dae8fc": "#6c8ebf",
    "#e1d5e7": "#9673a6",
    "#d5e8d4": "#82b366",
    "#fff2cc": "#d6b656",
    "#ffe6cc": "#d79b00",
    "#f8cecc": "#b85450",
    "#f5f5f5": "#666666",
}

# Human labels for the type names Connect uses internally.
TYPE_LABELS = {
    "UpdateContactRecordingBehavior": "Set Recording",
    "UpdateContactTextToSpeechVoice": "Set TTS Voice",
    "UpdateFlowLoggingBehavior": "Set Logging",
    "UpdateContactTargetQueue": "Set Queue",
    "UpdateContactEventHooks": "Set Event Hooks",
    "InvokeLambdaFunction": "Lambda",
    "UpdateContactAttributes": "Set Attributes",
    "CheckContactAttributes": "Check Attributes",
    "GetParticipantInput": "Get Input",
    "GetUserInput": "Get Input",
    "MessageParticipant": "Play Message",
    "PlayPrompt": "Play Prompt",
    "TransferContactToQueue": "Transfer to Queue",
    "TransferToFlow": "Transfer to Flow",
    "DisconnectParticipant": "Disconnect",
    "EndFlowExecution": "End Flow",
    "Compare": "Compare",
    "Loop": "Loop",
}

NODE_W, NODE_H = 190, 70
MARGIN = 40

EDGE_SUCCESS = "edgeStyle=orthogonalEdgeStyle;rounded=1;strokeColor=#82b366;strokeWidth=2;"
EDGE_CONDITION = "edgeStyle=orthogonalEdgeStyle;rounded=1;strokeColor=#d6b656;strokeWidth=2;"
EDGE_ERROR = "edgeStyle=orthogonalEdgeStyle;rounded=1;strokeColor=#b85450;strokeWidth=1;dashed=1;"


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

class FlowParseError(Exception):
    """The input is not a contact flow this tool can read."""


def load_flow(path):
    """Read and minimally validate a contact-flow export."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            flow = json.load(fh)
    except json.JSONDecodeError as exc:
        raise FlowParseError(f"{path} is not valid JSON: {exc}") from exc
    except OSError as exc:
        raise FlowParseError(f"cannot read {path}: {exc}") from exc

    if not isinstance(flow, dict) or "Actions" not in flow:
        raise FlowParseError(
            f"{path} has no 'Actions' key — is this a contact-flow export?"
        )
    if not isinstance(flow["Actions"], list):
        raise FlowParseError("'Actions' must be a list")
    return flow


def action_label(action):
    """A two-line label: the block type, then whatever identifies this instance."""
    a_type = action.get("Type", "Unknown")
    title = TYPE_LABELS.get(a_type, a_type)
    params = action.get("Parameters") or {}

    detail = ""
    if a_type == "InvokeLambdaFunction":
        arn = params.get("LambdaFunctionARN", "")
        detail = arn.split(":function:")[-1] if ":function:" in arn else arn
    elif a_type in ("MessageParticipant", "PlayPrompt"):
        text = (params.get("Text") or params.get("SSML") or "")
        detail = (text[:44] + "…") if len(text) > 45 else text
    elif a_type == "UpdateContactAttributes":
        attrs = params.get("Attributes") or {}
        detail = ", ".join(list(attrs)[:3])
    elif a_type == "CheckContactAttributes":
        detail = params.get("ComparisonValue", "")
    elif a_type == "UpdateContactTargetQueue":
        q = params.get("QueueId", "")
        detail = q.split("/")[-1] if "/" in q else q
    elif a_type == "Loop":
        detail = f"max {params.get('LoopCount', '?')}"

    detail = detail.strip()
    return f"{title}\n{detail}" if detail else title


def positions_from_metadata(flow):
    """Map action identifier to (x, y) using the export's own layout metadata."""
    meta = (flow.get("Metadata") or {}).get("ActionMetadata") or {}
    out = {}
    for ident, entry in meta.items():
        if isinstance(entry, dict) and isinstance(entry.get("position"), dict):
            pos = entry["position"]
            try:
                out[ident] = (float(pos.get("x", 0)), float(pos.get("y", 0)))
            except (TypeError, ValueError):
                continue
    return out


def fallback_grid(identifiers, columns=4):
    """Lay out actions on a grid when the export carries no position metadata.

    Deliberately plain. It exists so a flow without metadata still renders
    something readable, not so it competes with the designer's own layout.
    """
    out = {}
    for i, ident in enumerate(identifiers):
        col, row = i % columns, i // columns
        out[ident] = (col * (NODE_W + 90), row * (NODE_H + 70))
    return out


def normalise(positions):
    """Shift every position so the top-left block sits at (MARGIN, MARGIN)."""
    if not positions:
        return {}
    min_x = min(x for x, _ in positions.values())
    min_y = min(y for _, y in positions.values())
    dx, dy = MARGIN - min_x, MARGIN - min_y
    return {k: (x + dx, y + dy) for k, (x, y) in positions.items()}


def condition_label(condition):
    """Render a transition condition as a short edge label, e.g. a DTMF digit."""
    if not isinstance(condition, dict):
        return ""
    operands = condition.get("Operands") or []
    operator = condition.get("Operator", "")
    if operands:
        joined = ", ".join(str(o) for o in operands)
        return joined if operator in ("Equals", "") else f"{operator} {joined}"
    return operator


def extract_edges(flow):
    """Build the edge list, suppressing error edges that duplicate the default.

    Returns a list of (source, target, style, label).
    """
    edges = []
    for action in flow["Actions"]:
        src = action.get("Identifier")
        transitions = action.get("Transitions") or {}

        default_target = transitions.get("NextAction")
        if default_target:
            edges.append((src, default_target, EDGE_SUCCESS, ""))

        for cond in transitions.get("Conditions") or []:
            target = cond.get("NextAction")
            if target:
                edges.append((src, target, EDGE_CONDITION, condition_label(cond.get("Condition"))))

        for err in transitions.get("Errors") or []:
            target = err.get("NextAction")
            if not target:
                continue
            # An error path that lands where the happy path already lands adds a
            # line and no information.
            if target == default_target:
                continue
            edges.append((src, target, EDGE_ERROR, err.get("ErrorType", "error")))

    return edges


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def build_xml(flow, diagram_name="Contact Flow"):
    """Render the flow as draw.io XML."""
    actions = flow["Actions"]
    identifiers = [a.get("Identifier") for a in actions if a.get("Identifier")]
    known = set(identifiers)

    positions = positions_from_metadata(flow)
    missing = [i for i in identifiers if i not in positions]
    if missing:
        # Partial metadata is worse than none: mixing real and invented
        # coordinates produces a misleading picture, so fall back wholesale.
        positions = fallback_grid(identifiers)
    positions = normalise(positions)

    mxfile = ET.Element("mxfile", {"host": "connect_flow_to_drawio.py", "type": "device"})
    diagram = ET.SubElement(mxfile, "diagram", {"name": diagram_name, "id": "flow"})
    model = ET.SubElement(diagram, "mxGraphModel", {
        "dx": "1200", "dy": "800", "grid": "1", "gridSize": "10",
        "page": "1", "pageWidth": "1654", "pageHeight": "1169",
    })
    root = ET.SubElement(model, "root")
    ET.SubElement(root, "mxCell", {"id": "0"})
    ET.SubElement(root, "mxCell", {"id": "1", "parent": "0"})

    start = flow.get("StartAction")

    for action in actions:
        ident = action.get("Identifier")
        if not ident:
            continue
        fill = TYPE_COLOURS.get(action.get("Type", ""), DEFAULT_COLOUR)
        stroke = STROKE_FOR_FILL.get(fill, "#666666")
        is_start = ident == start
        style = (
            f"rounded=1;whiteSpace=wrap;html=1;fillColor={fill};"
            f"strokeColor={stroke};strokeWidth={'3' if is_start else '1'};"
            "align=center;verticalAlign=middle;fontSize=11;"
        )
        label = action_label(action)
        if is_start:
            label = "▶ START\n" + label

        x, y = positions.get(ident, (MARGIN, MARGIN))
        cell = ET.SubElement(root, "mxCell", {
            "id": ident,
            "value": html.escape(label).replace("\n", "&#10;"),
            "style": style,
            "vertex": "1",
            "parent": "1",
        })
        ET.SubElement(cell, "mxGeometry", {
            "x": str(int(x)), "y": str(int(y)),
            "width": str(NODE_W), "height": str(NODE_H),
            "as": "geometry",
        })

    for i, (src, dst, style, label) in enumerate(extract_edges(flow)):
        # A dangling reference is a real defect; draw nothing rather than
        # inventing a node, and let the validator report it properly.
        if src not in known or dst not in known:
            continue
        cell = ET.SubElement(root, "mxCell", {
            "id": f"edge-{i}",
            "value": html.escape(label or ""),
            "style": style,
            "edge": "1",
            "parent": "1",
            "source": src,
            "target": dst,
        })
        ET.SubElement(cell, "mxGeometry", {"relative": "1", "as": "geometry"})

    xml = ET.tostring(mxfile, encoding="unicode")
    # draw.io reads &#10; as a line break; ElementTree escapes the ampersand.
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + xml.replace("&amp;#10;", "&#10;")


def summarise(flow):
    """Counts worth printing after a conversion."""
    actions = flow["Actions"]
    known = {a.get("Identifier") for a in actions}
    edges = extract_edges(flow)
    dangling = [(s, d) for s, d, _, _ in edges if d not in known]
    types = {}
    for a in actions:
        types[a.get("Type", "Unknown")] = types.get(a.get("Type", "Unknown"), 0) + 1
    return {
        "actions": len(actions),
        "edges": len(edges),
        "dangling": dangling,
        "types": dict(sorted(types.items(), key=lambda kv: -kv[1])),
        "has_positions": bool(positions_from_metadata(flow)),
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Convert an Amazon Connect contact flow to a draw.io diagram.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--input", "-i", required=True, help="contact-flow JSON export")
    parser.add_argument("--output", "-o", help="output .drawio file (default: alongside input)")
    parser.add_argument("--stdout", action="store_true", help="write XML to stdout instead of a file")
    parser.add_argument("--name", default=None, help="diagram name (default: input filename)")
    parser.add_argument("--quiet", "-q", action="store_true", help="suppress the summary")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    try:
        flow = load_flow(args.input)
    except FlowParseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    stats = summarise(flow)
    xml = build_xml(flow, args.name or Path(args.input).stem)

    if args.stdout:
        sys.stdout.write(xml)
    else:
        out = Path(args.output) if args.output else Path(args.input).with_suffix(".drawio")
        out.write_text(xml, encoding="utf-8")
        if not args.quiet:
            print(f"wrote {out}  ({len(xml):,} bytes)")

    if not args.quiet:
        print(f"  actions: {stats['actions']}   edges: {stats['edges']}")
        if not stats["has_positions"]:
            print("  note: no position metadata in the export — used a fallback grid")
        if stats["dangling"]:
            print(f"  warning: {len(stats['dangling'])} transition(s) point at unknown actions;")
            print("           run fix_and_validate_flow.py for the detail")
        top = list(stats["types"].items())[:5]
        print("  block types: " + ", ".join(f"{t}×{n}" for t, n in top))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
