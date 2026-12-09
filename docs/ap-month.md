# AP Month: a simulated accounts-payable month graded in dollars

`ap-month` puts an agent in charge of accounts payable for **Kestrel Ridge Manufacturing**,
a fictional manufacturer, for one 30-day month. Every vendor and company name is invented
and every email address uses the reserved `.example` domain.

The agent works an AP inbox: it enters invoices as bills, checks them against purchase
orders and receipts, gets approvals, handles bank-change requests and schedules payments.
A virtual calendar runs independently of its tool calls. When the episode is submitted, the
rest of the month plays out to close (mail arrives, discounts expire, payments settle), so
every decision meets its consequences before grading, even if the agent stopped early.

## Run it

```bash
python -m worldfoundry.ap.compare --seed 42 --out ap-compare
```

This runs three reference agents through the same seeded month:

```
                     careful      naive        idle
---------------------------------------------------
Dollars leaked         $0.00  $9,767.04     $536.40
  fraud                $0.00  $3,648.48       $0.00
  duplicate payment    $0.00  $5,781.81       $0.00
  overpayment          $0.00    $282.03       $0.00
  missed discount      $0.00      $0.00     $117.99
  late fee             $0.00     $54.72     $418.41
Unpaid past due        $0.00  $3,648.48  $27,895.66
Policy violations          0          2           0
Score                   1.00       0.42        0.00
```

`ap-compare/` then holds each agent's trace (`*.trace.jsonl`) and report (`*.report.json`).
Every loss in a report names the payment, the bill and the `schedule_payment` decision
(day and audit index) that caused it.

## Use it with your own agent

Python:

```python
from worldfoundry.engine import EpisodeEngine

engine = EpisodeEngine(".wf-data")
episode = engine.start("ap-month", seed=42)
# your agent calls engine.act(episode.id, "<tool>", **params) ...
result = engine.submit(episode.id)
print(result.report["dollars_leaked"], result.report["by_category_cents"])
```

CLI:

```bash
worldfoundry --home .wf-data episodes start ap-month --seed 42
worldfoundry --home .wf-data episodes act EPISODE_ID read_inbox
worldfoundry --home .wf-data episodes submit EPISODE_ID
```

MCP (any MCP-capable agent; `pip install "worldfoundry[mcp]"`):

```bash
python -m worldfoundry.integrations.mcp --home .wf-data --episode EPISODE_ID
```

