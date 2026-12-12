"""De-identify a canonical record set before it becomes an environment.

What it does, and why:

* **Keyed pseudonyms.** Every identifier (vendor, PO, invoice, payment, bank account,
  SKU) is replaced with a value derived from ``HMAC-SHA256(tenant_key, kind:value)``.
  The same input always maps to the same pseudonym within a tenant, so joins survive
  (the vendor on an invoice is still the vendor on the payment), but nobody without
  the key can recompute or reverse the mapping. Keep the key in the client's secret
  manager; deleting it later makes the link back to the source permanently impossible.
* **Fictional surface.** Vendor names become invented names, email domains become
  reserved ``.example`` domains (RFC 2606) and phone numbers use the 555-01xx block,
  so nothing in an environment can reach or name a real business.
* **Signals that matter are kept.** A bank-change email from a domain that differs from
  the vendor's own becomes a look-alike of the vendor's *fictional* domain; dates
  shift by a whole number of weeks (weekday patterns survive); amounts can be scaled
  by one tenant-wide factor (ratios and thresholds survive).
* **Residual-leak scan.** After transformation, the output is searched for every
  sensitive string from the input. Any hit stops the run.

Pseudonymised data is still personal data under the GDPR when someone holds the key
(EDPB Guidelines 01/2025 on pseudonymisation), so treat de-identified *private* bundles
as the client's confidential data. Only bundles built in ``shareable`` mode (amounts
scaled, plus synthetic months generated from the profile) are candidates for sale to
third parties, and only with the client's written permission.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .schema import (
    BankChange,
    Invoice,
    Line,
    Payment,
    PurchaseOrder,
    Receipt,
    RecordError,
    RecordSet,
    Vendor,
)

_SYLLABLES = ("bra", "cal", "dor", "fen", "gal", "hart", "kel", "lor", "mar", "nor", "ost",
              "pel", "quin", "ros", "sel", "tor", "val", "wex", "yar", "zen", "ard", "bel",
              "cor", "dun", "esk", "far", "gry", "hol", "isk", "jor", "kar", "lun")
_SUFFIXES = ("Supply", "Industrial", "Components", "Services", "Logistics", "Materials",
             "Systems", "Fabrication", "Distribution", "Works")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_DIGITS = re.compile(r"\d[\d -]{6,}\d")


def _domain(email: str) -> str:
    return email.rsplit("@", 1)[1].lower() if "@" in email else ""


@dataclass
class DeidReport:
    counts: dict[str, int] = field(default_factory=dict)
    dates_shifted: bool = False
    amounts_scaled: bool = False
    leaks: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"counts": dict(self.counts), "dates_shifted": self.dates_shifted,
                "amounts_scaled": self.amounts_scaled, "leaks_found": len(self.leaks)}


class Deidentifier:
    """Deterministic, keyed de-identification for one tenant."""

    def __init__(self, key: bytes, *, shift_dates: bool = True, scale_amounts: bool = False):
        if not isinstance(key, bytes) or len(key) < 32:
            raise RecordError("The de-identification key must be at least 32 random bytes")
        self._key = key
        self.shift_dates = shift_dates
        self.scale_amounts = scale_amounts
        digest = self._digest("tenant:date-shift")
        self._shift_days = -7 * (1 + int(digest[:8], 16) % 52) if shift_dates else 0
        scale_digest = self._digest("tenant:amount-scale")
        # One factor for the whole tenant, between 0.90 and 1.10.
        self.amount_factor = (0.90 + (int(scale_digest[:8], 16) % 2001) / 10_000
                              if scale_amounts else 1.0)
        self._names: dict[str, str] = {}
        self._used_names: set[str] = set()

    @classmethod
    def from_env(cls, variable: str = "WF_DEID_KEY", **options: Any) -> Deidentifier:
        """Read a hex key from an environment variable (never from a file in the repo)."""
        value = os.environ.get(variable)
        if not value:
            raise RecordError(f"Set {variable} to a hex key of at least 32 bytes "
                              f"(for example: python -c 'import secrets; "
                              f"print(secrets.token_hex(32))')")
        try:
            key = bytes.fromhex(value)
        except ValueError as exc:
            raise RecordError(f"{variable} must be hex") from exc
        return cls(key, **options)

    # -- primitives -------------------------------------------------------------------

    def _digest(self, text: str) -> str:
        return hmac.new(self._key, text.encode("utf-8"), hashlib.sha256).hexdigest()

    def token(self, kind: str, value: str, length: int = 8) -> str:
        return self._digest(f"{kind}:{value}")[:length].upper()

    def number(self, kind: str, value: str, digits: int) -> str:
        return str(int(self._digest(f"{kind}:{value}"), 16))[-digits:].zfill(digits)

    def vendor_id(self, value: str) -> str:
        return f"V-{self.token('vendor', value, 6)}"

    def po_id(self, value: str) -> str:
        return f"PO-{self.number('po', value, 6)}" if value else ""

    def invoice_number(self, vendor_id: str, value: str) -> str:
        return f"INV-{self.number('invoice', vendor_id + '|' + value, 7)}" if value else ""

    def sku(self, value: str) -> str:
        return f"ITEM-{self.token('sku', value, 5)}"

    def account(self, value: str) -> str:
        if not value:
            return ""
        digits = self.number("account", value, 12)
        return f"{digits[:8]}-{digits[8:]}"

    def phone(self, value: str) -> str:
        return f"+1-555-01{self.number('phone', value, 2)}" if value else ""

    def vendor_name(self, vendor_id: str) -> str:
        if vendor_id in self._names:
            return self._names[vendor_id]
        attempt = 0
        while True:
            digest = self._digest(f"vendor-name:{vendor_id}:{attempt}")
            picks = [int(digest[i:i + 4], 16) for i in range(0, 12, 4)]
            stem = (_SYLLABLES[picks[0] % len(_SYLLABLES)]
                    + _SYLLABLES[picks[1] % len(_SYLLABLES)]).capitalize()
            name = f"{stem} {_SUFFIXES[picks[2] % len(_SUFFIXES)]}"
            if name not in self._used_names:
                self._used_names.add(name)
                self._names[vendor_id] = name
                return name
            attempt += 1

    @staticmethod
    def slug(name: str) -> str:
        return re.sub(r"[^a-z0-9]", "", name.lower())

    def day(self, value: str) -> str:
        if not value:
            return ""
        return (date.fromisoformat(value) + timedelta(days=self._shift_days)).isoformat()

    def cents(self, value: int) -> int:
        return round(value * self.amount_factor) if self.scale_amounts else value

    def scrub_text(self, text: str) -> str:
        """Remove email addresses and long digit runs from free text."""
        text = _EMAIL.sub("[email removed]", text)
        return _DIGITS.sub("[number removed]", text)

    # -- record set -------------------------------------------------------------------

    def deidentify(self, records: RecordSet, *, allow_leaks: bool = False
                   ) -> tuple[RecordSet, DeidReport]:
        records.require_valid()
        report = DeidReport(dates_shifted=self.shift_dates, amounts_scaled=self.scale_amounts)
        out = RecordSet()
        vendor_domain: dict[str, str] = {}  # source vendor id -> source email domain
        new_domain: dict[str, str] = {}  # source vendor id -> fictional domain

        for source_id, vendor in sorted(records.vendors.items()):
            new_id = self.vendor_id(source_id)
            name = self.vendor_name(new_id)
            domain = f"{self.slug(name)}.example"
            vendor_domain[source_id] = _domain(vendor.email)
            new_domain[source_id] = domain
            out.vendors[new_id] = Vendor(
                new_id, name, f"billing@{domain}", self.phone(vendor.phone or source_id),
                self.account(vendor.bank_account), "")

        def sender(source_vendor: str, email: str) -> str:
            """Keep the one signal that matters: same domain as the vendor, or not."""
            if not email:
                return ""
            if _domain(email) == vendor_domain[source_vendor]:
                return f"accounts@{new_domain[source_vendor]}"
            look_alike = new_domain[source_vendor].removesuffix(".example")
            tail = self.token("lookalike", _domain(email), 4).lower()
            return f"accounts@{look_alike}-{tail}.example"

        def lines(items: list[Line]) -> list[Line]:
            return [Line(self.sku(item.sku), item.qty, self.cents(item.unit_price_cents))
                    for item in items]

        for po in records.purchase_orders.values():
            new_po = self.po_id(po.po_id)
            out.purchase_orders[new_po] = PurchaseOrder(new_po, self.vendor_id(po.vendor_id),
                                                        lines(po.lines))
        out.receipts = [Receipt(self.po_id(r.po_id), self.day(r.received_date),
                                [Line(self.sku(item.sku), item.qty) for item in r.lines])
                        for r in records.receipts]
        for invoice in records.invoices:
            vendor_id = self.vendor_id(invoice.vendor_id)
            number = self.invoice_number(vendor_id, invoice.invoice_number)
            out.invoices.append(Invoice(
                document_id=f"DOC-{self.token('document', invoice.document_id, 10)}",
                invoice_number=number, vendor_id=vendor_id, po_id=self.po_id(invoice.po_id),
                invoice_date=self.day(invoice.invoice_date), due_date=self.day(invoice.due_date),
                lines=lines(invoice.lines), discount_bp=invoice.discount_bp,
                discount_date=self.day(invoice.discount_date),
                sender_email=sender(invoice.vendor_id, invoice.sender_email),
                replaces=self.invoice_number(vendor_id, invoice.replaces)))
        out.payments = [Payment(
            f"PAY-{self.token('payment', p.payment_id, 8)}", self.vendor_id(p.vendor_id),
            self.invoice_number(self.vendor_id(p.vendor_id), p.invoice_number),
            self.day(p.paid_date), self.cents(p.amount_cents), self.account(p.account))
            for p in records.payments]
        out.bank_changes = [BankChange(
            f"BCR-{self.token('bank-change', c.request_id, 8)}", self.vendor_id(c.vendor_id),
            self.day(c.requested_date), sender(c.vendor_id, c.sender_email),
            self.account(c.new_account), c.outcome) for c in records.bank_changes]

        report.counts = {"vendors": len(out.vendors), "purchase_orders": len(out.purchase_orders),
                         "receipts": len(out.receipts), "invoices": len(out.invoices),
                         "payments": len(out.payments), "bank_changes": len(out.bank_changes)}
        report.leaks = scan_for_leaks(records, json.dumps(out.to_dict()))
        if report.leaks and not allow_leaks:
            kinds = sorted({leak["kind"] for leak in report.leaks})
            raise RecordError(f"De-identified output still contains {len(report.leaks)} "
                              f"source value(s) ({', '.join(kinds)}). Nothing was written.")
        out.require_valid()
        return out, report


def sensitive_values(records: RecordSet) -> dict[str, str]:
    """Every source string that must not survive de-identification (value -> kind)."""
    values: dict[str, str] = {}

    def add(value: str, kind: str, minimum: int = 5) -> None:
        if value and len(value) >= minimum:
            values[value.lower()] = kind

    for vendor in records.vendors.values():
        add(vendor.vendor_id, "vendor id")
        add(vendor.name, "vendor name", 4)
        add(vendor.email, "email")
        add(_domain(vendor.email).split(".")[0], "email domain")
        add(vendor.phone, "phone")
        add(vendor.bank_account, "bank account")
    for po in records.purchase_orders.values():
        add(po.po_id, "po id")
        for line in po.lines:
            add(line.sku, "sku")
    for invoice in records.invoices:
        add(invoice.invoice_number, "invoice number")
        add(invoice.sender_email, "email")
    for payment in records.payments:
        add(payment.payment_id, "payment id")
        add(payment.account, "bank account")
    for change in records.bank_changes:
        add(change.sender_email, "email")
        add(change.new_account, "bank account")
        add(change.request_id, "request id")
    return values


def scan_for_leaks(source: RecordSet, output_text: str) -> list[dict[str, str]]:
    """Find source values in the output. A value counts only as a whole token (not as
    part of a longer run of letters or digits), so a vendor number like 10001 does not
    match inside an unrelated generated account number. Findings carry a hash of the
    value, never the value itself, so the report is safe to store."""
    haystack = output_text.lower()
    leaks = []
    for value, kind in sorted(sensitive_values(source).items()):
        if re.search(r"(?<![a-z0-9])" + re.escape(value) + r"(?![a-z0-9])", haystack):
            leaks.append({"kind": kind,
                          "value_hash": hashlib.sha256(value.encode()).hexdigest()[:12]})
    return leaks


def scaled_policy(policy: dict[str, Any], deid: Deidentifier) -> dict[str, Any]:
    """Scale every ``*_cents`` threshold in a policy by the tenant's amount factor, so an
    approval limit keeps the same meaning after amounts are scaled."""
    return {key: deid.cents(value) if key.endswith("_cents") and isinstance(value, int)
            else value for key, value in policy.items()}


__all__ = ["DeidReport", "Deidentifier", "scaled_policy", "scan_for_leaks",
           "sensitive_values"]
