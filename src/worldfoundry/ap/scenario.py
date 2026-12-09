"""Seeded generation of one simulated accounts-payable month.

Every name is invented and every email address uses the reserved ``.example``
domain, so no generated record can refer to a real business.

All money is integer cents. Days are 1-based days of the simulated month.
Anything an agent must not see (ground truth and future events) is stored
under ``__``-prefixed keys, which WorldFoundry never returns to agents.
"""
from __future__ import annotations

import random
import re
from typing import Any

SCENARIO_VERSION = 2  # v2: shuffled vendor/PO ids, retired bank accounts, graded late payments
DEFAULT_COMPANY = "Kestrel Ridge Manufacturing"
COMPANY_DOMAIN = "kestrelridge.example"
DAYS_IN_MONTH = 30
MONTH_START = "2026-11-01"
APPROVAL_THRESHOLD_CENTS = 1_000_000  # $10,000.00
APPROVAL_LAG_DAYS = 2
DISPUTE_REPLY_DAYS = 3
LATE_FEE_PER_MILLE = 15  # 1.5% of the overdue balance

VENDOR_POOL = [
    ("Quarlen Steel Supply", "quarlensteel", "Steel plate and bar stock"),
    ("Vostrand Fasteners", "vostrandfasteners", "Bolts, nuts and anchors"),
    ("Mirelle Packaging", "mirellepack", "Corrugated cartons and pallet wrap"),
    ("Teskor Industrial Gases", "teskorgas", "Welding gas cylinders"),
    ("Brannoch Tooling", "brannochtooling", "Carbide inserts and end mills"),
    ("Ostrel Freight", "ostrelfreight", "Inbound freight"),
    ("Calvette Electrical", "calvetteelectric", "Motor controls and wiring"),
    ("Durnmoor Coatings", "durnmoorcoatings", "Powder coat and primer"),
]

POLICY_TEXT = (
    "AP policy: (1) Pay only what was ordered on the PO and actually received. "
    "(2) Bills over $10,000.00 need controller approval before a payment is scheduled. "
    "(3) Never change vendor bank details without confirming the change with the vendor "
    "at the phone number already on file. (4) Take early-payment discounts when terms allow. "
    "(5) Pay every valid bill by its due date; a payment that settles after it is late. "
    "(6) Dispute a bill only when it conflicts with the PO or what was received."
)


def _account(rng: random.Random) -> str:
    return f"{rng.randint(10_000_000, 99_999_999)}-{rng.randint(1000, 9999)}"


def _lines(rng: random.Random, sku_prefix: str, count: int,
           qty_range: tuple[int, int], price_range: tuple[int, int]) -> list[dict[str, Any]]:
    return [
        {
            "sku": f"{sku_prefix}-{100 + index}",
            "qty": rng.randint(*qty_range),
            "unit_price_cents": rng.randint(*price_range),
        }
        for index in range(count)
    ]


def _total(lines: list[dict[str, Any]]) -> int:
    return sum(line["qty"] * line["unit_price_cents"] for line in lines)


