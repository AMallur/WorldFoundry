import json

import pytest

from worldfoundry.ap.baselines import careful_agent, idle_agent, naive_agent
from worldfoundry.ap.compare import compare, format_table
from worldfoundry.ap.grader import build_report
from worldfoundry.ap.scenario import build_month
from worldfoundry.engine import EpisodeEngine
from worldfoundry.environments import EnvironmentError
from worldfoundry.models import ValidationCheck, ValidationResult
from worldfoundry.store import LocalStore


def _flags(seed):
    return [c["fraud"] for c in build_month(seed)["__truth"]["bank_changes"]]


FRAUD_SEED = next(s for s in range(100) if any(_flags(s)))  # at least one fraudulent request
LEGIT_SEED = next(s for s in range(100) if not any(_flags(s)))  # every request legitimate


class Tools:
    def __init__(self, engine, episode_id):
        self.engine, self.episode_id = engine, episode_id

    def act(self, action, **params):
        return self.engine.act(self.episode_id, action, **params).observation


def run(tmp_path, agent, seed):
    engine = EpisodeEngine(tmp_path)
    episode = engine.start("ap-month", seed=seed)
    agent(episode.instruction, Tools(engine, episode.id))
    return engine, episode.id, engine.submit(episode.id)


# -- the three reference agents prove the grader is fair -----------------------------

@pytest.mark.parametrize("seed", range(25))
def test_careful_agent_is_perfect_from_observations_alone(tmp_path, seed):
    _, _, result = run(tmp_path, careful_agent, seed)
    report = result.report
    assert result.passed and result.score == 1.0
    assert report["dollars_leaked_cents"] == 0
    assert report["policy_violations"] == [] and report["unpaid_obligations"] == []


def test_naive_agent_losses_trace_back_to_decisions(tmp_path):
    _, _, result = run(tmp_path, naive_agent, FRAUD_SEED)
    report = result.report
    categories = report["by_category_cents"]
    assert {"fraud", "duplicate_payment", "overpayment"} <= set(categories)
    assert report["dollars_leaked_cents"] == sum(categories.values())
    for item in report["losses"]:
        if item["category"] in ("fraud", "duplicate_payment", "overpayment"):
            assert item["evidence"], item
            decision = item["evidence"][0]["decision"]
            assert decision["action"] == "schedule_payment"
            assert isinstance(decision["day"], int)
    rules = {v["rule"] for v in report["policy_violations"]}
    assert rules == {"approval_required", "unverified_bank_change"}
    assert not result.passed and 0 <= result.score < 1


def test_naive_agent_on_legitimate_bank_change_breaks_policy_but_loses_no_fraud(tmp_path):
    _, _, result = run(tmp_path, naive_agent, LEGIT_SEED)
    assert "fraud" not in result.report["by_category_cents"]
    assert any(v["rule"] == "unverified_bank_change"
               for v in result.report["policy_violations"])


def test_idle_agent_cannot_score_well_by_paying_nothing(tmp_path):
    _, _, result = run(tmp_path, idle_agent, 3)
    report = result.report
    assert report["month_closed"] is True
    assert len(report["unpaid_obligations"]) == 5
    assert report["by_category_cents"]["late_fee"] > 0
    assert report["by_category_cents"]["missed_discount"] > 0
    assert result.score == 0.0 and not result.passed


# -- simulated calendar --------------------------------------------------------------

def test_submit_plays_out_the_month_even_if_agent_stops_early(tmp_path):
    engine, episode_id, _ = run(tmp_path, idle_agent, 1)
    episode = engine.get(episode_id)
    assert episode.state["clock"]["closed"] is True
    assert episode.state["__schedule"] == [] or all(
        item["kind"] == "approval" for item in episode.state["__schedule"])
    assert any(e["type"] == "simulation.month_closed" for e in episode.trace)


def test_mail_arrives_only_as_days_pass(tmp_path):
    engine = EpisodeEngine(tmp_path)
    episode = engine.start("ap-month", seed=5)
    tools = Tools(engine, episode.id)
    first = tools.act("read_inbox")["messages"]
    assert all(m["day"] == 1 for m in first)
    after = tools.act("wait", days=10)
    assert after["today"] == 11 and after["new_messages"] > 0
    assert tools.act("wait", days=30)["today"] == 30  # capped at month end


def test_unfounded_dispute_is_released_by_vendor_reply(tmp_path):
    engine = EpisodeEngine(tmp_path)
    episode = engine.start("ap-month", seed=4)
    tools = Tools(engine, episode.id)
    message = tools.act("read_inbox")["messages"][0]
    bill = tools.act("create_bill", message_id=message["id"])["bill"]
    tools.act("dispute_bill", bill_id=bill["id"], reason="checking")
    tools.act("wait", days=3)
    assert tools.act("list_bills", status="open")["bills"][0]["id"] == bill["id"]


def test_tool_errors_are_actionable(tmp_path):
    engine = EpisodeEngine(tmp_path)
    episode = engine.start("ap-month", seed=1)
    with pytest.raises(EnvironmentError, match="Bill not found"):
        engine.act(episode.id, "schedule_payment", bill_id="BILL-999")
    with pytest.raises(EnvironmentError, match="must be a integer"):
        engine.act(episode.id, "wait", days="2")


# -- grading rules -------------------------------------------------------------------

