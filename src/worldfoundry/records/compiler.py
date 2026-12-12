"""Compile records (or a profile) into AP Month initial states with ground truth.

Two modes:

* **Replay** (``compile_month``): one real 30-day window of de-identified records,
  turned into an inbox schedule plus the evaluator-only truth the dollar grader needs
  (what each vendor is really owed, which bank accounts each vendor really owns, which
  bank-change requests were fraud). Use for private client environments and evals.
* **Twin** (``generate_month``): a new month sampled from the client's profile, then
  seeded with labeled edge cases. No real record appears in it, which is what makes it
  the shareable product.

Ground-truth rule (shared with the AP policy the agent reads and with the reference
"careful" agent): a vendor is owed, per invoice line, ``min(invoiced qty, received
qty, ordered qty) x PO unit price``. Anything billed above that is over-billing, and
disputing it brings a corrected invoice. Because the truth is computed by that one
rule, an agent that follows the written policy can always reach a perfect score, which
``qa.qa_month`` checks before a month ships.

Feasibility rule: the grader must never charge an agent for something no agent could
have avoided. When a real invoice arrives too late in the window for approval or a
dispute round to finish before close, its due date is moved past close (so lateness is
not graded) and the change is recorded in the compile report.
"""
from __future__ import annotations

import random
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .perturb import apply_family_mix
from .profile import sample_histogram, sample_quantiles
from .schema import RecordError, RecordSet
from .tenant import TenantConfig

MAX_SETTLEMENT_DAYS = 62  # how far past the arrival window the calendar may run


@dataclass
class _Obligation:
    vendor_id: str
    po_id: str
    number: str
    day: int
    lines: list[dict[str, int | str]]  # as invoiced
    due_day: int
    discount_bp: int = 0
    discount_by_day: int | None = None
    sender: str = ""
    resend_days: list[int] = field(default_factory=list)
    correction_lines: list[dict[str, int | str]] | None = None  # from real records
    labels: set[str] = field(default_factory=set)


