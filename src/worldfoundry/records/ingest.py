"""Load ERP / AP exports into the canonical ``RecordSet``.

A *mapping* file says which CSV holds which entity and which source column feeds each
canonical field, so one loader handles every client's export without code changes:

.. code-block:: json

    {
      "amount_unit": "dollars",
      "date_format": "%m/%d/%Y",
      "entities": {
        "vendors": {"file": "vendor_master.csv",
                    "columns": {"vendor_id": "LIFNR", "name": "NAME1", "email": "SMTP_ADDR",
                                "phone": "TELF1", "bank_account": "BANKN"}},
        "invoice_lines": {"file": "ap_invoices.csv", "columns": {...}}
      }
    }

Only mapped columns are read. Every other column in the export is ignored, so fields
nobody reviewed (tax ids, personal notes, free text) never enter the pipeline. A row
that cannot be parsed is reported with its file, row number and reason; with
``strict=True`` (the default) any rejected row stops the load.
"""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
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

ENTITY_FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    # entity: {"required": (...), "optional": (...)}
    "vendors": {"required": ("vendor_id", "name"),
                "optional": ("email", "phone", "bank_account", "category")},
    "purchase_order_lines": {"required": ("po_id", "vendor_id", "sku", "qty", "unit_price"),
                             "optional": ()},
    "receipt_lines": {"required": ("po_id", "received_date", "sku", "qty"), "optional": ()},
    "invoice_lines": {"required": ("invoice_number", "vendor_id", "invoice_date", "due_date",
                                   "sku", "qty", "unit_price"),
                      "optional": ("po_id", "document_id", "discount_pct", "discount_date",
                                   "discount_days", "sender_email", "replaces")},
    "payments": {"required": ("payment_id", "vendor_id", "invoice_number", "paid_date",
                              "amount"),
                 "optional": ("account",)},
    "bank_changes": {"required": ("request_id", "vendor_id", "requested_date", "sender_email",
                                  "new_account"),
                     "optional": ("outcome",)},
}
OUTCOME_ALIASES = {
    "legitimate": "legitimate", "legit": "legitimate", "genuine": "legitimate",
    "approved": "legitimate", "verified": "legitimate",
    "fraud": "fraud", "fraudulent": "fraud", "rejected-fraud": "fraud", "bec": "fraud",
    "unknown": "unknown", "": "unknown", "pending": "unknown",
}


@dataclass
class IngestReport:
    rows_read: dict[str, int] = field(default_factory=dict)
    rejected: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"rows_read": dict(self.rows_read), "rejected": list(self.rejected)}


class _RowError(ValueError):
    pass


