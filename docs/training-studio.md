# WorldFoundry Training Studio

[Open Training Studio](https://worldfoundry-demo.vercel.app/) to run a sample service incident, fulfillment order or invoice review. Each demo uses the same database evaluator as private episodes. The public catalog contains fictional records and its episodes create no persistent runs.

## Create a private experience

1. Open **Workspace** and sign in with a WorldFoundry Supabase Auth account. Create or select a project.
2. In **Business records**, enter a JSON object keyed by case ID or use **Import a Supabase table**. Enter the table, a unique case ID column, and the columns to project. The browser reads tables exposed by the WorldFoundry Data API using the signed-in user's existing grants and row security. Use **Save snapshot** to preserve those records and their source metadata.
3. In **Training experience**, select a snapshot and enter the rules. **Use this template** in the public simulator loads a complete editable example. Publish the experience, select a case, and start an episode.
4. Take decisions and inspect the outcome trace. The project keeps a recent-run history. Publish again with a new snapshot or changed rules to create a new experience ID. Older runs retain their original definition and case.

Dataset snapshots support up to 1,000 cases, 16 KiB per case and 1 MiB per snapshot. API table reads are capped and ordered by the case ID. Prepare a selected sample upstream when a source is larger. Enter only fields the workspace is authorized to retain. Use `public_fields` to control the observation shown to an agent. Workspace owners can read the source snapshot and authored rules.

## SDK and agent loop

Pass the base URL, Supabase publishable key, and a Supabase Auth access token for the project owner. For a session that may expire mid-run, pass a callable supplying the refreshed JWT. The SDK runs on your own computer or server.

```python
import os

from worldfoundry.training import SupabaseTraining, TrainingEnvironment

training = SupabaseTraining(
    os.environ["WORLDFOUNDRY_SUPABASE_URL"],
    os.environ["WORLDFOUNDRY_SUPABASE_PUBLISHABLE_KEY"],
    os.environ["WORLDFOUNDRY_SUPABASE_ACCESS_TOKEN"],
)
records = training.snapshot_table(
    "orders", case_key="case_id", columns=["status", "available", "cutoff"],
)
project_id = os.environ["WORLDFOUNDRY_PROJECT_ID"]
dataset_id = training.create_dataset(
    project_id, "Order snapshot", records, source={"kind": "supabase_table", "table": "orders"},
)
definition = {
    "schema_version": 1,
    "instruction": "Review the order and finish when ready.",
    "public_fields": ["status", "reviewed"],
    "horizon": 3,
    "actions": {
        "review": {"label": "Review order", "effects": [{"set": {"reviewed": True}}]},
        "finish": {"label": "Finish", "terminal": True},
    },
    "goals": [{"when": {"reviewed": True}, "reward": 1, "message": "Order reviewed."}],
}
experience_id = training.publish(project_id, dataset_id, "Order review", definition)
env = TrainingEnvironment(training, experience_id, next(iter(records)))
observation, info = env.reset()
observation, reward, terminated, truncated, info = env.step("review")
observation, reward, terminated, truncated, info = env.step("finish")
trace = training.trace(info["run_id"])
```

The adapter uses the common five-value RL step contract and string action IDs. Wrap it in your trainer's space and action encoding when the trainer expects a Gymnasium class. The observation and available actions let an existing agent interact with the world. Step responses include the reward delta, business cost in integer cents, any policy violation codes, and the outcome trace. Model inference and policy training run in your agent or trainer.

To read from a separate Supabase project, instantiate a source client with that project's URL, publishable key, and authorized user JWT. Run only `snapshot_table` on that client, then save the resulting records with the WorldFoundry client. The browser's direct table form uses the WorldFoundry project. Source tables are read-only inputs and episodes advance their own copies.

## Event logs, timing and rules

Use `records_from_csv(path, case_key=...)` for a case table or `records_from_event_log(rows)` for process logs with a case ID, activity, and timezone-aware timestamp. The event-log adapter groups and sorts records by case, rejects ambiguous same-time transitions, and retains ordered observations under `__recorded_events`. The first activity becomes the initial observation. A rule can reveal `__recorded_next_activity` on an authored decision step. Observed transitions provide replay evidence. Decision alternatives, monetary impact, policy violations and rewards are defined by the experience author.

This preserves the prior Sprint separation between operational records, reviewed transition rules, and evaluator-only evidence. Snapshots are input revisions. An experience binds one snapshot to one rules revision.

- **`public_fields`** identifies top-level state fields visible to the agent. Double-underscore fields are private.
- **`actions`** maps action IDs to labels, optional exact-match `when` guards, ordered `effects`, and an optional `terminal` flag. Keep a reachable finish action for every branch.
- **`effects`** can set fields, copy values from current state, assign `reward`, record `cost_cents`, or add a `policy` code and human-readable `message`.
- **`events`** run after the decision at a specified `at_step`, optionally constrained by `after_action` or `when`. Use these for external updates or deadlines.
- **`goals`** are evaluated after terminal decisions and when the horizon is reached. An explicit finish ends with `terminated`. Reaching the horizon results in `truncated`.

A transition applies decision effects, scheduled events, and terminal goals in that order. All matching rules within a phase read the same state at the start of that phase. Later matched rules override earlier writes to the same field. Supabase commits private steps and their audit entries atomically. Clients can retry a step with the same request UUID. The adapter keeps that UUID if a response is lost.

The original support-desk, AP Month, custom local environment and hosted declarative simulation APIs remain available.
