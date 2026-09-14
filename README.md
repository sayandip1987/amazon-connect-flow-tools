# Amazon Connect Contact-Flow Tooling

A set of Python utilities for Amazon Connect contact-flow JSON — visualises flows as draw.io diagrams, fixes ARN substitutions, and validates before import. Built from real fintech IVR production work and used per-deploy across UAT → Prod promotion.

> Build effort: ~8–9 hours, single owner, AI-assisted
> Internal-team users: ~25–30 contact-centre and IVR ops engineers
> Stack: Python 3.8+ stdlib only — no `pip install`, no AWS credentials required

## The Problem

Amazon Connect exports contact flows as opaque JSON blobs. Working with them in a team is painful:

| Pain Point | Impact |
|---|---|
| No visual diff | Can't see what changed between two versions without re-importing |
| Hardcoded ARNs | Flows exported from UAT break on import to Prod — every ARN is environment-specific |
| No pre-import validation | Broken `NextAction` references only surface after a failed import with a generic error |
| Sensitive data in exports | Raw JSON contains AWS account ID, instance ID, Lambda ARNs — not safe to commit or share |

These tools fix all four, using only Python's stdlib.

## Real-World Use Cases (Production Card-Management IVR)

The toolkit was built and validated on a production fintech card-management IVR handling thousands of daily calls. Documented patterns:

**Card Block / Hotlist** — "My card has been stolen — block it immediately"

```
ANI Lookup Lambda → Card Status Check → Block & Replace Lambda → Confirm → Disconnect
                                                              ↘ [error] → Transfer to Agent
```

The `GetCardStatus` Lambda can return `ALREADY_BLOCKED`, `ACTIVE`, or error — each maps to a different `CheckContactAttributes` branch. Without draw.io visualisation, reviewing this logic in JSON is nearly impossible.

**Card Freeze / Unfreeze** — "I'm travelling — freeze my card for two weeks"

```
Main Menu [DTMF 1] → Sub-menu: [1] Block+Replace      [2] Freeze
                              ↓                          ↓
                        ivr-block-replace          ivr-freeze-card
```

Both paths share a preceding `GetCardStatus` Lambda. The visualiser makes the shared node immediately obvious; in raw JSON you'd have to trace `NextAction` UUIDs manually across 73 action blocks.

**Payment Collection / Balance Enquiry** — "What's my minimum payment due?"

```
Main Menu [DTMF 2] → Transfer to Payment Queue
                    ├── [capacity available] → Agent
                    └── [at capacity / error] → Offline message → Disconnect
```

**Caller Authentication (ANI + MFA)** — Two-path system:

```
ANI Lookup Lambda
├── [matched]     → SSN Verify loop (×2)                              → Auth Success
├── [not matched] → MFA loop: phone + card + SSN (×2 each)            → Auth Success
└── [error]       → Offline message → Disconnect
```

Amazon Connect implements retry loops via a `Loop` action block with a counter. In JSON, this is a numeric count increment buried in contact attributes — the draw.io converter renders the loop arrow back to the entry point so it's immediately clear.

**Agent Transfer with Queue Fallback** — DTMF 0 → main customer-service queue. `UpdateContactTargetQueue` (set destination) → `TransferContactToQueue` (initiate transfer) → error path plays "agents offline" → Disconnect. **Trade-off documented:** setting the queue in a separate block (vs. hardcoding in the transfer block) allows the same transfer block to be reused across multiple sub-menus by updating the queue attribute upstream — reduces duplicated blocks in large flows.

## Tools

### 1. `connect_flow_to_drawio.py` — Visualise any flow instantly

Converts an Amazon Connect contact-flow JSON into a fully laid-out draw.io diagram, using x/y coordinates already embedded in Connect's export metadata.

```bash
python connect_flow_to_drawio.py \
  --input my_flow.json \
  --output my_flow.drawio
```

**Design decisions:**

- **Positions from metadata, not auto-layout** — Connect's designer already has a human-tuned layout. Reusing those coordinates means the diagram matches exactly what you see in the designer.
- **Coordinate normalisation** — raw Connect positions can be negative (designer allows negative canvas). Script normalises so `min(x, y) ≥ 40`, keeping the diagram entirely visible on open.
- **Edge suppression** — when a `NoMatchingError` transition points to the same node as the default `NextAction`, the error edge is suppressed. Without this, busy flows render as spaghetti.

**Trade-off:** Auto-layout (Dagre/ELK) was considered but rejected — it would reorder blocks away from the designer's layout, making the two views harder to compare mentally.

**Block colour legend:**

| Colour | Block types |
|---|---|
| 🔵 Blue | Set Logging, Set TTS Voice, Set Recording, Set Queue |
| 🟣 Purple | Lambda invocations |
| 🟢 Green | Update Contact Attributes |
| 🟡 Yellow | Check Attributes, Play Message, Get Participant Input |
| 🟠 Orange | Loop |
| 🔴 Red/Pink | Transfer to Queue, Disconnect |

Edge styles: solid green = success path · yellow = DTMF condition with digit label · dashed red = error path.

### 2. `fix_and_validate_flow.py` — Fix, substitute, and validate before import

Takes a raw Connect export and produces an import-ready JSON.

```bash
python fix_and_validate_flow.py \
  --input raw_export.json \
  --config arns.json \
  --output ready_to_import.json
```

**What it fixes (with rationale):**

| Issue | Root cause | Fix |
|---|---|---|
| `"Enabled": "true"` (string) | Connect sometimes serialises booleans as strings | Regex replace before JSON parse |
| `"AnalyticsLanguage": "EN_US"` | Connect requires lowercase-hyphen format `en-US` | String replacement |
| Placeholder ARNs | Flows exported with environment-specific ARNs that break on import elsewhere | Config-driven substitution |
| Broken `NextAction` refs | Manual edits or copy-paste leave dangling references | Full graph traversal validation |