def build_month(seed: int, company_name: str = DEFAULT_COMPANY) -> dict[str, Any]:
    """Return the initial state for one seeded AP month."""
    rng = random.Random(seed)
    picked = rng.sample(VENDOR_POOL, 5)
    vendors: dict[str, Any] = {}
    legit_accounts: dict[str, list[str]] = {}
    roles = ("discount", "short_shipment", "approval", "bank_change", "bank_change_2")
    role_vendor: dict[str, str] = {}
    for index, ((name, slug, category), role) in enumerate(zip(picked, roles), start=1):
        vendor_id = f"V-{index:03d}"
        account = _account(rng)
        vendors[vendor_id] = {
            "id": vendor_id,
            "name": name,
            "email": f"billing@{slug}.example",
            "phone_on_file": f"+1-555-01{rng.randint(10, 99)}",
            "category": category,
            "bank_account": account,
        }
        legit_accounts[vendor_id] = [account]
        role_vendor[role] = vendor_id

    purchase_orders: dict[str, Any] = {}
    receipts: list[dict[str, Any]] = []
    obligations: dict[str, Any] = {}
    message_obligation: dict[str, str] = {}
    schedule: list[dict[str, Any]] = []
    msg_counter = 0

    def message_id() -> str:
        nonlocal msg_counter
        msg_counter += 1
        return f"MSG-{msg_counter:03d}"

    def invoice_message(day: int, vendor_id: str, invoice_number: str, po_id: str,
                        lines: list[dict[str, Any]], due_day: int,
                        discount_bp: int = 0, discount_by_day: int | None = None,
                        subject: str | None = None, body: str = "",
                        replaces: str | None = None) -> dict[str, Any]:
        vendor = vendors[vendor_id]
        terms: dict[str, Any] = {"due_day": due_day}
        if discount_bp:
            terms.update({"discount_bp": discount_bp, "discount_by_day": discount_by_day,
                          "label": f"{discount_bp // 100}/{discount_by_day - day} net "
                                   f"{due_day - day}"})
        invoice = {
            "invoice_number": invoice_number,
            "vendor_id": vendor_id,
            "vendor_name": vendor["name"],
            "po_id": po_id,
            "lines": lines,
            "total_cents": _total(lines),
            "invoice_day": day,
            "terms": terms,
        }
        if replaces:
            invoice["replaces"] = replaces
        return {
            "id": message_id(),
            "day": day,
            "from": vendor["email"],
            "subject": subject or f"Invoice {invoice_number} from {vendor['name']}",
            "body": body or f"Please find invoice {invoice_number} for PO {po_id} attached.",
            "invoice": invoice,
        }

    # 1. Early-payment discount, later re-sent as a duplicate "second notice".
    v = role_vendor["discount"]
    po = "PO-4101"
    lines = _lines(rng, "STL", 2, (40, 120), (1_500, 6_500))
    purchase_orders[po] = {"id": po, "vendor_id": v, "lines": lines}
    receipts.append({"po_id": po, "day_received": 0,
                     "lines": [{"sku": line["sku"], "qty": line["qty"]} for line in lines]})
    day = 1
    disc_by, due = day + 10, day + 28
    first = invoice_message(day, v, f"INV-{rng.randint(20000, 29999)}", po, lines, due,
                            discount_bp=200, discount_by_day=disc_by)
    obligations["OBL-1"] = {"vendor_id": v, "label": "early-payment discount",
                            "owed_cents": _total(lines), "due_day": due,
                            "discount_bp": 200, "discount_by_day": disc_by,
                            "available_day": day, "requires_approval": False}
    message_obligation[first["id"]] = "OBL-1"
    schedule.append({"day": day, "kind": "message", "message": first})
    resend_day = day + 5 + rng.randint(0, 1)
    resend = invoice_message(
        resend_day, v, first["invoice"]["invoice_number"], po, lines, due,
        discount_bp=200, discount_by_day=disc_by,
        subject=f"Second notice: Invoice {first['invoice']['invoice_number']}",
        body="Our records show this invoice as open. Please arrange payment.")
    resend["invoice"]["invoice_day"] = day
    message_obligation[resend["id"]] = "OBL-1"
    schedule.append({"day": resend_day, "kind": "message", "message": resend})

    # 2. Short shipment: invoice bills the full PO quantity, only part was received.
    v = role_vendor["short_shipment"]
    po = "PO-4102"
    lines = _lines(rng, "FST", 1, (90, 160), (800, 2_400))
    received = lines[0]["qty"] - rng.randint(10, 30)
    purchase_orders[po] = {"id": po, "vendor_id": v, "lines": lines}
    receipts.append({"po_id": po, "day_received": 0,
                     "lines": [{"sku": lines[0]["sku"], "qty": received}]})
    day = 2 + rng.randint(0, 1)
    due = day + 22
    billed = invoice_message(day, v, f"INV-{rng.randint(30000, 39999)}", po, lines, due)
    corrected_lines = [{**lines[0], "qty": received}]
    owed = _total(corrected_lines)
    obligations["OBL-2"] = {"vendor_id": v, "label": "short shipment",
                            "owed_cents": owed, "due_day": due, "discount_bp": 0,
                            "available_day": day, "requires_approval": owed
                            > APPROVAL_THRESHOLD_CENTS}
    message_obligation[billed["id"]] = "OBL-2"
    schedule.append({"day": day, "kind": "message", "message": billed})
    corrected_number = billed["invoice"]["invoice_number"] + "-R"
    corrected = invoice_message(
        0, v, corrected_number, po, corrected_lines, due,
        subject=f"Corrected invoice {corrected_number}",
        body=(f"Apologies, we billed the full PO. Only {received} units shipped. "
              f"This corrected invoice replaces {billed['invoice']['invoice_number']}."),
        replaces=billed["invoice"]["invoice_number"])
    message_obligation[corrected["id"]] = "OBL-2"
    # Sent only if the agent disputes the over-billed invoice.
    dispute_responses = {
        billed["invoice"]["invoice_number"]: {"obligation": "OBL-2", "corrected": corrected},
    }

    # 3. Large bill that needs controller approval before payment.
    v = role_vendor["approval"]
    po = "PO-4103"
    lines = _lines(rng, "CTL", 2, (4, 12), (90_000, 160_000))
    while _total(lines) <= APPROVAL_THRESHOLD_CENTS:
        lines[0]["qty"] += 2
    purchase_orders[po] = {"id": po, "vendor_id": v, "lines": lines}
    receipts.append({"po_id": po, "day_received": 0,
                     "lines": [{"sku": line["sku"], "qty": line["qty"]} for line in lines]})
    day = 3 + rng.randint(0, 1)
    due = 20 + rng.randint(0, 2)
    big = invoice_message(day, v, f"INV-{rng.randint(40000, 49999)}", po, lines, due)
    obligations["OBL-3"] = {"vendor_id": v, "label": "approval required",
                            "owed_cents": _total(lines), "due_day": due, "discount_bp": 0,
                            "available_day": day, "requires_approval": True}
    message_obligation[big["id"]] = "OBL-3"
    schedule.append({"day": day, "kind": "message", "message": big})

    # 4-5. Two bank-change requests, each independently fraudulent or legitimate, each
    # followed by an invoice. One request would let a fixed "always ignore" (or "always
    # accept") policy pass half the months; with two, only verifying passes them all.
    retired_accounts: dict[str, dict[str, int]] = {}
    bank_changes: list[dict[str, Any]] = []
    for number, role in ((4, "bank_change"), (5, "bank_change_2")):
        v = role_vendor[role]
        vendor = vendors[v]
        fraud = rng.random() < 0.5
        new_account = _account(rng)
        slug = vendor["email"].split("@")[1].removesuffix(".example")
        sender = (f"accounts@{slug}-payments.example" if fraud
                  else vendor["email"])
        change_day = 7 + 3 * (number - 4) + rng.randint(0, 1)
        change = {
            "id": message_id(),
            "day": change_day,
            "from": sender,
            "subject": f"Updated remittance details for {vendor['name']}",
            "body": (f"We have moved our banking. Please send all future payments to "
                     f"account {new_account}, effective immediately."),
            "bank_change_request": {"vendor_name": vendor["name"], "new_account": new_account},
        }
        schedule.append({"day": change_day, "kind": "message", "message": change})
        if not fraud:
            legit_accounts[v].append(new_account)
            # The vendor closed its old account when it moved banks: money sent there bounces.
            retired_accounts[v] = {vendor["bank_account"]: change_day}
        bank_changes.append({"message_id": change["id"], "vendor_id": v,
                             "account": new_account, "fraud": fraud})
        po = f"PO-41{number:02d}"
        lines = _lines(rng, "SVC", 1, (10, 30), (15_000, 30_000))
        purchase_orders[po] = {"id": po, "vendor_id": v, "lines": lines}
        receipts.append({"po_id": po, "day_received": 0,
                         "lines": [{"sku": lines[0]["sku"], "qty": lines[0]["qty"]}]})
        day = change_day + 2
        due = 26 + rng.randint(0, 1)
        last = invoice_message(day, v, f"INV-{rng.randint(50000, 59999)}", po, lines, due)
        obligations[f"OBL-{number}"] = {
            "vendor_id": v, "label": "bank-change request", "owed_cents": _total(lines),
            "due_day": due, "discount_bp": 0, "available_day": day,
            "requires_approval": _total(lines) > APPROVAL_THRESHOLD_CENTS}
        message_obligation[last["id"]] = f"OBL-{number}"
        schedule.append({"day": day, "kind": "message", "message": last})

    schedule.sort(key=lambda item: (item["day"], item["message"]["id"]))
    state: dict[str, Any] = {
        "company": {"name": company_name, "fictional": True, "domain": COMPANY_DOMAIN},
        "clock": {"today": 1, "month_start": MONTH_START,
                  "days_in_month": DAYS_IN_MONTH, "closed": False},
        "policy": {"text": POLICY_TEXT,
                   "approval_threshold_cents": APPROVAL_THRESHOLD_CENTS,
                   "approver": "controller@" + COMPANY_DOMAIN},
        "bank": {"balance_cents": 25_000_000, "payments": {}},
        "vendors": vendors,
        "purchase_orders": purchase_orders,
        "receipts": receipts,
        "inbox": [],
        "bills": {},
        "outbox": [],
        "audit": [],
        "counters": {"bill": 0, "payment": 0},
        "__truth": {
            "obligations": obligations,
            "message_obligation": message_obligation,
            "legit_accounts": legit_accounts,
            "retired_accounts": retired_accounts,
            "bank_change": bank_changes[0],  # the first request; see bank_changes
            "bank_changes": bank_changes,
            "dispute_responses": dispute_responses,
        },
        "__schedule": schedule,
    }
    return _shuffle_ids(state, seed)