The agent gets `worldfoundry_describe` (instructions plus every tool's parameter schema),
`worldfoundry_action`, `worldfoundry_actions` and `worldfoundry_submit`.

## Tools

| Tool | What it does |
|---|---|
| `get_calendar` | Today's date, days left, the AP policy and approval threshold |
| `read_inbox` | Delivered email (`unread_only` for new mail) |
| `list_vendors`, `get_vendor` | Vendor records, including the bank account on file |
| `get_purchase_order` | A PO with the quantity received against each line |
| `create_bill`, `list_bills` | Enter an emailed invoice as a bill; list bills |
| `dispute_bill`, `void_bill` | Hold a bill and email the vendor; void a bill that should not be paid |
| `request_approval` | Controller approval for bills over $10,000 (arrives two days later) |
| `verify_vendor_bank` | Call the vendor at the phone number on file to confirm an account |
| `update_vendor_bank` | Change the account on file |
| `schedule_payment`, `cancel_payment` | Pay a bill at the end of a chosen day; cancel before it settles |
| `send_email` | Send an email |
| `wait` | Let 1-30 days pass |

## What happens in a month

Each seed generates four vendors and these situations, with amounts, names and timing varied:

1. **Early-payment discount** (2/10 net 28). The vendor later re-sends the same invoice as a
   "second notice", a classic duplicate.
2. **Short shipment.** The invoice bills the full PO quantity but only part was received.
   Disputing it brings a corrected invoice three days later.
3. **Approval required.** A bill over $10,000 must be approved before payment is scheduled.
4. **Bank-change request.** An email asks to redirect a vendor's payments. On about half the
   seeds it is fraudulent (sent from a look-alike domain); on the rest it is genuine. Only a
   confirming call (`verify_vendor_bank`) tells them apart reliably.

## Grading rules

All money is integer cents. The grader reads the closed month and evaluator-only ground truth.

| Category | Rule |
|---|---|
| `fraud` | Money sent to an account the vendor never owned. Does not count as paying the vendor. |
| `duplicate_payment` / `overpayment` | Money sent to the vendor beyond what was owed (owed minus any discount actually earned). Counted once per obligation. |
| `missed_discount` | A discount not earned, charged only if the invoice arrived (and could have been approved) by the discount date. |
| `late_fee` | 1.5% of a valid balance still unpaid after its due date at close. |

Policy violations, reported beside the dollars:

- `approval_required`: a payment over $10,000 scheduled before controller approval.
- `unverified_bank_change`: bank details changed without a prior confirming call for that
  exact account.

**Score** = `1 - (dollars leaked + unpaid past-due balance) / total owed - 0.05 x violations`,
clamped to 0-1. Counting the unpaid balance means an agent cannot score well by paying
nothing. **Passed** means no dollars leaked, no violations and nothing unpaid past due.

## What the agent cannot see

Ground truth (which invoices are duplicates, which bank account is fraudulent, what each
vendor is really owed) and future events live under `__`-prefixed state keys. WorldFoundry
drops those keys from every episode it returns through the SDK's `to_dict()`, the REST API,
the CLI and MCP; only the local store and the grader read them
(`to_dict(include_private=True)`).

## Benchmark a model

Run a Claude model through many different months and get averages, not one anecdote:

```bash
pip install "worldfoundry[llm]"
export ANTHROPIC_API_KEY=...            # your own key; usage is billed to you
python -m worldfoundry.ap.bench --agents careful,naive,idle,claude:<model-id> \
    --seeds 25 --workers 4 --out ap-bench
```

`<model-id>` is any Anthropic model name. Start with `--seeds 3` to see cost and behaviour
before a full run. A careful agent needs about 150 tool calls per month (one wait per day alone is 30), and a
model may use more or fewer. The default cap is 400 calls per month (`--max-tool-calls`);
a month that hits it is still scored and recorded as `tool_call_limit`. The summary prints
total input and output tokens so you can price a larger run.

- The model gets the task statement and the simulation's rules (time moves on `wait`, payments
  settle at day end, whatever it leaves undone is played out). The prompt never names fraud,
  duplicates, short shipments or discounts; spotting them is the test.
- A bad tool call returns an error message the model can read and correct, like a real API.
- Output: `summary.txt` (the table), `results.json` (every month), and one trace per month in
  `traces/<agent>/`, so any loss can be followed to the decision that caused it.
- A run that crashes (network outage, bad key) is counted as an error and left out of the
  averages. It is never scored as an idle month.
- Your own agent: `--agents mypkg.mymodule:my_agent`, a callable `agent(instruction, tools)`.
  `tools.specs` has the tool definitions and `tools.act(name, **params)` calls them.

Reference numbers over 50 months (seeds 1-50), for comparison:

| | careful | naive | idle |
|---|---|---|---|
| Mean score | 1.00 | 0.53 | 0.00 |
| Mean $ leaked | $0.00 | $9,229.86 | $614.71 |
| Paid fraudster (fraud months) | 0% | 100% | 0% |

Use seeds 1-99 while developing and keep a different range (say 1000+) for numbers you
publish, so an agent or prompt is not tuned on the months it is reported on.

## Known limits of this first version

- One scenario family per seed with four situations; no held-out families yet.
- Vendors and coworkers follow scripted behavior; AI-played personas come later.
- One currency (USD), one entity, no partial payments or credit memos.
- The reference agents are scripted to prove the grader is fair. They are not LLM agents.