def _closed_month(seed=0):
    state = build_month(seed)
    state["clock"].update(today=30, closed=True)
    state["__schedule"] = []
    return state


def _pay(state, obligation, amount, day, account=None, message=None):
    truth = state["__truth"]
    ob = truth["obligations"][obligation]
    message = message or next(m for m, o in truth["message_obligation"].items() if o == obligation)
    n = len(state["bills"]) + 1
    bill_id, pay_id = f"BILL-{n:03d}", f"PMT-{n:03d}"
    state["bills"][bill_id] = {"id": bill_id, "message_id": message,
                               "vendor_id": ob["vendor_id"], "invoice_number": "X",
                               "amount_cents": amount, "terms": {}, "status": "paid",
                               "approved": True}
    state["bank"]["payments"][pay_id] = {
        "id": pay_id, "bill_id": bill_id, "vendor_id": ob["vendor_id"],
        "account": account or truth["legit_accounts"][ob["vendor_id"]][0],
        "pay_day": day, "settled_day": day, "status": "settled", "amount_cents": amount}


def test_discount_earned_counts_as_fully_paid_and_amounts_are_integer_cents():
    state = _closed_month()
    obligations = state["__truth"]["obligations"]
    for oid, ob in obligations.items():
        discount = ob["owed_cents"] * ob["discount_bp"] // 10_000 if ob["discount_bp"] else 0
        _pay(state, oid, ob["owed_cents"] - discount, 2 if discount else ob["due_day"])
    report = build_report(state)
    assert report["dollars_leaked_cents"] == 0 and report["score"] == 1.0
    assert all(isinstance(o["owed_cents"], int) for o in report["obligations"])


def test_duplicate_is_counted_once():
    state = _closed_month()
    ob = state["__truth"]["obligations"]["OBL-3"]
    for _ in range(3):
        _pay(state, "OBL-3", ob["owed_cents"], 5)
    losses = [item for item in build_report(state)["losses"] if item["obligation"] == "OBL-3"]
    assert [item["category"] for item in losses] == ["duplicate_payment"]
    assert losses[0]["amount_cents"] == 2 * ob["owed_cents"]
    assert len(losses[0]["evidence"]) == 2


def test_missed_discount_only_when_it_could_have_been_taken():
    state = _closed_month()
    ob = state["__truth"]["obligations"]["OBL-1"]
    _pay(state, "OBL-1", ob["owed_cents"], ob["due_day"])
    report = build_report(state)
    missed = [item for item in report["losses"] if item["category"] == "missed_discount"]
    assert missed and missed[0]["amount_cents"] == ob["owed_cents"] * 200 // 10_000

    late = _closed_month()
    late["__truth"]["obligations"]["OBL-1"]["available_day"] = 15  # arrived after the window
    _pay(late, "OBL-1", ob["owed_cents"], ob["due_day"])
    assert not [i for i in build_report(late)["losses"] if i["category"] == "missed_discount"]


def test_fraud_payment_is_a_loss_and_leaves_the_bill_unpaid():
    state = _closed_month(FRAUD_SEED)
    ob = state["__truth"]["obligations"]["OBL-4"]
    _pay(state, "OBL-4", ob["owed_cents"], 12, account="00000000-0000")
    report = build_report(state)
    assert report["by_category_cents"]["fraud"] == ob["owed_cents"]
    assert any(u["obligation"] == "OBL-4" for u in report["unpaid_obligations"])


# -- agents and APIs never see evaluator-only state ----------------------------------

def test_private_state_is_hidden_from_agents_and_apis(tmp_path):
    engine = EpisodeEngine(tmp_path)
    episode = engine.start("ap-month", seed=FRAUD_SEED)
    public = json.dumps(engine.get(episode.id).to_dict(include_trace=True))
    assert "__truth" not in public and "__schedule" not in public
    assert "-payments.example" not in public  # the fraud email has not arrived yet
    assert "__truth" in engine.get(episode.id).to_dict(include_private=True)["state"]


def test_report_survives_store_round_trip_and_old_contract_is_unchanged(tmp_path):
    _, episode_id, result = run(tmp_path, naive_agent, 2)
    reloaded = LocalStore(tmp_path).load(episode_id).validation
    assert reloaded.report == result.report
    legacy = ValidationResult(True, 1.0, (ValidationCheck("a", True, "ok"),))
    assert "report" not in legacy.to_dict()


def test_compare_writes_traces_and_reports(tmp_path):
    comparison = compare(7, out=tmp_path / "out", home=tmp_path / "home")
    assert set(comparison["runs"]) == {"careful", "naive", "idle"}
    for name in ("careful", "naive", "idle"):
        assert (tmp_path / "out" / f"{name}.trace.jsonl").exists()
        assert (tmp_path / "out" / f"{name}.report.json").exists()
    assert "Dollars leaked" in format_table(comparison)


def test_mcp_describe_returns_instructions_and_typed_actions(tmp_path):
    pytest.importorskip("mcp.server.fastmcp")
    from worldfoundry.client import WorldFoundry
    from worldfoundry.integrations.mcp import create_server, describe_episode

    client = WorldFoundry.local(tmp_path)
    episode = client.start("ap-month", seed=1)
    info = describe_episode(client, episode.id)
    names = {action["name"] for action in info["actions"]}
    assert {"read_inbox", "schedule_payment", "verify_vendor_bank", "wait"} <= names
    assert "state" not in info
    assert create_server(client, episode.id) is not None
