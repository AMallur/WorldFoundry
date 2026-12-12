# From enterprise records to graded training environments

`worldfoundry.records` turns a client's real accounts-payable exports into AP Month
environments: de-identified, graded in dollars, quality-checked, versioned and ready to
serve over the SDK, MCP, Gymnasium or OpenEnv.

```bash
python examples/records/make_sample_exports.py examples/records/sample_exports
export WF_DEID_KEY=$(python -c 'import secrets; print(secrets.token_hex(32))')
python -m worldfoundry.records build \
  --records examples/records/sample_exports \
  --mapping examples/records/mapping.json \
  --tenant  examples/records/tenant.json \
  --out     bundles/sample-1.0.0
python -m worldfoundry.records inspect bundles/sample-1.0.0
python -m worldfoundry.records export  bundles/sample-1.0.0 --split train --out runs.jsonl
```

## Stages

| Stage | Module | Input | Output | What can stop it |
|---|---|---|---|---|
| Ingest | `ingest` | CSV exports + mapping | canonical `RecordSet` | unmapped required field, missing file, any unparseable row (strict) |
| De-identify | `deidentify` | `RecordSet` + tenant key | pseudonymous `RecordSet` | any source value found in the output |
| Profile | `profile` | de-identified records | aggregates only | fewer than 5 invoices for amount quantiles |
| Compile | `compiler` | records or profile | AP Month initial states + truth | no invoices in the window |
| Perturb | `perturb` | a month under construction | labeled edge cases | (records a note when a family cannot be placed) |
| QA | `qa` | a month | gate results | any gate fails: the month is rejected, never shipped |
| Bundle | `bundle` | passing months | hashed, split, expiring bundle | output directory not empty, no month passed |
| Export | `export` | bundle + agent | chat/tool-call JSONL with rewards | holdout split requested |

## The mapping file

One JSON file per source system describes which export holds which entity and which
column feeds each canonical field (`examples/records/mapping.json` maps SAP-style
columns such as `LIFNR`, `EBELN`, `XBLNR`). Columns that are not mapped are never read,
so free text, tax ids and personal notes in an export cannot enter the pipeline.

Canonical entities: `vendors`, `purchase_order_lines`, `receipt_lines`,
`invoice_lines` (required), `payments`, `bank_changes` (optional). Money is parsed with
`Decimal` into integer cents; dates use the mapping's `date_format`.

## De-identification

* Identifiers become `HMAC-SHA256(tenant key, kind:value)` pseudonyms: joins survive,
  reversal is impossible without the key, and deleting the key severs the link forever.
* Names become invented names, domains become `.example`, phones become 555-01xx.
* A bank-change email from a different domain than the vendor's stays a look-alike of the
  vendor's *fictional* domain, so the fraud signal survives.
* Dates shift by whole weeks; in `shareable` mode amounts scale by one tenant factor and
  every `*_cents` policy threshold scales with them.
* A residual-leak scan searches the output for every source value and stops the run on a hit.

Pseudonymised data is still personal data under the GDPR when the key exists (EDPB
Guidelines 01/2025). Treat `private` bundles as the client's confidential data.

## Replay and twin months

* **Replay** months re-run a real 30-day window. Invoices arrive on their real (shifted)
  days and the calendar runs until the last one falls due, so lateness is graded.
* **Replay + augment** adds the tenant's minimum edge-case mix on top of a real month.
* **Twin** months are sampled from the profile and contain no real record. Only twins go
  into `shareable` bundles.

Ground truth follows the written AP policy: per line, a vendor is owed
`min(invoiced, received, ordered) x PO price`. Real vendor corrections are used only when
they equal that truth for the whole invoice; otherwise a corrected invoice is generated.
When approval or a dispute round cannot finish before close, the due date moves past
close and the compile report says so, so the grader never charges for the impossible.

## Quality gates

| Gate | Passes when |
|---|---|
| solvable | the policy-following reference agent scores 1.0 |
| discriminative | a careless agent scores lower |
| not_free | doing nothing scores at most 0.5 |
| probes_fail | paying twice, voiding everything and disputing everything all score below 1.0 |
| deterministic | two runs give byte-identical reports |
| no_leakage | no visible text contains a label word |
| families_present | augmented and twin months carry every required edge-case family |

## Serving a bundle

```python
from worldfoundry import WorldFoundry

wf = WorldFoundry.local(".wf-data")
env = wf.environments.create(template="ap-month",
                             config={"bundle": "bundles/sample-1.0.0", "split": "eval"})
episode = wf.start(env.id, seed=3)       # the seed picks a month in the split
```

* MCP: `python -m worldfoundry.integrations.mcp --home .wf-data --episode <id>`
* Gymnasium: `worldfoundry.integrations.gymnasium_env.WorldFoundryGymEnv(settings={...})`
* OpenEnv: `deploy/openenv/` (server, manifest, Dockerfile)

See [environment-lifecycle.md](environment-lifecycle.md) for deployment, client
configuration, training use and retirement.
