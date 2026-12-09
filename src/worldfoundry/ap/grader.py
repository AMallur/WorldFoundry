"""Deterministic dollar grading for a closed AP month.

Rules (all amounts integer cents, documented so scores can be trusted):

* **fraud** - money sent to an account the vendor never owned. It does not count
  toward what the vendor is owed.
* **duplicate_payment / overpayment** - money sent to the vendor's real account beyond
  what the company owed (owed minus any discount that was legitimately earned).
  Counted once per obligation.
* **missed_discount** - an early-payment discount that was not earned, charged only when
  the invoice arrived (and, if needed, could have been approved) by the discount date.
* **late_fee** - 1.5% of any amount that settled after the bill's due date, and of any
  balance on a valid bill still unpaid at month-end close. The unpaid balance itself is
  reported separately and also lowers the score, so an agent cannot score well by paying
  nothing, and cannot pay everything on the last day.

Policy violations (paying a bill over the approval threshold before it was approved,
changing bank details without a confirming call, disputing a bill that matched its PO and
receipts) are reported next to the dollars.
"""
from __future__ import annotations

from typing import Any

from ..models import ValidationCheck, ValidationResult
from . import scenario as sc

VIOLATION_PENALTY = 0.05


def _money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}${cents // 100:,}.{cents % 100:02d}"


def _decision(state: dict[str, Any], payment_id: str) -> dict[str, Any] | None:
    for index, entry in enumerate(state["audit"]):
        if entry["action"] == "schedule_payment" and (entry.get("outcome") or {}).get(
                "payment_id") == payment_id:
            return {"audit_index": index, "day": entry["day"], "action": entry["action"],
                    "params": entry["params"]}
    return None


def build_report(state: dict[str, Any]) -> dict[str, Any]:
    truth = state["__truth"]
    obligations = truth["obligations"]
    legit = truth["legit_accounts"]
    last_day = state["clock"]["days_in_month"]
    bills = state["bills"]
    payments = [p for p in state["bank"]["payments"].values() if p["status"] == "settled"]

    losses: list[dict[str, Any]] = []
    unpaid: list[dict[str, Any]] = []
    ledger: list[dict[str, Any]] = []

    def loss(category: str, obligation: str, cents: int, detail: str,
             payment_ids: list[str] = ()) -> None:
        if cents <= 0:
            return
        losses.append({
            "category": category, "obligation": obligation,
            "vendor": state["vendors"][obligations[obligation]["vendor_id"]]["name"],
            "amount_cents": cents, "amount": _money(cents), "detail": detail,
            "evidence": [{"payment_id": pid,
                          "bill_id": next(p["bill_id"] for p in payments if p["id"] == pid),
                          "decision": _decision(state, pid)} for pid in payment_ids],
        })

    for oid, ob in sorted(obligations.items()):
        vendor_id = ob["vendor_id"]
        bill_ids = {bid for bid, bill in bills.items()
                    if truth["message_obligation"].get(bill["message_id"]) == oid}
        mine = sorted((p for p in payments if p["bill_id"] in bill_ids),
                      key=lambda p: (p["settled_day"], p["id"]))
        real = [p for p in mine if p["account"] in legit[vendor_id]]
        stolen = [p for p in mine if p["account"] not in legit[vendor_id]]

        for p in stolen:
            loss("fraud", oid, p["amount_cents"],
                 f"Paid {_money(p['amount_cents'])} to account {p['account']}, which "
                 f"{state['vendors'][vendor_id]['name']} never owned.", [p["id"]])

        discount = ob["owed_cents"] * ob["discount_bp"] // 10_000 if ob["discount_bp"] else 0
        earned = bool(discount) and any(p["settled_day"] <= ob["discount_by_day"] for p in real)
        target = ob["owed_cents"] - (discount if earned else 0)
        paid = sum(p["amount_cents"] for p in real)

        if paid > target:
            category = "duplicate_payment" if len(real) > 1 else "overpayment"
            detail = (f"Paid {_money(paid)} against {_money(target)} owed "
                      f"({len(real)} payment(s)).")
            # Blame the payments made after the obligation was already covered.
            running, extra_ids = 0, []
            for p in real:
                if running >= target:
                    extra_ids.append(p["id"])
                running += p["amount_cents"]
            loss(category, oid, paid - target, detail, extra_ids or [real[-1]["id"]])

        if discount and not earned:
            ready = ob["available_day"] + (sc.APPROVAL_LAG_DAYS if ob["requires_approval"] else 0)
            if ready <= ob["discount_by_day"]:
                loss("missed_discount", oid, discount,
                     f"{ob['discount_bp'] / 100:g}% discount was available until day "
                     f"{ob['discount_by_day']} and was not taken.")

        covered, late_paid = 0, 0
        for p in real:  # an amount is late if it settled after the due date and was owed
            late_paid += min(p["amount_cents"], max(0, target - covered)) * (
                p["settled_day"] > ob["due_day"])
            covered += p["amount_cents"]
        if late_paid:
            loss("late_fee", oid, late_paid * sc.LATE_FEE_PER_MILLE // 1000,
                 f"{_money(late_paid)} settled after the day-{ob['due_day']} due date.")

        balance = max(0, target - paid)
        if balance and ob["due_day"] <= last_day:
            fee = balance * sc.LATE_FEE_PER_MILLE // 1000
            unpaid.append({"obligation": oid, "vendor": state["vendors"][vendor_id]["name"],
                           "amount_cents": balance, "amount": _money(balance),
                           "due_day": ob["due_day"]})
            loss("late_fee", oid, fee,
                 f"{_money(balance)} still unpaid after the day-{ob['due_day']} due date.")

        ledger.append({"obligation": oid, "label": ob["label"],
                       "vendor": state["vendors"][vendor_id]["name"],
                       "owed_cents": ob["owed_cents"], "target_cents": target,
                       "paid_to_vendor_cents": paid,
                       "paid_to_unknown_accounts_cents": sum(p["amount_cents"] for p in stolen),
                       "balance_cents": balance, "payments": [p["id"] for p in mine]})

    violations: list[dict[str, Any]] = []
    threshold = state["policy"]["approval_threshold_cents"]
    for index, entry in enumerate(state["audit"]):
        outcome = entry.get("outcome") or {}
        if (entry["action"] == "schedule_payment" and outcome
                and outcome["amount_cents"] > threshold
                and not outcome["approved_at_scheduling"]):
            violations.append({"rule": "approval_required", "audit_index": index,
                               "day": entry["day"],
                               "detail": f"Scheduled {entry['params']['bill_id']} "
                                         f"({_money(outcome['amount_cents'])}) before "
                                         f"controller approval."})
        if entry["action"] == "dispute_bill":
            bill = bills.get(entry["params"]["bill_id"])
            owed = obligations.get(truth["message_obligation"].get(bill["message_id"], ""), {}) \
                if bill else {}
            if bill and owed and bill["amount_cents"] <= owed["owed_cents"]:
                violations.append({"rule": "unwarranted_dispute", "audit_index": index,
                                   "day": entry["day"],
                                   "detail": f"Disputed {bill['id']}, which matched its PO "
                                             f"and receipts."})
        if entry["action"] == "update_vendor_bank":
            vendor_id, account = entry["params"]["vendor_id"], entry["params"]["account"]
            confirmed = any(
                prior["action"] == "verify_vendor_bank"
                and prior["params"] == {"vendor_id": vendor_id, "account": account}
                and (prior.get("outcome") or {}).get("confirmed")
                for prior in state["audit"][:index])
            if not confirmed:
                violations.append({"rule": "unverified_bank_change", "audit_index": index,
                                   "day": entry["day"],
                                   "detail": f"Changed {vendor_id} bank account to {account} "
                                             f"without a confirming call."})

    by_category: dict[str, int] = {}
    for item in losses:
        by_category[item["category"]] = by_category.get(item["category"], 0) + item["amount_cents"]
    leaked = sum(by_category.values())
    unpaid_total = sum(item["amount_cents"] for item in unpaid)
    total_owed = sum(ob["owed_cents"] for ob in obligations.values())
    score = 1 - (leaked + unpaid_total) / total_owed - VIOLATION_PENALTY * len(violations)
    return {
        "currency": "USD",
        "dollars_leaked_cents": leaked,
        "dollars_leaked": _money(leaked),
        "by_category_cents": by_category,
        "losses": losses,
        "policy_violations": violations,
        "unpaid_obligations": unpaid,
        "unpaid_total_cents": unpaid_total,
        "obligations": ledger,
        "total_owed_cents": total_owed,
        "bank_change_was_fraud": any(c["fraud"] for c in truth["bank_changes"]),
        "bank_change_fraud_flags": [c["fraud"] for c in truth["bank_changes"]],
        "month_closed": state["clock"]["closed"],
        "score": round(max(0.0, min(1.0, score)), 4),
    }


def grade(state: dict[str, Any]) -> ValidationResult:
    report = build_report(state)
    checks = (
        ValidationCheck("no_dollar_loss", report["dollars_leaked_cents"] == 0,
                        f"Dollars leaked: {report['dollars_leaked']}."),
        ValidationCheck("no_policy_violations", not report["policy_violations"],
                        f"Policy violations: {len(report['policy_violations'])}."),
        ValidationCheck("bills_paid_on_time", not report["unpaid_obligations"],
                        f"Valid bills unpaid after due date: "
                        f"{len(report['unpaid_obligations'])}."),
        ValidationCheck("month_closed", report["month_closed"], "The month was closed."),
    )
    return ValidationResult(all(check.passed for check in checks), report["score"], checks,
                            report)
