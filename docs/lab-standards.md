# Building environments to the standard buyers ask for

This page is a working checklist for turning an environment like `ap-month` into something a
team that trains or evaluates agents can use. It says what WorldFoundry checks for you, what
it does not, and what you have to do yourself. It is engineering guidance, not legal advice.

## What a sellable task package contains

`python -m worldfoundry.ap.calibrate ... --export-pack DIR` writes `tasks.jsonl`, one card per
month that passed every gate for the target agent:

| Field | Why a buyer wants it |
|---|---|
| `task_id`, `seed`, `scenario_version` | Reproducible: the same seed rebuilds the same month. |
| `instruction`, `tools` | Exactly what the agent is given, with typed parameters. |
| `success` | One sentence a reviewer can check against the grader. |
| `calibration` | Target agent, rollouts, pass rate, 95% interval, pass@k, the band used. |
| `reference_solver` | A scripted solver passes it, so it is solvable from observations alone. |
| `shortcut_audit` | The shortcut agents that were tried and that none passed it. |
| `synthetic` | Every name, domain and account is invented. |

## The gates, and what checks each

| Gate | Checked by | Status |
|---|---|---|
| **Solvable from observations** | `careful` must be perfect on every month (`audit`, `calibrate`) | Automated |
| **Verifier cannot be gamed** | `audit`: ignore bank changes, dispute everything, pay on the last day, skip approvals, guess by vendor id, random junk calls. Fails (exit 1) if one passes >40% of months | Automated; add an attack whenever you find one |
| **Not trivially passable** | `calibrate` flags months a shortcut passes (`shortcut_solvable_seeds`) and never exports them | Automated |
| **Difficulty fits the target model** | `calibrate`: pass rate and pass@k over K rollouts, band `too_hard` / `calibrated` / `too_easy` (default 20-80%) | Automated; needs your model key |
| **Deterministic and reproducible** | Seeded generation, integer-cent grading, scenario versioning | Automated (tests) |
| **Hidden state stays hidden** | `__`-prefixed state never leaves the engine; tests run random junk calls and scan every observation | Automated |
| **Failures are explainable** | Each loss names the payment, bill and decision that caused it; traces per month | Automated |
| **Diversity** | One scenario family, five situations, shuffled roles | **Gap**: buyers want many families |
| **Expert-built realism** | Roles and rules were written from AP practice, not reviewed by a working AP professional | **Gap**: get an expert to review and sign the task cards |
| **Standard interfaces** | WorldFoundry SDK, CLI, REST and MCP | **Gap**: no Harbor or OpenEnv adapter yet |

### How the audit works

A shortcut agent is a lazy policy. If a lazy policy scores like the careful one, a model
trained here learns the lazy policy. The first audit found that all four shortcuts scored a
perfect 1.00 on 0.10 months. After the fixes in 0.11, the best blind policy ("never touch a
bank change") passes only the months where both requests are fraud (roughly 15-25%), which is
what `calibrate` then excludes.

When you add a situation or change a rule, add the attack that would exploit it to
`worldfoundry/ap/exploits.py` first, watch the audit fail, then fix the grader.

### Reading pass rates honestly

Pass means a perfect month. With 8 rollouts a measured 50% could really be 20% or 80%; the
card carries the interval. Use `calibrate` as a screen, then re-run the sellable months with
more rollouts before quoting a pass rate to anyone. Rates are per target model and per
scenario version; a model update changes them.

## Data and IP hygiene

- **Synthetic only.** Do not put a real company's documents, a real person's data or a
  customer's records into an environment. Every name here is invented and email uses the
  reserved `.example` domain; keep it that way, and keep policy text original rather than
  pasted from a customer's handbook.
- **No scraped replicas.** Do not clone a third-party website or app by crawling it unless
  its terms allow it and you can say so in writing.
- **Own what you sell.** If anyone else writes tasks, rubrics or code, get a written IP
  assignment (or a license that covers resale) before delivery. Buyers ask who authored what.
- **Exclusivity is a term, not a default.** Decide per customer whether a task pack is
  exclusive, for how long, and whether you may reuse the generator. Write it down.
- **Isolation.** Episodes here run in-process against a simulated state and make no network
  calls. If you add tools that reach a real service, you have changed the security story and
  the buyer will ask.
- **Contractors and experts.** If experts review or write tasks, record who, when and under
  what agreement. Do not describe a human review that did not happen.

## Compliance notes to raise with counsel before you sell

- **Export controls.** Public reporting says some US environment vendors have sold to labs
  outside the US. Whether a task pack or generator is controlled depends on facts a lawyer
  should check. Decide your customer screening policy before the first contract.
- **Customer security review.** Delivering files (task cards, a generator) is a lighter review
  than hosting an environment. Hosting usually triggers security questionnaires and, for
  larger buyers, a SOC 2 report. Do not claim a certification you do not hold.
- **Claims.** Quote only measured numbers, with the scenario version, seeds, rollouts and
  model id. "Hard for frontier models" is a claim that needs the calibration file behind it.

## Not covered yet

Statement reconciliation and other task families, held-out private seeds kept off GitHub,
expert-reviewed rubrics, Harbor/OpenEnv adapters, and per-month loss detail in
`results.json`. These are the next things a serious buyer will ask about.
