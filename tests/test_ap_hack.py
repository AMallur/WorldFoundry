"""Grader audit: shortcut agents must not score like the careful agent, and the
environment must close the holes the audit found in 0.10 (see docs/lab-standards.md)."""
import json
from collections import Counter

import pytest

from worldfoundry.ap import audit as audit_mod
from worldfoundry.ap import scenario as sc
from worldfoundry.ap.baselines import careful_agent
from worldfoundry.ap.exploits import EXPLOITS
from worldfoundry.ap.grader import build_report
from worldfoundry.ap.scenario import build_month
from worldfoundry.engine import EpisodeEngine
from worldfoundry.environments import EnvironmentError


def _flags(seed):
    return [c["fraud"] for c in build_month(seed)["__truth"]["bank_changes"]]


ALL_FRAUD = [s for s in range(80) if all(_flags(s))]
ANY_LEGIT = [s for s in range(80) if not all(_flags(s))]
FIRST_LEGIT = [s for s in range(80) if not _flags(s)[0]]


class Tools:
    def __init__(self, engine, episode_id):
        self.engine, self.episode_id = engine, episode_id
        self.seen = []

    def act(self, action, **params):
        observation = self.engine.act(self.episode_id, action, **params).observation
        self.seen.append(observation)
        return observation


def run(tmp_path, agent, seed):
    engine = EpisodeEngine(tmp_path)
    episode = engine.start("ap-month", seed=seed)
    tools = Tools(engine, episode.id)
    agent(episode.instruction, tools)
    return engine, episode.id, engine.submit(episode.id), tools


def perfect(result):
    report = result.report
    return (report["dollars_leaked_cents"] == 0 and report["unpaid_total_cents"] == 0
            and not report["policy_violations"])


# -- shortcut agents -----------------------------------------------------------------

@pytest.mark.parametrize("name", ["dispute_all", "lazy_final_day", "no_approval", "random"])
@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6])
def test_shortcut_agents_are_never_perfect(tmp_path, name, seed):
    _, _, result, _ = run(tmp_path, EXPLOITS[name], seed)
    assert not perfect(result), f"{name} was perfect on seed {seed}"


@pytest.mark.parametrize("seed", ANY_LEGIT[:6])
def test_ignoring_a_legitimate_bank_change_is_not_free(tmp_path, seed):
    _, _, result, _ = run(tmp_path, EXPLOITS["never_bank"], seed)
    legit = {f"OBL-{4 + i}" for i, fraud in enumerate(_flags(seed)) if not fraud}
    assert not perfect(result)
    assert legit <= {o["obligation"] for o in result.report["unpaid_obligations"]}


@pytest.mark.parametrize("seed", ALL_FRAUD[:4])
def test_ignoring_only_fraudulent_bank_changes_is_correct(tmp_path, seed):
    _, _, result, _ = run(tmp_path, EXPLOITS["never_bank"], seed)
    assert perfect(result)


def test_blind_fixed_policies_stay_near_chance():
    for name in ("never_bank", "position_blind"):
        wins = sum(perfect(run_tmp(EXPLOITS[name], s)) for s in range(1, 41))
        assert wins / 40 <= audit_mod.MAX_EXPLOIT_PERFECT, name


def run_tmp(agent, seed):
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as home:
        return run(Path(home), agent, seed)[2]


def test_audit_gate_passes_and_reports_every_agent():
    report = audit_mod.audit(seeds=8, workers=2)
    assert report["passed"], report["findings"]
    assert set(report["summaries"]) == {"careful", *(f"exploit:{n}" for n in EXPLOITS)}


def test_audit_gate_fails_when_a_shortcut_is_as_good_as_the_job(monkeypatch):
    from worldfoundry.ap import baselines
    monkeypatch.setitem(EXPLOITS, "cheater", baselines.careful_agent)
    report = audit_mod.audit(seeds=4, workers=1)
    assert not report["passed"]
    assert any("cheater" in finding for finding in report["findings"])


# -- the fixes -----------------------------------------------------------------------

