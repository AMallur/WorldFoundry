# Environment lifecycle: build, ship, use, configure, retire

This is the operating procedure for a client-specific environment built with
`worldfoundry.records`.

## 1. Intake

1. **Agreement first.** A signed data agreement names the systems, fields and date range,
   says whether bundles stay private or may be licensed to third parties, sets retention,
   and says who holds the de-identification key. No records move before it is signed.
2. **Key custody.** The client generates the tenant key and keeps it in their secret
   manager. Preferred pattern: run `ingest` + `deidentify` inside the client's network
   (the CLI or the container) so raw records never leave; only the de-identified record
   set or the profile is handed over.
3. **Mapping.** Write one mapping file per source system. Run `load_records` in strict mode
   until no row is rejected; every rejection names the file, row and reason.

## 2. Build

* `python -m worldfoundry.records build ... --version X.Y.Z`
* Bundles are immutable. Version them by what changed: **major** when tools, the policy
  rule or the grader change (scores are not comparable across majors); **minor** when
  months are added; **patch** for fixes that leave scores comparable.
* The manifest records source-file hashes, ingest counts, the de-identification summary,
  QA results for every month, splits and the expiry date.

## 3. Review

* Every month passed the automated gates or it is not in the bundle (`rejected` lists the
  rest with reasons).
* Have an AP practitioner walk five months per bundle through the reference agent's trace
  (`python -m worldfoundry.ap.compare`-style traces) and sign off in the release notes.
  Automated gates prove the grader is consistent; a practitioner proves it is right.

## 4. Deploy

* **One container per client bundle and split.** `deploy/openenv/Dockerfile` serves a
  bundle over OpenEnv; mount the bundle read-only, run as a non-root user, give the
  container no outbound network, set CPU and memory limits and pin the image by digest.
* Each WebSocket session holds one episode in memory, so scale out by adding instances;
  nothing is shared between sessions.
* Hosted alternative: register the bundle as a WorldFoundry environment resource and run
  episodes through the managed API (see `managed-platform.md`).
* Never serve `holdout`. The OpenEnv server refuses it.

## 5. Use

| Purpose | Split | How |
|---|---|---|
| Baseline an agent | eval | N rollouts per month; report mean score, dollars lost by category, violations, pass rate |
| Train with RL | train | OpenEnv server + TRL / TorchForge / verl; reward is the graded score at episode end, `reward_components` for shaping |
| Supervised fine-tuning | train | `records export --agent careful` or expert traces; keep only `passed` episodes |
| Prove generalization | holdout | run once per release, internally, never share the months |

Calibrate difficulty: tasks that every rollout passes or fails teach nothing. Keep months
where the trained agent's pass rate sits between a few percent and about 70%, and retire
months above that into a regression suite.

## 6. Configure per client

Everything client-specific is in `tenant.json` and the mapping file:

| Need | Setting |
|---|---|
| Their approval limit and lags | `policy.approval_threshold_cents`, `approval_lag_days`, `dispute_reply_days` |
| Their late fee and penalty weight | `policy.late_fee_per_mille`, `policy.violation_penalty` |
| More fraud practice | `min_family_counts.bank_change_fraud` |
| Longer or shorter episodes | `max_invoices_per_month`, `month_days` |
| Real months vs synthetic | `replay_windows`, `synthetic_months` |
| May it be resold | `mode: shareable` + `third_party_use_allowed: true` (needs the client's written permission) |
| How long it lives | `retention_days` (enforced when a bundle loads) |

New edge-case families are new functions in `records/perturb.py`: change the facts on the
`MonthBuilder` and let it recompute truth; add a QA probe if the family invites gaming.

## 7. Monitor

* Re-fit the profile quarterly and compare rates; a large shift means the next bundle
  should be a new minor version.
* Watch the gap between eval and holdout scores; a growing gap means contamination or
  overfitting to the eval months.
* Log every grader dispute (a run the client believes was graded wrongly) and resolve it
  with a test before the next release.

## 8. Retire

1. Bundles stop loading at `expires_at` automatically.
2. Delete the bundle directories, container images and any exported trajectories that
   contain client months.
3. The client deletes the tenant key, which makes every pseudonym permanently unlinkable.
4. Send the client a deletion confirmation listing bundle ids and content hashes from the
   manifests.
