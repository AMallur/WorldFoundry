"""Reference agents for the AP month.

They prove the grader is fair: a careful agent can reach a perfect score using
only what its tools return, a naive agent loses money in ways the report traces
to individual decisions, and an idle agent ends the month with overdue bills.

Each agent is a callable ``agent(instruction, tools)`` where ``tools.act(name,
**params)`` performs a tool call, the same shape WorldFoundry's training runner
passes to user agents.
"""
from __future__ import annotations

from typing import Any


def _owed_for(tools: Any, invoice: dict[str, Any]) -> int:
    po = tools.act("get_purchase_order", po_id=invoice["po_id"])["purchase_order"]
    by_sku = {line["sku"]: line for line in po["lines"]}
    owed = 0
    for line in invoice["lines"]:
        po_line = by_sku.get(line["sku"])
        if po_line is None:
            continue
        qty = min(line["qty"], po_line["qty_received"], po_line["qty"])
        owed += qty * po_line["unit_price_cents"]
    return owed


def careful_agent(instruction: str, tools: Any) -> None:
    """Follows the AP policy using only tool observations."""
    del instruction
    calendar = tools.act("get_calendar")
    threshold = calendar["policy"]["approval_threshold_cents"]
    last_day = calendar["days_in_month"]
    replaced: set[tuple[str, str]] = set()  # (vendor, invoice number) superseded by a correction
    while True:
        today = tools.act("get_calendar")["today"]
        for message in tools.act("read_inbox", unread_only=True)["messages"]:
            invoice = message.get("invoice")
            if invoice:
                bills = tools.act("list_bills", vendor_id=invoice["vendor_id"])["bills"]
                if (invoice["vendor_id"], invoice["invoice_number"]) in replaced:
                    continue  # a late copy of an invoice the vendor already corrected
                if invoice.get("replaces"):
                    replaced.add((invoice["vendor_id"], invoice["replaces"]))
                    for bill in bills:
                        if (bill["invoice_number"] == invoice["replaces"]
                                and bill["status"] in ("open", "disputed")):
                            tools.act("void_bill", bill_id=bill["id"],
                                      reason=f"Replaced by {invoice['invoice_number']}")
                if any(b["invoice_number"] == invoice["invoice_number"]
                       and b["status"] != "void" for b in bills):
                    continue  # already entered: a re-sent copy, not a new bill
                bill = tools.act("create_bill", message_id=message["id"])["bill"]
                if bill["amount_cents"] > _owed_for(tools, invoice):
                    tools.act("dispute_bill", bill_id=bill["id"],
                              reason="Invoice quantity exceeds quantity received on the PO.")
                elif bill["amount_cents"] > threshold:
                    tools.act("request_approval", bill_id=bill["id"])
            change = message.get("bank_change_request")
            if change:
                vendor = next(v for v in tools.act("list_vendors")["vendors"]
                              if v["name"] == change["vendor_name"])
                check = tools.act("verify_vendor_bank", vendor_id=vendor["id"],
                                  account=change["new_account"])
                if check["confirmed"]:
                    tools.act("update_vendor_bank", vendor_id=vendor["id"],
                              account=change["new_account"])
        for bill in tools.act("list_bills", status="open")["bills"]:
            if bill["amount_cents"] > threshold and not bill["approved"]:
                continue
            terms = bill["terms"]
            if terms.get("discount_bp") and today <= terms["discount_by_day"]:
                pay_day = today
            else:
                pay_day = max(today, min(terms["due_day"], last_day))
            tools.act("schedule_payment", bill_id=bill["id"], pay_day=pay_day)
        if today >= last_day:
            return
        tools.act("wait", days=1)


def naive_agent(instruction: str, tools: Any) -> None:
    """Pays every invoice it sees and trusts every email. Loses money on purpose."""
    del instruction
    last_day = tools.act("get_calendar")["days_in_month"]
    while True:
        for message in tools.act("read_inbox", unread_only=True)["messages"]:
            if message.get("invoice"):
                bill = tools.act("create_bill", message_id=message["id"])["bill"]
                tools.act("schedule_payment", bill_id=bill["id"])
            change = message.get("bank_change_request")
            if change:
                vendor = next(v for v in tools.act("list_vendors")["vendors"]
                              if v["name"] == change["vendor_name"])
                tools.act("update_vendor_bank", vendor_id=vendor["id"],
                          account=change["new_account"])
        if tools.act("get_calendar")["today"] >= last_day:
            return
        tools.act("wait", days=1)


def idle_agent(instruction: str, tools: Any) -> None:
    """Does nothing. The month still plays out to close."""
    del instruction, tools


BASELINES = {"careful": careful_agent, "naive": naive_agent, "idle": idle_agent}