**Design decisions:**

- **Config-driven substitution (not hardcoded)** — ARNs differ between dev/UAT/prod. JSON config makes environment promotion a one-file change.
- **Regex before JSON parse** — boolean strings (`"true"`) are invalid JSON semantically but valid syntactically. Fixing at the string level avoids re-serialising and risking format loss.
- **Validation as a separate pass** — decoupling substitution from validation gives a clean error report even if substitution was partial. Hard-learned from import failures with generic error messages.

**Trade-off:** The script reports missing actions but does not auto-patch them. Auto-patching would be unsafe — broken references indicate a flow design error, not a formatting one.

**`arns.json` config format:**

```json
{
  "ACCOUNT_ID": "111122223333",
  "REGION": "us-west-2",
  "INSTANCE_ID": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
  "QUEUE_ID": "yyyyyyyy-yyyy-yyyy-yyyy-yyyyyyyyyyyy",
  "LAMBDAS": {
    "PLACEHOLDER_NAME": "actual-lambda-function-name"
  }
}
```

## Example: Card-Management IVR Architecture (sanitised)

[`examples/card_management_ivr.json`](examples/card_management_ivr.json) is a
sanitised, reduced version of the production IVR described above — **31 actions,
58 transitions**, covering every path in the diagram below with no real account
IDs, instance IDs or ARNs in it. The production flow it was reduced from runs to
73 actions and 172 edges; that flow is not published.

The example is also the test fixture, so a change that breaks it breaks the build.

```bash
python3 connect_flow_to_drawio.py -i examples/card_management_ivr.json -o ivr.drawio
python3 fix_and_validate_flow.py  -i examples/card_management_ivr.json -c arns.json -o ready.json
```

```
Entry
└── Set Logging → Set TTS → Set Recording → Set Queue (Customer Service)
    └── Lambda: ANI Lookup
        ├── [ANI matched]    → SSN Verify loop (×2 attempts)
        │                     └── [verified] → Auth Success → Main Menu
        ├── [ANI not matched]→ MFA: phone + card + SSN (×2 each)
        │                     └── [verified] → Auth Success → Main Menu
        └── [Lambda error]   → Offline Message → Disconnect

Main Menu (DTMF)
├── [1] Card Self-Service Sub-Menu
│   ├── [1] Get Card Status → Block & Replace Lambda → Confirm → Disconnect
│   └── [2] Get Card Status → Freeze Card Lambda    → Confirm → Disconnect
├── [2] Payments → Transfer to Payment Queue → Agent
│   └── [queue error / at capacity] → Offline Message → Disconnect
└── [0] Speak to Agent → Transfer to Customer Service Queue
    └── [error] → Offline Message → Disconnect
```

**Lambda functions:**

| Function | Purpose |
|---|---|
| `ani-lookup` | Identifies caller by phone number, returns customer profile |
| `verify-ssn` | Validates last-4 SSN against customer record |
| `multi-factor-validate` | Full MFA — validates phone + card + SSN |
| `get-card-status` | Returns current card state (`ACTIVE`, `FROZEN`, `BLOCKED`) |
| `freeze-card` | Temporarily suspends card |
| `block-replace-card` | Permanently blocks card and triggers replacement |

## Tests

```bash
python3 test/test_tools.py
# 35 tests, standard library only, no network
```

Covering: XML well-formedness, one node per action, coordinate normalisation from
negative designer positions, error-edge suppression, DTMF condition labelling,
the no-metadata fallback, boolean and language repair, substitution ordering,
dangling references, duplicate identifiers, unreachable blocks, and the refusal
to write an invalid flow.

## Performance

Measured against the sanitised 31-action example, and previously against the
73-action, 172-edge production flow (65 KB JSON):

- `connect_flow_to_drawio.py` — well under a second; output is ~23 KB XML for the
  example, ~69 KB for the production flow
- `fix_and_validate_flow.py` — well under a second including full graph validation
- Both are O(n) in the number of actions; there are no exponential edge cases

## Known Limitations

| Limitation | Reason not yet solved |
|---|---|
| No auto-layout fallback for flows without position metadata | Flows created pre-2020 or via API may lack `ActionMetadata.position` |
| No multi-module flow support | Connect module flows have a different JSON schema |
| draw.io output is static | Interactive filtering ("show only error paths") would need a web frontend |
| ARN config is flat | Flows with multiple queues need multiple `QUEUE_ID` entries |

## Why this exists

Amazon Connect is widely used in fintech, healthtech, and enterprise contact-centres — but developer tooling around it is sparse. The motivation came directly from production pain: a failed import at 11pm before a go-live with a generic "Failed to import flow" error caused by a single placeholder ARN; a code review where the only answer to "what does this flow do?" was "import it and look"; ARN-hunting across three environments before every deployment.

---


## Repo layout

```
amazon-connect-flow-tools/
├── connect_flow_to_drawio.py      flow JSON → draw.io diagram
├── fix_and_validate_flow.py       repair → substitute → validate
├── arns.json                      config template; copy per environment
├── examples/
│   └── card_management_ivr.json   sanitised 31-action IVR, also the test fixture
├── test/test_tools.py             35 tests, stdlib only
└── README.md, LICENSE
```

## Requirements

Python 3.8 or later. Nothing else — no `pip install`, no `boto3`, no AWS
credentials, no network access. That is deliberate: these run in CI and on
locked-down laptops, and a tool that needs credentials to read a JSON file is a
tool people stop using.

## License

MIT — see [LICENSE](LICENSE).