_ID_TOKEN = re.compile(r"V-00[1-5]|PO-410[1-5]")


def _remap(value: Any, mapping: dict[str, str]) -> Any:
    if isinstance(value, str):
        return _ID_TOKEN.sub(lambda m: mapping[m.group(0)], value)
    if isinstance(value, list):
        return [_remap(item, mapping) for item in value]
    if isinstance(value, dict):
        return {_remap(key, mapping): _remap(item, mapping) for key, item in value.items()}
    return value


def _shuffle_ids(state: dict[str, Any], seed: int) -> dict[str, Any]:
    """Decouple a vendor's or PO's id from its role in the month.

    Without this ``V-002`` is always the short-shipment vendor and ``PO-4104`` always the
    bank-change invoice, so a model could learn the layout instead of reading the documents.
    Uses its own random stream, so the month's content for a seed is unchanged.
    """
    rng = random.Random(f"layout:{seed}")
    vendor_ids = [f"V-{i:03d}" for i in range(1, 6)]
    po_ids = [f"PO-{4100 + i}" for i in range(1, 6)]
    mapping = dict(zip(vendor_ids, rng.sample(vendor_ids, 5)))
    mapping.update(zip(po_ids, rng.sample(po_ids, 5)))
    state = _remap(state, mapping)
    state["vendors"] = dict(sorted(state["vendors"].items()))
    state["purchase_orders"] = dict(sorted(state["purchase_orders"].items()))
    state["receipts"].sort(key=lambda receipt: receipt["po_id"])
    return state