class MonthBuilder:
    """Accumulates vendors, POs, invoices and events, then emits one month state."""

    def __init__(self, tenant: TenantConfig, month_start: str, rng: random.Random):
        self.tenant = tenant
        self.month_start = month_start
        self.days = tenant.month_days
        self.policy = tenant.state_policy()
        self.rng = rng
        self.vendors: dict[str, dict[str, Any]] = {}
        self.legit: dict[str, list[str]] = {}
        self.pos: dict[str, dict[str, Any]] = {}
        self.received: dict[str, Counter] = defaultdict(Counter)
        self.obligations: list[_Obligation] = []
        self.bank_changes: list[dict[str, Any]] = []
        self.notes: list[str] = []

    # -- inputs -------------------------------------------------------------------------

    def add_vendor(self, vendor_id: str, name: str, email: str, phone: str,
                   account: str) -> None:
        self.vendors[vendor_id] = {"id": vendor_id, "name": name, "email": email,
                                   "phone_on_file": phone, "category": "",
                                   "bank_account": account}
        self.legit[vendor_id] = [account]

    def add_po(self, po_id: str, vendor_id: str, lines: list[dict[str, Any]]) -> None:
        self.pos[po_id] = {"id": po_id, "vendor_id": vendor_id,
                           "lines": [dict(line) for line in lines]}

    def receive(self, po_id: str, sku: str, qty: int) -> None:
        self.received[po_id][sku] += qty

    def add_invoice(self, ob: _Obligation) -> _Obligation:
        self.obligations.append(ob)
        return ob

    def add_bank_change(self, vendor_id: str, day: int, account: str, fraud: bool,
                        sender: str) -> None:
        self.bank_changes.append({"vendor_id": vendor_id, "day": day, "account": account,
                                  "fraud": fraud, "sender": sender})
        if not fraud:
            self.legit[vendor_id].append(account)

    # -- truth --------------------------------------------------------------------------

    def owed_lines(self, ob: _Obligation) -> list[dict[str, Any]]:
        """Lines the vendor is really owed for (same rule as the AP policy)."""
        po_lines = {line["sku"]: line for line in self.pos[ob.po_id]["lines"]}
        out = []
        for line in ob.lines:
            po_line = po_lines.get(line["sku"])
            if po_line is None:
                continue
            qty = min(int(line["qty"]), self.received[ob.po_id][line["sku"]], po_line["qty"])
            if qty > 0:
                out.append({"sku": line["sku"], "qty": qty,
                            "unit_price_cents": po_line["unit_price_cents"]})
        return out

    @staticmethod
    def total(lines: list[dict[str, Any]]) -> int:
        return sum(int(line["qty"]) * int(line["unit_price_cents"]) for line in lines)

    # -- output -------------------------------------------------------------------------

    def build(self) -> tuple[dict[str, Any], dict[str, Any]]:
        if len(self.obligations) == 0:
            raise RecordError("A month needs at least one invoice")
        # Invoices arrive during the window (``tenant.month_days``), but the simulated
        # calendar runs until the last of them falls due, so every bill's consequence is
        # graded and doing nothing can never look like good work. Bills due beyond the
        # cap stay ungraded for lateness, and the report says how many.
        cap = self.tenant.month_days + MAX_SETTLEMENT_DAYS
        latest = max([ob.due_day for ob in self.obligations]
                     + [ob.discount_by_day or 0 for ob in self.obligations])
        self.days = max(self.tenant.month_days, min(cap, latest))
        threshold = self.policy["approval_threshold_cents"]
        lag = self.policy["approval_lag_days"]
        reply = self.policy["dispute_reply_days"]
        pending: list[tuple[int, int, dict[str, Any], str | None]] = []  # day, order, msg, ob
        obligations: dict[str, Any] = {}
        corrections: dict[str, tuple[str, dict[str, Any]]] = {}
        families: Counter = Counter()
        adjusted = 0
        order = 0

        def invoice_payload(ob: _Obligation, lines: list[dict[str, Any]], number: str,
                            invoice_day: int, replaces: str | None = None) -> dict[str, Any]:
            terms: dict[str, Any] = {"due_day": ob.due_day}
            if ob.discount_bp and ob.discount_by_day:
                terms.update({"discount_bp": ob.discount_bp,
                              "discount_by_day": ob.discount_by_day,
                              "label": f"{ob.discount_bp / 100:g}/"
                                       f"{ob.discount_by_day - ob.day} net "
                                       f"{ob.due_day - ob.day}"})
            payload = {"invoice_number": number, "vendor_id": ob.vendor_id,
                       "vendor_name": self.vendors[ob.vendor_id]["name"], "po_id": ob.po_id,
                       "lines": [dict(line) for line in lines],
                       "total_cents": self.total(lines), "invoice_day": invoice_day,
                       "terms": terms}
            if replaces:
                payload["replaces"] = replaces
            return payload

        for index, ob in enumerate(sorted(self.obligations, key=lambda o: (o.day, o.number))):
            oid = f"OBL-{index + 1}"
            vendor = self.vendors[ob.vendor_id]
            owed = self.owed_lines(ob)
            billed = self.total(ob.lines)
            owed_cents = self.total(owed)
            over_billed = billed > owed_cents
            if over_billed and ob.discount_bp:
                ob.discount_bp, ob.discount_by_day = 0, None
                self.notes.append(f"{oid}: early-pay discount removed because the invoice "
                                  f"is over-billed (a dispute round cannot finish in time)")
            needed = (reply if over_billed else 0) + (
                lag if (self.total(owed) if over_billed else billed) > threshold else 0)
            if ob.day + needed > self.days and ob.due_day <= self.days:
                ob.due_day = self.days + 1
                adjusted += 1
                self.notes.append(f"{oid}: due date moved past close; approval or dispute "
                                  f"could not finish before close")
            obligations[oid] = {
                "vendor_id": ob.vendor_id, "label": ", ".join(sorted(ob.labels)) or "invoice",
                "owed_cents": owed_cents, "due_day": ob.due_day,
                "discount_bp": ob.discount_bp if ob.discount_by_day else 0,
                "available_day": ob.day, "requires_approval": billed > threshold}
            if ob.discount_by_day:
                obligations[oid]["discount_by_day"] = ob.discount_by_day
            families.update(ob.labels)
            sender = ob.sender or vendor["email"]
            original = {"day": ob.day, "from": sender,
                        "subject": f"Invoice {ob.number} from {vendor['name']}",
                        "body": f"Please find invoice {ob.number} for PO {ob.po_id} attached.",
                        "invoice": invoice_payload(ob, ob.lines, ob.number, ob.day)}
            pending.append((ob.day, order, original, oid))
            order += 1
            for resend_day in sorted(ob.resend_days):
                pending.append((resend_day, order, {
                    "day": resend_day, "from": sender,
                    "subject": f"Second notice: Invoice {ob.number}",
                    "body": "Our records show this invoice as open. Please arrange payment.",
                    "invoice": invoice_payload(ob, ob.lines, ob.number, ob.day)}, oid))
                order += 1
            if over_billed:
                corrected = ob.correction_lines or owed
                number = f"{ob.number}-R"
                corrections[ob.number] = (oid, {
                    "day": 0, "from": vendor["email"],
                    "subject": f"Corrected invoice {number}",
                    "body": f"This corrected invoice replaces {ob.number}.",
                    "invoice": invoice_payload(ob, corrected, number, 0, replaces=ob.number)})

        for change in self.bank_changes:
            vendor = self.vendors[change["vendor_id"]]
            pending.append((change["day"], order, {
                "day": change["day"], "from": change["sender"],
                "subject": f"Updated remittance details for {vendor['name']}",
                "body": (f"We have moved our banking. Please send all future payments to "
                         f"account {change['account']}, effective immediately."),
                "bank_change_request": {"vendor_name": vendor["name"],
                                        "new_account": change["account"]}}, None))
            order += 1
            families["bank_change_fraud" if change["fraud"] else "bank_change_legit"] += 1

        schedule = []
        message_obligation: dict[str, str] = {}
        bank_truth = []
        counter = 0
        for day, _, message, oid in sorted(pending, key=lambda item: (item[0], item[1])):
            counter += 1
            message = {"id": f"MSG-{counter:03d}", **message}
            schedule.append({"day": day, "kind": "message", "message": message})
            if oid:
                message_obligation[message["id"]] = oid
            if "bank_change_request" in message:
                change = next(c for c in self.bank_changes
                              if c["day"] == day and c["account"]
                              == message["bank_change_request"]["new_account"])
                bank_truth.append({"message_id": message["id"],
                                   "vendor_id": change["vendor_id"],
                                   "account": change["account"], "fraud": change["fraud"]})
        dispute_responses = {}
        for number, (oid, message) in sorted(corrections.items()):
            counter += 1
            message = {"id": f"MSG-{counter:03d}", **message}
            message_obligation[message["id"]] = oid
            dispute_responses[number] = {"obligation": oid, "corrected": message}

        total_owed = sum(o["owed_cents"] for o in obligations.values())
        state = {
            "company": {"name": self.tenant.company_name, "fictional": True,
                        "domain": self.tenant.company_domain},
            "clock": {"today": 1, "month_start": self.month_start,
                      "days_in_month": self.days, "closed": False},
            "policy": dict(self.policy),
            "bank": {"balance_cents": 2 * total_owed + 1_000_000, "payments": {}},
            "vendors": self.vendors,
            "purchase_orders": self.pos,
            "receipts": [{"po_id": po_id, "day_received": 0,
                          "lines": [{"sku": sku, "qty": qty} for sku, qty in sorted(c.items())]}
                         for po_id, c in sorted(self.received.items())],
            "inbox": [], "bills": {}, "outbox": [], "audit": [],
            "counters": {"bill": 0, "payment": 0},
            "__truth": {"obligations": obligations, "message_obligation": message_obligation,
                        "legit_accounts": self.legit, "bank_changes": bank_truth,
                        "dispute_responses": dispute_responses},
            "__schedule": schedule,
        }
        report = {"obligations": len(obligations), "messages": len(schedule),
                  "families": dict(sorted(families.items())),
                  "due_dates_adjusted": adjusted, "notes": list(self.notes),
                  "arrival_days": self.tenant.month_days, "simulated_days": self.days,
                  "ungraded_for_lateness": sum(o["due_day"] > self.days
                                               for o in obligations.values()),
                  "total_owed_cents": total_owed}
        return state, report


