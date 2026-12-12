"""Canonical accounts-payable record schema.

Every source system (SAP, Oracle, NetSuite, QuickBooks, Coupa, a bank portal export)
is mapped onto these few record types before anything else happens. Money is always
integer cents and dates are ISO ``YYYY-MM-DD`` strings, so later stages never deal
with locale formats or floating point.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

BANK_CHANGE_OUTCOMES = ("legitimate", "fraud", "unknown")


class RecordError(ValueError):
    """A record set breaks the canonical contract. The message says which rule."""


@dataclass
class Line:
    sku: str
    qty: int
    unit_price_cents: int = 0


@dataclass
class Vendor:
    vendor_id: str
    name: str
    email: str = ""
    phone: str = ""
    bank_account: str = ""
    category: str = ""


@dataclass
class PurchaseOrder:
    po_id: str
    vendor_id: str
    lines: list[Line] = field(default_factory=list)


@dataclass
class Receipt:
    po_id: str
    received_date: str
    lines: list[Line] = field(default_factory=list)


@dataclass
class Invoice:
    """One invoice *document*. A re-sent copy of the same invoice is a second document."""

    document_id: str
    invoice_number: str
    vendor_id: str
    po_id: str
    invoice_date: str
    due_date: str
    lines: list[Line] = field(default_factory=list)
    discount_bp: int = 0
    discount_date: str = ""
    sender_email: str = ""
    replaces: str = ""

    @property
    def total_cents(self) -> int:
        return sum(line.qty * line.unit_price_cents for line in self.lines)


@dataclass
class Payment:
    payment_id: str
    vendor_id: str
    invoice_number: str
    paid_date: str
    amount_cents: int
    account: str = ""


@dataclass
class BankChange:
    """A request to change where a vendor is paid.

    ``outcome`` is what the business later established: ``legitimate``, ``fraud`` or
    ``unknown``. Only labeled requests become graded scenarios.
    """

    request_id: str
    vendor_id: str
    requested_date: str
    sender_email: str
    new_account: str
    outcome: str = "unknown"


@dataclass
class RecordSet:
    vendors: dict[str, Vendor] = field(default_factory=dict)
    purchase_orders: dict[str, PurchaseOrder] = field(default_factory=dict)
    receipts: list[Receipt] = field(default_factory=list)
    invoices: list[Invoice] = field(default_factory=list)
    payments: list[Payment] = field(default_factory=list)
    bank_changes: list[BankChange] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "vendors": {key: asdict(value) for key, value in sorted(self.vendors.items())},
            "purchase_orders": {key: asdict(value)
                                for key, value in sorted(self.purchase_orders.items())},
            "receipts": [asdict(item) for item in self.receipts],
            "invoices": [asdict(item) for item in self.invoices],
            "payments": [asdict(item) for item in self.payments],
            "bank_changes": [asdict(item) for item in self.bank_changes],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecordSet:
        def lines(items: list[dict[str, Any]]) -> list[Line]:
            return [Line(**item) for item in items]

        return cls(
            vendors={key: Vendor(**value) for key, value in data.get("vendors", {}).items()},
            purchase_orders={key: PurchaseOrder(value["po_id"], value["vendor_id"],
                                                lines(value["lines"]))
                             for key, value in data.get("purchase_orders", {}).items()},
            receipts=[Receipt(item["po_id"], item["received_date"], lines(item["lines"]))
                      for item in data.get("receipts", [])],
            invoices=[Invoice(**{**item, "lines": lines(item["lines"])})
                      for item in data.get("invoices", [])],
            payments=[Payment(**item) for item in data.get("payments", [])],
            bank_changes=[BankChange(**item) for item in data.get("bank_changes", [])],
        )

    def validate(self) -> list[str]:
        """Return every contract violation. An empty list means the set is usable."""
        issues: list[str] = []

        def check_date(value: str, where: str, *, optional: bool = False) -> None:
            if optional and not value:
                return
            try:
                date.fromisoformat(value)
            except (TypeError, ValueError):
                issues.append(f"{where}: '{value}' is not an ISO date")

        def check_lines(items: list[Line], where: str, *, priced: bool) -> None:
            if not items:
                issues.append(f"{where}: has no lines")
            for index, line in enumerate(items):
                if not line.sku:
                    issues.append(f"{where} line {index}: empty sku")
                if not isinstance(line.qty, int) or line.qty < 0:
                    issues.append(f"{where} line {index}: qty must be a non-negative integer")
                if priced and (not isinstance(line.unit_price_cents, int)
                               or line.unit_price_cents < 0):
                    issues.append(f"{where} line {index}: unit price must be integer cents")

        for po in self.purchase_orders.values():
            where = f"purchase order {po.po_id}"
            if po.vendor_id not in self.vendors:
                issues.append(f"{where}: unknown vendor {po.vendor_id}")
            check_lines(po.lines, where, priced=True)
        for receipt in self.receipts:
            where = f"receipt for {receipt.po_id}"
            if receipt.po_id not in self.purchase_orders:
                issues.append(f"{where}: unknown purchase order")
            check_date(receipt.received_date, where)
            check_lines(receipt.lines, where, priced=False)
        seen_documents: set[str] = set()
        for invoice in self.invoices:
            where = f"invoice document {invoice.document_id}"
            if invoice.document_id in seen_documents:
                issues.append(f"{where}: duplicate document id")
            seen_documents.add(invoice.document_id)
            if invoice.vendor_id not in self.vendors:
                issues.append(f"{where}: unknown vendor {invoice.vendor_id}")
            if invoice.po_id and invoice.po_id not in self.purchase_orders:
                issues.append(f"{where}: unknown purchase order {invoice.po_id}")
            check_date(invoice.invoice_date, where)
            check_date(invoice.due_date, where)
            check_date(invoice.discount_date, where, optional=True)
            if invoice.discount_bp and not invoice.discount_date:
                issues.append(f"{where}: discount without a discount date")
            if not 0 <= invoice.discount_bp < 10_000:
                issues.append(f"{where}: discount must be 0-9999 basis points")
            check_lines(invoice.lines, where, priced=True)
        for payment in self.payments:
            where = f"payment {payment.payment_id}"
            if payment.vendor_id not in self.vendors:
                issues.append(f"{where}: unknown vendor {payment.vendor_id}")
            check_date(payment.paid_date, where)
            if not isinstance(payment.amount_cents, int):
                issues.append(f"{where}: amount must be integer cents")
        for change in self.bank_changes:
            where = f"bank change {change.request_id}"
            if change.vendor_id not in self.vendors:
                issues.append(f"{where}: unknown vendor {change.vendor_id}")
            if change.outcome not in BANK_CHANGE_OUTCOMES:
                issues.append(f"{where}: outcome must be one of {BANK_CHANGE_OUTCOMES}")
            check_date(change.requested_date, where)
        return issues

    def require_valid(self) -> RecordSet:
        issues = self.validate()
        if issues:
            shown = "; ".join(issues[:20])
            more = f" (and {len(issues) - 20} more)" if len(issues) > 20 else ""
            raise RecordError(f"{len(issues)} record contract violation(s): {shown}{more}")
        return self
