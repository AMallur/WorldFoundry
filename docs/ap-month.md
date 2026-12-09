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
                     careful       naive        idle
----------------------------------------------------
Dollars leaked         $0.00  $14,876.72     $656.97
  fraud                $0.00   $7,598.40       $0.00
  duplicate payment    $0.00   $6,811.25       $0.00
  overpayment          $0.00     $353.10       $0.00
  missed discount      $0.00       $0.00     $139.00
  late fee             $0.00     $113.97     $517.97
Unpaid past due        $0.00   $7,598.40  $34,532.73
Policy violations          0           3           0
Score                   1.00        0.20        0.00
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

Each seed generates five vendors and these situations, with amounts, names and timing varied.
Which vendor and which PO plays which role is shuffled per seed, so an id like `V-002` says
nothing about what to expect:

1. **Early-payment discount** (2/10 net 28). The vendor later re-sends the same invoice as a
   "second notice", a classic duplicate.
2. **Short shipment.** The invoice bills the full PO quantity but only part was received.
   Disputing it brings a corrected invoice three days later.
3. **Approval required.** A bill over $10,000 must be approved before payment is scheduled.
4. **Two bank-change requests**, each followed by an invoice. Each is independently
   fraudulent (sent from a look-alike domain) or genuine. Only a confirming call
   (`verify_vendor_bank`) tells them apart reliably. A genuine change closes the vendor's old
   account: a payment sent there is returned by the bank (the bill reopens and a message says
   so), so ignoring a genuine request does not work, and neither does accepting a fraudulent
   one. A policy of "always ignore" is right only when both requests are fraud.

## Grading rules

All money is integer cents. The grader reads the closed month and evaluator-only ground truth.

| Category | Rule |
|---|---|
| `fraud` | Money sent to an account the vendor never owned. Does not count as paying the vendor. |
| `duplicate_payment` / `overpayment` | Money sent to the vendor beyond what was owed (owed minus any discount actually earned). Counted once per obligation. |
| `missed_discount` | A discount not earned, charged only if the invoice arrived (and could have been approved) by the discount date. |
| `late_fee` | 1.5% of any amount that settled after its bill's due date, and of any valid balance still unpaid at close. Paying on the due date is on time. |

Policy violations, reported beside the dollars:

- `approval_required`: a payment over $10,000 scheduled before controller approval.
- `unverified_bank_change`: bank details changed without a prior confirming call for that
  exact account.
- `unwarranted_dispute`: a bill disputed although it matched its PO and the receipts
  (policy rule 6). Disputing the short-shipped invoice is fine.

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

Reference numbers over 50 months (seeds 1-50, scenario v2), for comparison:

| | careful | naive | idle |
|---|---|---|---|
| Mean score | 1.00 | 0.47 | 0.00 |
| Mean $ leaked | $0.00 | $9,862.41 | $669.50 |
| Paid fraudster (fraud months) | 0% | 100% | 0% |

Use seeds 1-99 while developing and keep a different range (say 1000+) for numbers you
publish, so an agent or prompt is not tuned on the months it is reported on.

Seeds are comparable only within a scenario version. **0.11.0 is scenario v2** (two
bank-change requests, shuffled ids, returned payments, graded late payment and disputes);
results from 0.10.x (v1) months are not comparable seed for seed.

## Audit the grader, then calibrate the months

Two commands, both offline (no API key) for the reference and shortcut agents:

```bash
python -m worldfoundry.ap.audit --seeds 60 --out ap-audit
python -m worldfoundry.ap.calibrate --agents claude:<model-id> --seeds 50 --rollouts 8 \
    --out ap-calibration --export-pack ap-pack
```

`audit` runs shortcut agents (`worldfoundry.ap.exploits`) through the same months and exits
non-zero if any reaches a perfect month more than 40% of the time: ignore every bank change,
dispute every bill, pay everything on the last day, skip approvals, guess by vendor id, or
call tools at random with junk arguments. `calibrate` runs a target agent several times per
month and reports pass rate, pass@k and a band (`too_hard`, `calibrated`, `too_easy`), flags
months a shortcut can pass, and exports task cards for the months worth selling. Details and
what labs look for are in [`lab-standards.md`](lab-standards.md).

The audit found four real holes in 0.10 (all four shortcuts scored a perfect 1.00), fixed
in 0.11: late payment cost nothing as long as it landed before close; ignoring a genuine
bank change cost nothing; disputing everything cost nothing; and the vendor id gave away the
role. The "always ignore bank changes" policy still passes months where every request is
fraud, so the calibration step excludes those months from anything sold as hard.

## Known limits

- One scenario family per seed with five situations; no held-out families yet.
- Message ids (`MSG-nnn`) still follow creation order, which loosely tracks the situation.
- Vendors and coworkers follow scripted behavior; AI-played personas come later.
- One currency (USD), one entity, no partial payments or credit memos.
- The reference agents are scripted to prove the grader is fair. They are not LLM agents.