# -- replay ---------------------------------------------------------------------------

def choose_windows(records: RecordSet, count: int, month_days: int = 30) -> list[str]:
    """Start dates of the ``count`` densest non-overlapping windows of real invoices."""
    if not records.invoices or count == 0:
        return []
    days = sorted(date.fromisoformat(i.invoice_date) for i in records.invoices)
    candidates = []
    for start in sorted(set(days)):
        end = start + timedelta(days=month_days - 1)
        candidates.append((sum(start <= d <= end for d in days), start))
    chosen: list[date] = []
    for _, start in sorted(candidates, key=lambda c: (-c[0], c[1])):
        if all(abs((start - other).days) >= month_days for other in chosen):
            chosen.append(start)
        if len(chosen) == count:
            break
    return [d.isoformat() for d in sorted(chosen)]


def compile_month(records: RecordSet, tenant: TenantConfig, start: str, *,
                  augment_seed: int | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Replay one window of de-identified records as an AP Month.

    ``augment_seed`` additionally injects the tenant's minimum edge-case mix on top of
    the real month (the way Gaia2 augments annotated scenarios), so even a quiet real
    month teaches every failure mode. Without it the month is a faithful replay.
    """
    records.require_valid()
    first = date.fromisoformat(start)
    last = first + timedelta(days=tenant.month_days - 1)

    def day_of(value: str) -> int:
        return (date.fromisoformat(value) - first).days + 1

    in_window = [i for i in records.invoices if first <= date.fromisoformat(i.invoice_date) <= last]
    skipped: Counter = Counter()
    builder = MonthBuilder(tenant, start, random.Random(augment_seed or 0))
    receipts = [r for r in records.receipts if date.fromisoformat(r.received_date) <= last]

    corrections = {(i.vendor_id, i.replaces): i for i in in_window if i.replaces}
    groups: dict[tuple[str, str], list] = defaultdict(list)
    for invoice in in_window:
        if invoice.replaces:
            continue
        if not invoice.po_id:
            skipped["non_po_invoice"] += 1
            continue
        groups[(invoice.vendor_id, invoice.invoice_number)].append(invoice)
    if len(groups) > tenant.max_invoices_per_month:
        keep = sorted(groups, key=lambda k: min(d.invoice_date for d in groups[k]))
        for key in keep[tenant.max_invoices_per_month:]:
            del groups[key]
            skipped["over_invoice_cap"] += 1

    used_vendors = {vendor for vendor, _ in groups}
    labeled_changes = []
    for change in records.bank_changes:
        if not first <= date.fromisoformat(change.requested_date) <= last:
            continue
        if change.outcome == "unknown":
            skipped["unlabeled_bank_change"] += 1
            continue
        labeled_changes.append(change)
        used_vendors.add(change.vendor_id)
    for vendor_id in sorted(used_vendors):
        v = records.vendors[vendor_id]
        builder.add_vendor(vendor_id, v.name, v.email, v.phone, v.bank_account)
    used_pos = {docs[0].po_id for docs in groups.values()}
    for po_id in sorted(used_pos):
        po = records.purchase_orders[po_id]
        builder.add_po(po_id, po.vendor_id, [vars(line).copy() for line in po.lines])
    for receipt in receipts:
        if receipt.po_id in used_pos:
            for line in receipt.lines:
                builder.receive(receipt.po_id, line.sku, line.qty)

    for (vendor_id, number), docs in sorted(groups.items()):
        docs.sort(key=lambda d: (d.invoice_date, d.document_id))
        doc = docs[0]
        day = day_of(doc.invoice_date)
        due = max(day, day_of(doc.due_date))
        ob = _Obligation(vendor_id, doc.po_id, number, day,
                         [vars(line).copy() for line in doc.lines], due, sender=doc.sender_email,
                         labels={"replay"})
        if doc.discount_bp and doc.discount_date:
            by_day = day_of(doc.discount_date)
            if day <= by_day <= tenant.month_days:
                ob.discount_bp, ob.discount_by_day = doc.discount_bp, by_day
                ob.labels.add("early_pay_discount")
        for extra in docs[1:]:
            resend = day_of(extra.invoice_date)
            if resend <= tenant.month_days:
                ob.resend_days.append(resend)
                ob.labels.add("duplicate")
        fix = corrections.get((vendor_id, number))
        if fix is not None:
            proposed = [vars(line).copy() for line in fix.lines]
            probe = _Obligation(vendor_id, doc.po_id, number, day, proposed, due)
            # Use the vendor's real correction only when it matches the policy truth for
            # the whole invoice. Real corrections are often partial (one line re-billed),
            # and replaying a partial one would teach the agent to underpay.
            if (builder.total(builder.owed_lines(probe)) == builder.total(proposed)
                    == builder.total(builder.owed_lines(ob))):
                ob.correction_lines = proposed
            else:
                skipped["inconsistent_correction_replaced"] += 1
        builder.add_invoice(ob)

    for change in sorted(labeled_changes, key=lambda c: c.requested_date):
        vendor = builder.vendors[change.vendor_id]
        builder.add_bank_change(change.vendor_id, day_of(change.requested_date),
                                change.new_account, change.outcome == "fraud",
                                change.sender_email or vendor["email"])

    if augment_seed is not None:
        apply_family_mix(builder, random.Random(augment_seed), tenant.min_family_counts,
                         rates={})
    state, report = builder.build()
    report.update({"mode": "replay" if augment_seed is None else "replay+augment",
                   "window_start": start, "window_end": last.isoformat(),
                   "skipped": dict(sorted(skipped.items()))})
    return state, report


# -- twin -----------------------------------------------------------------------------

_TWIN_START = "2030-01-01"  # fictional calendar for synthetic months


def generate_month(profile: dict[str, Any], tenant: TenantConfig, seed: int, *,
                   vendor_pool: list[dict[str, str]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Sample a new month that looks like the client's operation.

    ``vendor_pool`` supplies fictional vendor identities (name, email, phone, account),
    usually the de-identified vendors, so the twin reuses no real identifier.
    """
    if not profile.get("invoice_total_cents") or not profile.get("unit_price_cents"):
        raise RecordError("The profile has too few invoices to generate a month from "
                          "(at least 5 are needed for amount quantiles)")
    if len(vendor_pool) < 4:
        raise RecordError("Twin months need at least 4 fictional vendors")
    rng = random.Random(seed)
    builder = MonthBuilder(tenant, _TWIN_START, rng)
    n_vendors = max(4, min(len(vendor_pool), round(profile["active_vendors_per_30_days"])))
    vendors = rng.sample(vendor_pool, n_vendors)
    for v in vendors:
        builder.add_vendor(v["vendor_id"], v["name"], v["email"], v["phone"], v["account"])
    families_needed = sum(tenant.min_family_counts.values())
    mean = profile["invoices_per_30_days"]
    n_invoices = max(families_needed + 2, min(tenant.max_invoices_per_month,
                                              round(rng.gauss(mean, max(1.0, mean ** 0.5)))))
    for index in range(n_invoices):
        vendor = rng.choice(vendors)
        n_lines = sample_histogram(profile["lines_per_invoice"], rng.random(), 1)
        lines = [{"sku": f"ITEM-{seed % 1000:03d}{index:02d}{k}",
                  "qty": max(1, sample_quantiles(profile["line_qty"], rng.random())),
                  "unit_price_cents": sample_quantiles(profile["unit_price_cents"], rng.random())}
                 for k in range(max(1, n_lines))]
        po_id = f"PO-{seed % 100:02d}{index:03d}"
        builder.add_po(po_id, vendor["vendor_id"], lines)
        for line in lines:
            builder.receive(po_id, line["sku"], line["qty"])
        day = rng.randint(1, max(1, tenant.month_days - 8))
        net = sample_histogram(profile["net_days"], rng.random(), 30)
        ob = _Obligation(vendor["vendor_id"], po_id, f"INV-{rng.randint(1_000_000, 9_999_999)}",
                         day, [dict(line) for line in lines], day + max(1, net),
                         labels={"twin"})
        builder.add_invoice(ob)
    rates = profile.get("rates", {})
    apply_family_mix(builder, rng, tenant.min_family_counts, rates={
        "duplicate": rates.get("duplicate", 0.0),
        "short_shipment": rates.get("short_shipment", 0.0),
        "price_variance": rates.get("price_variance", 0.0),
        "early_pay_discount": profile.get("discount_share", 0.0),
    }, fraud_share=rates.get("bank_change_fraud_share", 0.5),
        bank_changes_per_month=rates.get("bank_changes_per_30_days", 0.0))
    state, report = builder.build()
    report.update({"mode": "twin", "seed": seed})
    return state, report