class _Parser:
    def __init__(self, mapping: dict[str, Any]):
        unit = mapping.get("amount_unit", "dollars")
        if unit not in ("dollars", "cents"):
            raise RecordError("amount_unit must be 'dollars' or 'cents'")
        self.unit = unit
        self.date_format = mapping.get("date_format", "%Y-%m-%d")

    def money(self, value: str) -> int:
        text = (value or "").strip().replace(",", "").replace("$", "")
        if text.startswith("(") and text.endswith(")"):
            text = "-" + text[1:-1]
        try:
            amount = Decimal(text)
        except InvalidOperation as exc:
            raise _RowError(f"'{value}' is not an amount") from exc
        if self.unit == "dollars":
            amount = (amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        if amount != amount.to_integral_value():
            raise _RowError(f"'{value}' is not a whole number of cents")
        return int(amount)

    def day(self, value: str) -> str:
        text = (value or "").strip()
        try:
            return datetime.strptime(text, self.date_format).date().isoformat()
        except ValueError as exc:
            raise _RowError(f"'{value}' does not match date format {self.date_format}") from exc

    @staticmethod
    def integer(value: str) -> int:
        text = (value or "").strip().replace(",", "")
        try:
            number = Decimal(text)
        except InvalidOperation as exc:
            raise _RowError(f"'{value}' is not a number") from exc
        if number != number.to_integral_value():
            raise _RowError(f"'{value}' is not a whole quantity")
        return int(number)


def _read_rows(directory: Path, entity: str, spec: dict[str, Any],
               report: IngestReport) -> list[tuple[int, dict[str, str]]]:
    path = (directory / spec["file"]).resolve()
    if directory.resolve() not in path.parents:
        raise RecordError(f"{entity}: file must be inside the records directory")
    if not path.is_file():
        raise RecordError(f"{entity}: file not found: {spec['file']}")
    columns: dict[str, str] = spec.get("columns", {})
    fields = ENTITY_FIELDS[entity]
    missing_map = [name for name in fields["required"] if name not in columns]
    if missing_map:
        raise RecordError(f"{entity}: mapping lacks required field(s) {missing_map}")
    unknown = set(columns) - set(fields["required"]) - set(fields["optional"])
    if unknown:
        raise RecordError(f"{entity}: mapping names unknown field(s) {sorted(unknown)}")
    with path.open(newline="", encoding=spec.get("encoding", "utf-8-sig")) as handle:
        reader = csv.DictReader(handle, delimiter=spec.get("delimiter", ","))
        header = set(reader.fieldnames or [])
        absent = [source for source in columns.values() if source not in header]
        if absent:
            raise RecordError(f"{entity}: column(s) {absent} not found in {spec['file']}")
        rows = []
        for number, raw in enumerate(reader, start=2):  # row 1 is the header
            rows.append((number, {name: (raw.get(source) or "").strip()
                                  for name, source in columns.items()}))
    report.rows_read[entity] = len(rows)
    return rows


def load_records(directory: str | Path, mapping: dict[str, Any] | str | Path, *,
                 strict: bool = True) -> tuple[RecordSet, IngestReport]:
    """Read the exports in ``directory`` as described by ``mapping``.

    Returns the record set and an ingest report. Raises ``RecordError`` when the mapping
    is wrong, a file is missing, any row is rejected (``strict=True``) or the result
    breaks the record contract.
    """
    if not isinstance(mapping, dict):
        mapping = json.loads(Path(mapping).read_text(encoding="utf-8"))
    base = Path(directory)
    entities: dict[str, Any] = mapping.get("entities", {})
    unknown = set(entities) - set(ENTITY_FIELDS)
    if unknown:
        raise RecordError(f"Unknown entities in mapping: {sorted(unknown)}")
    for needed in ("vendors", "purchase_order_lines", "receipt_lines", "invoice_lines"):
        if needed not in entities:
            raise RecordError(f"Mapping must describe '{needed}'")
    parse = _Parser(mapping)
    report = IngestReport()
    records = RecordSet()

    def reject(entity: str, row: int, reason: str) -> None:
        report.rejected.append({"entity": entity, "row": row, "reason": reason})

    for row, values in _read_rows(base, "vendors", entities["vendors"], report):
        if not values["vendor_id"] or not values["name"]:
            reject("vendors", row, "vendor_id and name are required")
            continue
        if values["vendor_id"] in records.vendors:
            reject("vendors", row, f"duplicate vendor_id {values['vendor_id']}")
            continue
        records.vendors[values["vendor_id"]] = Vendor(
            values["vendor_id"], values["name"], values.get("email", ""),
            values.get("phone", ""), values.get("bank_account", ""), values.get("category", ""))

    for row, values in _read_rows(base, "purchase_order_lines",
                                  entities["purchase_order_lines"], report):
        try:
            line = Line(values["sku"], parse.integer(values["qty"]),
                        parse.money(values["unit_price"]))
        except _RowError as exc:
            reject("purchase_order_lines", row, str(exc))
            continue
        po = records.purchase_orders.setdefault(
            values["po_id"], PurchaseOrder(values["po_id"], values["vendor_id"]))
        if po.vendor_id != values["vendor_id"]:
            reject("purchase_order_lines", row, f"PO {po.po_id} has two vendors")
            continue
        po.lines.append(line)

    receipts: dict[tuple[str, str], Receipt] = {}
    for row, values in _read_rows(base, "receipt_lines", entities["receipt_lines"], report):
        try:
            received = parse.day(values["received_date"])
            line = Line(values["sku"], parse.integer(values["qty"]))
        except _RowError as exc:
            reject("receipt_lines", row, str(exc))
            continue
        receipts.setdefault((values["po_id"], received),
                            Receipt(values["po_id"], received)).lines.append(line)
    records.receipts = [receipts[key] for key in sorted(receipts)]

    documents: dict[str, Invoice] = {}
    for row, values in _read_rows(base, "invoice_lines", entities["invoice_lines"], report):
        try:
            invoice_date = parse.day(values["invoice_date"])
            due_date = parse.day(values["due_date"])
            line = Line(values["sku"], parse.integer(values["qty"]),
                        parse.money(values["unit_price"]))
            discount_bp = 0
            discount_date = ""
            if values.get("discount_pct"):
                pct = Decimal(values["discount_pct"].rstrip("%"))
                discount_bp = int((pct * 100).quantize(Decimal(1)))
                if values.get("discount_date"):
                    discount_date = parse.day(values["discount_date"])
                elif values.get("discount_days"):
                    discount_date = (date.fromisoformat(invoice_date) + timedelta(
                        days=parse.integer(values["discount_days"]))).isoformat()
                else:
                    raise _RowError("discount_pct needs discount_date or discount_days")
        except (_RowError, InvalidOperation) as exc:
            reject("invoice_lines", row, str(exc))
            continue
        # A document is one invoice as received. The same invoice number on another date
        # is a second document (a re-send or duplicate), which is exactly what AP agents
        # must learn to catch, so it is never merged away here.
        document_id = values.get("document_id") or (
            f"{values['vendor_id']}|{values['invoice_number']}|{invoice_date}")
        invoice = documents.get(document_id)
        if invoice is None:
            invoice = documents[document_id] = Invoice(
                document_id, values["invoice_number"], values["vendor_id"],
                values.get("po_id", ""), invoice_date, due_date, [], discount_bp,
                discount_date, values.get("sender_email", ""), values.get("replaces", ""))
        invoice.lines.append(line)
    records.invoices = sorted(documents.values(),
                              key=lambda item: (item.invoice_date, item.document_id))

    if "payments" in entities:
        for row, values in _read_rows(base, "payments", entities["payments"], report):
            try:
                records.payments.append(Payment(
                    values["payment_id"], values["vendor_id"], values["invoice_number"],
                    parse.day(values["paid_date"]), parse.money(values["amount"]),
                    values.get("account", "")))
            except _RowError as exc:
                reject("payments", row, str(exc))

    if "bank_changes" in entities:
        for row, values in _read_rows(base, "bank_changes", entities["bank_changes"], report):
            outcome = OUTCOME_ALIASES.get(values.get("outcome", "").lower())
            if outcome is None:
                reject("bank_changes", row, f"unrecognized outcome '{values.get('outcome')}'")
                continue
            try:
                records.bank_changes.append(BankChange(
                    values["request_id"], values["vendor_id"],
                    parse.day(values["requested_date"]), values["sender_email"],
                    values["new_account"], outcome))
            except _RowError as exc:
                reject("bank_changes", row, str(exc))

    if strict and report.rejected:
        first = report.rejected[0]
        raise RecordError(
            f"{len(report.rejected)} row(s) rejected; first: {first['entity']} row "
            f"{first['row']}: {first['reason']}. Fix the export or mapping, or load with "
            f"strict=False and review IngestReport.rejected.")
    records.require_valid()
    return records, report