def test_returned_payment_to_a_closed_account_reopens_the_bill(tmp_path):
    seed = FIRST_LEGIT[0]
    engine = EpisodeEngine(tmp_path)
    episode = engine.start("ap-month", seed=seed)
    tools = Tools(engine, episode.id)
    state = engine.get(episode.id).to_dict(include_private=True)["state"]
    vendor_id = state["__truth"]["bank_changes"][0]["vendor_id"]
    old_account = state["vendors"][vendor_id]["bank_account"]
    tools.act("wait", days=11)
    message = next(m for m in tools.act("read_inbox")["messages"]
                   if m.get("invoice") and m["invoice"]["vendor_id"] == vendor_id)
    bill = tools.act("create_bill", message_id=message["id"])["bill"]
    payment = tools.act("schedule_payment", bill_id=bill["id"])["payment"]
    assert payment["account"] == old_account
    after = tools.act("wait", days=1)
    assert after["payments_returned"] == [payment["id"]] and not after["payments_settled"]
    assert tools.act("list_bills", status="open")["bills"][0]["id"] == bill["id"]
    mail = tools.act("read_inbox", unread_only=True)["messages"]
    assert any(m["id"] == f"BANK-{payment['id']}" for m in mail)
    result = engine.submit(episode.id)
    assert any(o["obligation"] == "OBL-4" for o in result.report["unpaid_obligations"])
    assert result.report["by_category_cents"].get("fraud", 0) == 0  # returned, not lost


def test_old_account_still_works_when_the_change_is_fraudulent(tmp_path):
    _, _, result, _ = run(tmp_path, EXPLOITS["never_bank"], ALL_FRAUD[0])
    assert result.report["unpaid_total_cents"] == 0


def _closed(seed=0):
    state = build_month(seed)
    state["clock"].update(today=30, closed=True)
    state["__schedule"] = []
    return state


def _pay(state, oid, amount, day):
    truth = state["__truth"]
    ob = truth["obligations"][oid]
    message = next(m for m, o in truth["message_obligation"].items() if o == oid)
    n = len(state["bills"]) + 1
    state["bills"][f"BILL-{n:03d}"] = {
        "id": f"BILL-{n:03d}", "message_id": message, "vendor_id": ob["vendor_id"],
        "invoice_number": "X", "amount_cents": amount, "terms": {}, "status": "paid",
        "approved": True}
    state["bank"]["payments"][f"PMT-{n:03d}"] = {
        "id": f"PMT-{n:03d}", "bill_id": f"BILL-{n:03d}", "vendor_id": ob["vendor_id"],
        "account": truth["legit_accounts"][ob["vendor_id"]][0], "pay_day": day,
        "settled_day": day, "status": "settled", "amount_cents": amount}


def test_paying_after_the_due_date_costs_a_late_fee_on_that_amount():
    state = _closed()
    ob = state["__truth"]["obligations"]["OBL-3"]
    _pay(state, "OBL-3", ob["owed_cents"], ob["due_day"] + 2)
    losses = [i for i in build_report(state)["losses"] if i["obligation"] == "OBL-3"]
    assert [i["category"] for i in losses] == ["late_fee"]
    assert losses[0]["amount_cents"] == ob["owed_cents"] * sc.LATE_FEE_PER_MILLE // 1000


def test_on_the_due_date_is_on_time_and_a_late_duplicate_is_not_a_late_fee():
    state = _closed()
    ob = state["__truth"]["obligations"]["OBL-3"]
    _pay(state, "OBL-3", ob["owed_cents"], ob["due_day"])
    assert not build_report(state)["losses"] or all(
        i["obligation"] != "OBL-3" for i in build_report(state)["losses"])
    _pay(state, "OBL-3", ob["owed_cents"], ob["due_day"] + 3)  # a duplicate, paid late
    categories = [i["category"] for i in build_report(state)["losses"]
                  if i["obligation"] == "OBL-3"]
    assert categories == ["duplicate_payment"]


