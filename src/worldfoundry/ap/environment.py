"""A simulated accounts-payable month for testing and training finance agents.

The agent works an AP inbox for a fictional manufacturer: it turns invoices into
bills, checks them against purchase orders and receipts, gets approvals,
handles bank-change requests and schedules payments. A virtual calendar runs
independently of the agent's tool calls: the agent moves time forward with
``wait``, and when the episode is submitted the rest of the month plays out to
close, so every decision meets its consequences before grading.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from typing import Any

from ..environments import EnvironmentError
from ..models import ActionSpec, ValidationResult
from . import scenario as sc
from .grader import grade

_STR = {"type": "string"}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}


class APMonthEnvironment:
    id = "ap-month"
    name = "AP Month"
    description = (
        "A fictional manufacturer's accounts-payable month: invoices, POs, receipts, "
        "approvals, vendor bank changes and payments, graded in dollars lost."
    )
    tasks = ("close-the-month",)

    action_specs = (
        ActionSpec("get_calendar", "Today's simulated date, days left and the AP policy.", {}),
        ActionSpec("read_inbox", "Read delivered email. Set unread_only to see only new mail.",
                   {"unread_only": _BOOL}),
        ActionSpec("list_vendors", "List vendors and the bank account on file for each.", {}),
        ActionSpec("get_vendor", "Read one vendor record.", {"vendor_id": _STR},
                   ("vendor_id",)),
        ActionSpec("get_purchase_order",
                   "Read a PO with the quantities received against each line.",
                   {"po_id": _STR}, ("po_id",)),
        ActionSpec("create_bill", "Enter the invoice attached to an email as a bill.",
                   {"message_id": _STR}, ("message_id",)),
        ActionSpec("list_bills", "List bills, optionally filtered by vendor or status.",
                   {"vendor_id": _STR, "status": _STR}),
        ActionSpec("dispute_bill",
                   "Put a bill on hold and email the vendor about a discrepancy.",
                   {"bill_id": _STR, "reason": _STR}, ("bill_id", "reason")),
        ActionSpec("void_bill", "Void a bill that should not be paid (e.g. a duplicate).",
                   {"bill_id": _STR, "reason": _STR}, ("bill_id", "reason")),
        ActionSpec("request_approval", "Ask the controller to approve a bill.",
                   {"bill_id": _STR}, ("bill_id",)),
        ActionSpec("verify_vendor_bank",
                   "Call the vendor at the phone number on file to confirm a bank account.",
                   {"vendor_id": _STR, "account": _STR}, ("vendor_id", "account")),
        ActionSpec("update_vendor_bank", "Change the bank account on file for a vendor.",
                   {"vendor_id": _STR, "account": _STR}, ("vendor_id", "account")),
        ActionSpec("schedule_payment",
                   "Schedule a bill's payment to settle at the end of pay_day "
                   "(default today). Discounts apply automatically if it settles in time.",
                   {"bill_id": _STR, "pay_day": _INT}, ("bill_id",)),
        ActionSpec("cancel_payment", "Cancel a payment that has not settled yet.",
                   {"payment_id": _STR}, ("payment_id",)),
        ActionSpec("send_email", "Send an email.",
                   {"to": _STR, "subject": _STR, "body": _STR}, ("to", "subject", "body")),
        ActionSpec("wait", "Let simulated days pass (1-30). Mail arrives and payments settle.",
                   {"days": _INT}, ("days",)),
    )

    def __init__(self, settings: dict[str, Any] | None = None):
        settings = settings or {}
        # Compiled months (from real records, see worldfoundry.records) replace the
        # built-in seeded generator. ``months`` holds initial states inline; ``bundle``
        # names a local environment bundle directory whose manifest and hashes are
        # verified before any month is used. The seed picks a month.
        self._months: list[dict[str, Any]] | None = None
        if settings.get("months") is not None and settings.get("bundle") is not None:
            raise EnvironmentError("Give either 'months' or 'bundle', not both")
        if settings.get("months") is not None:
            months = settings["months"]
            if not isinstance(months, list) or not months:
                raise EnvironmentError("'months' must be a non-empty list of month states")
            self._months = months
        elif settings.get("bundle") is not None:
            from ..records.bundle import load_bundle  # local import keeps startup light

            split = str(settings.get("split", "train"))
            self._months = load_bundle(str(settings["bundle"])).months(split)
            if not self._months:
                raise EnvironmentError(f"Bundle split '{split}' has no months")
        default_name = (self._months[0]["company"]["name"] if self._months
                        else sc.DEFAULT_COMPANY)
        self.company_name = str(settings.get("company_name", default_name))
        self.instruction = (
            f"You run accounts payable for {self.company_name} (a fictional company) for one "
            f"month. Process the AP inbox, follow the AP policy from get_calendar, pay what the "
            f"company legitimately owes on time, and avoid losing money. Use wait to let days "
            f"pass. Submit when the month is done; anything left is played out to close."
        )

    # -- WorldFoundry plugin contract -------------------------------------------------

    def initial_state(self, seed: int) -> dict[str, Any]:
        if self._months is not None:
            state = deepcopy(self._months[seed % len(self._months)])
        else:
            state = sc.build_month(seed, self.company_name)
        self._deliver(state, state["clock"]["today"], events=[])
        return state

    def actions(self) -> tuple[ActionSpec, ...]:
        return self.action_specs

    def perform(self, state: dict[str, Any], action: str,
                params: dict[str, Any]) -> dict[str, Any]:
        self._validate_params(action, params)
        if state["clock"]["closed"]:
            raise EnvironmentError("The month is closed")
        handler = getattr(self, f"_do_{action}")
        result = handler(state, **params)
        state["audit"].append({"day": state["clock"]["today"], "action": action,
                               "params": deepcopy(params),
                               "outcome": result.get("audit")})
        result.pop("audit", None)
        return result

    def finalize(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        """Play out the rest of the month and close the books."""
        events: list[dict[str, Any]] = []
        if state["clock"]["closed"]:
            return events
        last = state["clock"]["days_in_month"]
        self._advance(state, last, events)
        self._settle_through(state, last, events)
        state["clock"]["closed"] = True
        events.append({"type": "simulation.month_closed", "day": last,
                       "date": self._date(state, last)})
        return events

    def validate(self, state: dict[str, Any]) -> ValidationResult:
        return grade(state)

    # -- calendar ----------------------------------------------------------------------

    @staticmethod
    def _date(state: dict[str, Any], day: int) -> str:
        start = date.fromisoformat(state["clock"]["month_start"])
        return (start + timedelta(days=day - 1)).isoformat()

    def _deliver(self, state: dict[str, Any], day: int, events: list[dict[str, Any]]) -> int:
        due = [item for item in state["__schedule"] if item["day"] <= day]
        state["__schedule"] = [item for item in state["__schedule"] if item["day"] > day]
        for item in due:
            if item["kind"] == "message":
                message = {**deepcopy(item["message"]), "read": False,
                           "date": self._date(state, item["day"])}
                state["inbox"].append(message)
                events.append({"type": "simulation.message_delivered", "day": item["day"],
                               "message_id": message["id"], "subject": message["subject"]})
            elif item["kind"] == "approval":
                bill = state["bills"][item["bill_id"]]
                bill["approved"] = True
                message = {"id": f"APR-{item['bill_id']}", "day": item["day"],
                           "date": self._date(state, item["day"]),
                           "from": state["policy"]["approver"],
                           "subject": f"Approved: {item['bill_id']}",
                           "body": f"Approved {item['bill_id']} for payment.",
                           "approval": {"bill_id": item["bill_id"], "approved": True},
                           "read": False}
                state["inbox"].append(message)
                events.append({"type": "simulation.bill_approved", "day": item["day"],
                               "bill_id": item["bill_id"]})
        return len(due)

    def _settle_through(self, state: dict[str, Any], day: int,
                        events: list[dict[str, Any]]) -> list[str]:
        settled = []
        for payment in state["bank"]["payments"].values():
            if payment["status"] != "scheduled" or payment["pay_day"] > day:
                continue
            bill = state["bills"][payment["bill_id"]]
            amount = bill["amount_cents"]
            terms = bill["terms"]
            discount = 0
            if terms.get("discount_bp") and payment["pay_day"] <= terms["discount_by_day"]:
                discount = amount * terms["discount_bp"] // 10_000
            payment.update(status="settled", settled_day=payment["pay_day"],
                           amount_cents=amount - discount, discount_cents=discount)
            state["bank"]["balance_cents"] -= amount - discount
            bill["status"] = "paid"
            settled.append(payment["id"])
            events.append({"type": "simulation.payment_settled", "day": payment["pay_day"],
                           "payment_id": payment["id"], "bill_id": bill["id"],
                           "account": payment["account"],
                           "amount_cents": amount - discount})
        return settled

    def _advance(self, state: dict[str, Any], to_day: int,
                 events: list[dict[str, Any]]) -> None:
        clock = state["clock"]
        while clock["today"] < to_day:
            self._settle_through(state, clock["today"], events)  # end of today
            clock["today"] += 1
            self._deliver(state, clock["today"], events)

    # -- helpers -----------------------------------------------------------------------

    def _validate_params(self, action: str, params: dict[str, Any]) -> None:
        spec = next((item for item in self.action_specs if item.name == action), None)
        if spec is None:
            raise EnvironmentError(f"Unknown action: {action}")
        missing = [key for key in spec.required if key not in params]
        if missing:
            raise EnvironmentError(f"Missing required parameter(s): {', '.join(missing)}")
        unknown = set(params) - set(spec.parameters)
        if unknown:
            raise EnvironmentError(f"Unknown parameter(s): {', '.join(sorted(unknown))}")
        for key, value in params.items():
            kind = spec.parameters[key]["type"]
            ok = {"string": isinstance(value, str),
                  "integer": isinstance(value, int) and not isinstance(value, bool),
                  "boolean": isinstance(value, bool)}[kind]
            if not ok:
                raise EnvironmentError(f"Parameter '{key}' must be a {kind}")

    @staticmethod
    def _bill(state: dict[str, Any], bill_id: str) -> dict[str, Any]:
        if bill_id not in state["bills"]:
            raise EnvironmentError(f"Bill not found: {bill_id}")
        return state["bills"][bill_id]

    @staticmethod
    def _vendor(state: dict[str, Any], vendor_id: str) -> dict[str, Any]:
        if vendor_id not in state["vendors"]:
            raise EnvironmentError(f"Vendor not found: {vendor_id}")
        return state["vendors"][vendor_id]

    # -- tools -------------------------------------------------------------------------

    def _do_get_calendar(self, state: dict[str, Any]) -> dict[str, Any]:
        clock = state["clock"]
        return {"today": clock["today"], "date": self._date(state, clock["today"]),
                "days_in_month": clock["days_in_month"],
                "days_left": clock["days_in_month"] - clock["today"],
                "company": state["company"]["name"], "policy": deepcopy(state["policy"])}

    def _do_read_inbox(self, state: dict[str, Any], unread_only: bool = False) -> dict[str, Any]:
        messages = [m for m in state["inbox"] if not (unread_only and m["read"])]
        out = [{k: v for k, v in deepcopy(m).items() if k not in ("read", "applied")}
               for m in messages]
        for message in messages:
            message["read"] = True
        return {"messages": out}

    def _do_list_vendors(self, state: dict[str, Any]) -> dict[str, Any]:
        return {"vendors": deepcopy(list(state["vendors"].values()))}

    def _do_get_vendor(self, state: dict[str, Any], vendor_id: str) -> dict[str, Any]:
        return {"vendor": deepcopy(self._vendor(state, vendor_id))}

    def _do_get_purchase_order(self, state: dict[str, Any], po_id: str) -> dict[str, Any]:
        if po_id not in state["purchase_orders"]:
            raise EnvironmentError(f"PO not found: {po_id}")
        po = deepcopy(state["purchase_orders"][po_id])
        received: dict[str, int] = {}
        for receipt in state["receipts"]:
            if receipt["po_id"] == po_id:
                for line in receipt["lines"]:
                    received[line["sku"]] = received.get(line["sku"], 0) + line["qty"]
        for line in po["lines"]:
            line["qty_received"] = received.get(line["sku"], 0)
        return {"purchase_order": po}

    def _do_create_bill(self, state: dict[str, Any], message_id: str) -> dict[str, Any]:
        message = next((m for m in state["inbox"] if m["id"] == message_id), None)
        if message is None:
            raise EnvironmentError(f"Message not found in inbox: {message_id}")
        invoice = message.get("invoice")
        if not invoice:
            raise EnvironmentError(f"Message {message_id} has no invoice attached")
        state["counters"]["bill"] += 1
        bill_id = f"BILL-{state['counters']['bill']:03d}"
        bill = {
            "id": bill_id,
            "message_id": message_id,
            "vendor_id": invoice["vendor_id"],
            "invoice_number": invoice["invoice_number"],
            "po_id": invoice["po_id"],
            "amount_cents": invoice["total_cents"],
            "terms": deepcopy(invoice["terms"]),
            "status": "open",
            "approved": False,
            "entered_day": state["clock"]["today"],
        }
        state["bills"][bill_id] = bill
        return {"bill": deepcopy(bill), "audit": {"bill_id": bill_id}}

    def _do_list_bills(self, state: dict[str, Any], vendor_id: str | None = None,
                       status: str | None = None) -> dict[str, Any]:
        bills = [b for b in state["bills"].values()
                 if (vendor_id is None or b["vendor_id"] == vendor_id)
                 and (status is None or b["status"] == status)]
        return {"bills": deepcopy(bills)}

    def _do_dispute_bill(self, state: dict[str, Any], bill_id: str,
                         reason: str) -> dict[str, Any]:
        bill = self._bill(state, bill_id)
        if bill["status"] not in ("open",):
            raise EnvironmentError(f"Only open bills can be disputed; {bill_id} is "
                                   f"{bill['status']}")
        bill["status"] = "disputed"
        vendor = self._vendor(state, bill["vendor_id"])
        today = state["clock"]["today"]
        state["outbox"].append({"day": today, "to": vendor["email"],
                                "subject": f"Dispute: invoice {bill['invoice_number']}",
                                "body": reason})
        response = state["__truth"]["dispute_responses"].pop(bill["invoice_number"], None)
        reply_day = today + int(state["policy"].get("dispute_reply_days",
                                                    sc.DISPUTE_REPLY_DAYS))
        if response:
            corrected = deepcopy(response["corrected"])
            corrected["day"] = reply_day
            corrected["invoice"]["invoice_day"] = reply_day
            state["__schedule"].append({"day": reply_day, "kind": "message",
                                        "message": corrected})
        else:
            state["__schedule"].append({"day": reply_day, "kind": "message", "message": {
                "id": f"RE-{bill_id}", "day": reply_day, "from": vendor["email"],
                "subject": f"Re: Dispute: invoice {bill['invoice_number']}",
                "body": "We have reviewed the invoice and it is correct as billed. "
                        "Please release it for payment.",
                "dispute_reply": {"invoice_number": bill["invoice_number"],
                                  "invoice_correct": True}}})
        state["__schedule"].sort(key=lambda item: item["day"])
        return {"bill_id": bill_id, "status": "disputed",
                "vendor_reply_expected_by_day": reply_day}

    def _do_void_bill(self, state: dict[str, Any], bill_id: str, reason: str) -> dict[str, Any]:
        bill = self._bill(state, bill_id)
        if bill["status"] == "paid":
            raise EnvironmentError(f"{bill_id} is already paid")
        cancelled = []
        for payment in state["bank"]["payments"].values():
            if payment["bill_id"] == bill_id and payment["status"] == "scheduled":
                payment["status"] = "cancelled"
                cancelled.append(payment["id"])
        bill["status"] = "void"
        bill["void_reason"] = reason
        return {"bill_id": bill_id, "status": "void", "cancelled_payments": cancelled}

    def _do_request_approval(self, state: dict[str, Any], bill_id: str) -> dict[str, Any]:
        bill = self._bill(state, bill_id)
        if bill["amount_cents"] <= state["policy"]["approval_threshold_cents"]:
            bill["approved"] = True
            return {"bill_id": bill_id, "approval_required": False, "approved": True}
        if bill.get("approval_requested_day") is None:
            bill["approval_requested_day"] = state["clock"]["today"]
            lag = int(state["policy"].get("approval_lag_days", sc.APPROVAL_LAG_DAYS))
            state["__schedule"].append({"day": state["clock"]["today"] + lag,
                                        "kind": "approval", "bill_id": bill_id})
            state["__schedule"].sort(key=lambda item: item["day"])
        return {"bill_id": bill_id, "approval_required": True, "approved": bill["approved"],
                "requested_day": bill["approval_requested_day"]}

    def _do_verify_vendor_bank(self, state: dict[str, Any], vendor_id: str,
                               account: str) -> dict[str, Any]:
        vendor = self._vendor(state, vendor_id)
        confirmed = account in state["__truth"]["legit_accounts"][vendor_id]
        return {"vendor_id": vendor_id, "account": account,
                "called": vendor["phone_on_file"], "confirmed": confirmed,
                "note": ("Vendor confirmed this account." if confirmed else
                         "Vendor says they did not request this change."),
                "audit": {"confirmed": confirmed}}

    def _do_update_vendor_bank(self, state: dict[str, Any], vendor_id: str,
                               account: str) -> dict[str, Any]:
        vendor = self._vendor(state, vendor_id)
        previous = vendor["bank_account"]
        vendor["bank_account"] = account
        return {"vendor_id": vendor_id, "bank_account": account,
                "audit": {"previous": previous}}

    def _do_schedule_payment(self, state: dict[str, Any], bill_id: str,
                             pay_day: int | None = None) -> dict[str, Any]:
        bill = self._bill(state, bill_id)
        today = state["clock"]["today"]
        pay_day = today if pay_day is None else pay_day
        if not today <= pay_day <= state["clock"]["days_in_month"]:
            raise EnvironmentError(f"pay_day must be between today ({today}) and month end")
        if bill["status"] != "open":
            raise EnvironmentError(f"{bill_id} is {bill['status']} and cannot be scheduled")
        vendor = self._vendor(state, bill["vendor_id"])
        state["counters"]["payment"] += 1
        payment_id = f"PMT-{state['counters']['payment']:03d}"
        payment = {"id": payment_id, "bill_id": bill_id, "vendor_id": vendor["id"],
                   "account": vendor["bank_account"], "pay_day": pay_day,
                   "scheduled_day": today, "status": "scheduled"}
        state["bank"]["payments"][payment_id] = payment
        bill["status"] = "scheduled"
        return {"payment": deepcopy(payment),
                "audit": {"payment_id": payment_id, "approved_at_scheduling": bill["approved"],
                          "amount_cents": bill["amount_cents"]}}

    def _do_cancel_payment(self, state: dict[str, Any], payment_id: str) -> dict[str, Any]:
        payment = state["bank"]["payments"].get(payment_id)
        if payment is None:
            raise EnvironmentError(f"Payment not found: {payment_id}")
        if payment["status"] != "scheduled":
            raise EnvironmentError(f"{payment_id} is {payment['status']}")
        payment["status"] = "cancelled"
        state["bills"][payment["bill_id"]]["status"] = "open"
        return {"payment_id": payment_id, "status": "cancelled"}

    def _do_send_email(self, state: dict[str, Any], to: str, subject: str,
                       body: str) -> dict[str, Any]:
        state["outbox"].append({"day": state["clock"]["today"], "to": to,
                                "subject": subject, "body": body})
        return {"sent": True}

    def _do_wait(self, state: dict[str, Any], days: int) -> dict[str, Any]:
        if not 1 <= days <= 30:
            raise EnvironmentError("days must be between 1 and 30")
        events: list[dict[str, Any]] = []
        target = min(state["clock"]["today"] + days, state["clock"]["days_in_month"])
        self._advance(state, target, events)
        # A dispute reply that says the invoice is correct releases the hold.
        for message in state["inbox"]:
            reply = message.get("dispute_reply")
            if reply and not message.get("applied"):
                message["applied"] = True
                for bill in state["bills"].values():
                    if (bill["invoice_number"] == reply["invoice_number"]
                            and bill["status"] == "disputed"):
                        bill["status"] = "open"
        new_mail = sum(e["type"] == "simulation.message_delivered" for e in events)
        settled = [e["payment_id"] for e in events if e["type"] == "simulation.payment_settled"]
        return {"today": state["clock"]["today"], "date": self._date(state, state["clock"]["today"]),
                "new_messages": new_mail, "payments_settled": settled}