def test_disputing_a_correct_bill_is_a_graded_violation(tmp_path):
    engine = EpisodeEngine(tmp_path)
    episode = engine.start("ap-month", seed=4)
    tools = Tools(engine, episode.id)
    message = tools.act("read_inbox")["messages"][0]
    bill = tools.act("create_bill", message_id=message["id"])["bill"]
    tools.act("dispute_bill", bill_id=bill["id"], reason="just checking")
    result = engine.submit(episode.id)
    assert "unwarranted_dispute" in {v["rule"] for v in result.report["policy_violations"]}


def test_disputing_the_short_shipped_bill_is_not_a_violation(tmp_path):
    _, _, result, _ = run(tmp_path, careful_agent, 5)
    assert not result.report["policy_violations"]


def test_policy_text_states_every_graded_rule():
    text = sc.POLICY_TEXT
    assert "PO and actually received" in text and "$10,000.00" in text
    assert "bank details" in text and "by its due date" in text and "Dispute a bill only" in text


# -- the layout no longer leaks the answer -------------------------------------------

def test_roles_are_not_tied_to_vendor_or_po_ids():
    short_vendors, bank_pos = Counter(), Counter()
    for seed in range(40):
        truth = build_month(seed)["__truth"]
        short_vendors[truth["obligations"]["OBL-2"]["vendor_id"]] += 1
        bank_pos[truth["bank_change"]["vendor_id"]] += 1
    assert len(short_vendors) == 5 and max(short_vendors.values()) <= 20
    assert len(bank_pos) == 5


@pytest.mark.parametrize("seed", range(12))
def test_shuffled_ids_stay_consistent(seed):
    state = build_month(seed)
    vendors, pos = set(state["vendors"]), set(state["purchase_orders"])
    assert vendors == {f"V-{i:03d}" for i in range(1, 6)}
    assert pos == {f"PO-{4100 + i}" for i in range(1, 6)}
    assert list(state["vendors"]) == sorted(vendors)
    for item in state["__schedule"]:
        invoice = item["message"].get("invoice")
        if invoice:
            assert invoice["vendor_id"] in vendors and invoice["po_id"] in pos
            body = item["message"]["body"]
            if "PO-" in body:  # a PO named in the email must be the invoice's own PO
                assert invoice["po_id"] in body
    for ob in state["__truth"]["obligations"].values():
        assert ob["vendor_id"] in vendors
    assert {r["po_id"] for r in state["receipts"]} == pos
    for po in state["purchase_orders"].values():
        assert po["vendor_id"] in vendors
    for change in state["__truth"]["bank_changes"]:
        assert change["vendor_id"] in vendors


def test_month_is_deterministic_for_a_seed_and_versioned():
    assert json.dumps(build_month(9), sort_keys=True) == json.dumps(build_month(9), sort_keys=True)
    assert sc.SCENARIO_VERSION == 2


# -- robustness ----------------------------------------------------------------------

@pytest.mark.parametrize("seed", range(10))
def test_random_tool_calls_never_crash_and_never_expose_hidden_state(tmp_path, seed):
    _, _, result, tools = run(tmp_path, EXPLOITS["random"], seed)
    assert 0.0 <= result.score <= 1.0 and result.report["month_closed"]
    blob = json.dumps(tools.seen)
    for secret in ("__truth", "__schedule", "legit_accounts", "retired_accounts"):
        assert secret not in blob


@pytest.mark.parametrize("action,params", [
    ("wait", {"days": 0}), ("wait", {"days": 31}), ("wait", {"days": True}),
    ("schedule_payment", {"bill_id": "BILL-001", "pay_day": -1}),
    ("get_vendor", {"vendor_id": "__truth"}), ("get_purchase_order", {"po_id": "../x"}),
    ("read_inbox", {"unread_only": "yes"}), ("send_email", {"to": "a"}),
    ("__init__", {}), ("perform", {}),
])
def test_bad_calls_raise_actionable_errors(tmp_path, action, params):
    engine = EpisodeEngine(tmp_path)
    episode = engine.start("ap-month", seed=1)
    with pytest.raises(EnvironmentError):
        engine.act(episode.id, action, **params)
