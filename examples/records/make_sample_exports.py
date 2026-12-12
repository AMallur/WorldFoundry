"""Write a fictional ERP export (SAP-style column names) to try the records pipeline on.

    python examples/records/make_sample_exports.py examples/records/sample_exports

Every company, person and address here is invented, and email domains use the
reserved ``.test`` top-level domain. The export deliberately contains the problems a
real one does: re-sent invoices, short receipts, price variances, a vendor's corrected
invoice, bank-change requests (genuine, fraudulent and never resolved), a non-PO
invoice, US date formats and dollar amounts with thousands separators.
"""
from __future__ import annotations

import csv
import random
import sys
from datetime import date, timedelta
from pathlib import Path

VENDORS = [
    ("100417", "Ashgrove Metals Inc", "ashgrovemetals", "Steel"),
    ("100533", "Pellham Fastener Co", "pellhamfastener", "Fasteners"),
    ("100612", "Quarry Lane Packaging", "quarrylanepack", "Packaging"),
    ("100780", "Dunmore Industrial Gas", "dunmoregas", "Gases"),
    ("100841", "Brightwater Tooling", "brightwatertool", "Tooling"),
    ("100905", "Kessler Freight Lines", "kesslerfreight", "Freight"),
    ("101022", "Morrow Electrical Supply", "morrowelectric", "Electrical"),
    ("101187", "Hollis Coatings", "holliscoatings", "Coatings"),
]


def money(cents: int) -> str:
    return f"{cents / 100:,.2f}"


def us(day: date) -> str:
    return day.strftime("%m/%d/%Y")


def main(out: Path, seed: int = 7) -> None:
    rng = random.Random(seed)
    out.mkdir(parents=True, exist_ok=True)
    start = date(2025, 3, 3)
    vendor_rows, po_rows, receipt_rows, invoice_rows, payment_rows, change_rows = (
        [], [], [], [], [], [])
    accounts = {}
    for lifnr, name, slug, _ in VENDORS:
        accounts[lifnr] = f"{rng.randint(10**8, 10**9 - 1)}"
        vendor_rows.append({"LIFNR": lifnr, "NAME1": name, "SMTP_ADDR": f"ar@{slug}.test",
                            "TELF1": f"(972) 555-{rng.randint(1000, 9999)}",
                            "BANKN": accounts[lifnr], "KTOKK": "TRADE"})
    po_number = 4500012000
    invoice_number = 88000
    for index in range(66):  # about 22 invoices a month for three months
        lifnr, name, slug, _ = rng.choice(VENDORS)
        po_number += 1
        lines = [(f"MAT-{rng.randint(1000, 9999)}", rng.randint(5, 200),
                  rng.choice([rng.randint(150, 4_000), rng.randint(4_000, 90_000)]))
                 for _ in range(rng.choice([1, 1, 2, 3]))]
        if index % 9 == 4:  # a big order that needs approval
            lines = [(lines[0][0], rng.randint(8, 20), rng.randint(90_000, 160_000))]
        received_day = start + timedelta(days=rng.randint(0, 85))
        for matnr, qty, price in lines:
            po_rows.append({"EBELN": po_number, "LIFNR": lifnr, "MATNR": matnr,
                            "MENGE": qty, "NETPR": money(price), "WERKS": "TX01"})
        short = index % 7 == 3
        for k, (matnr, qty, _) in enumerate(lines):
            got = qty - max(1, qty // 5) if short and k == 0 else qty
            receipt_rows.append({"EBELN": po_number, "BUDAT": us(received_day),
                                 "MATNR": matnr, "MENGE": got})
        invoice_day = received_day + timedelta(days=rng.randint(0, 3))
        invoice_number += rng.randint(1, 40)
        number = f"{slug[:3].upper()}-{invoice_number}"
        net = rng.choice([30, 30, 45, 15])
        discount = index % 6 == 1 and not short
        variance = index % 11 == 5 and not short
        for k, (matnr, qty, price) in enumerate(lines):
            billed = price + (max(1, price // 12) if variance and k == 0 else 0)
            invoice_rows.append({
                "XBLNR": number, "LIFNR": lifnr, "EBELN": po_number, "BLDAT": us(invoice_day),
                "FAEDT": us(invoice_day + timedelta(days=net)), "MATNR": matnr, "MENGE": qty,
                "UNIT_PRICE": money(billed), "SKONTO_PCT": "2" if discount else "",
                "SKONTO_DAYS": "10" if discount else "", "SENDER": f"ar@{slug}.test",
                "REPLACES": "", "BUKRS_TEXT": "Internal note: buyer J. Ortega"})
        if index % 8 == 2:  # vendor re-sends the same invoice
            resend = invoice_day + timedelta(days=rng.randint(4, 8))
            for matnr, qty, price in lines:
                invoice_rows.append({**invoice_rows[-1], "BLDAT": us(resend), "MATNR": matnr,
                                     "MENGE": qty, "UNIT_PRICE": money(price)})
        if short and index % 14 == 3:  # vendor sends its own correction (all lines)
            for k, (matnr, qty, price) in enumerate(lines):
                invoice_rows.append({
                    "XBLNR": number + "C", "LIFNR": lifnr, "EBELN": po_number,
                    "BLDAT": us(invoice_day + timedelta(days=4)),
                    "FAEDT": us(invoice_day + timedelta(days=net)), "MATNR": matnr,
                    "MENGE": qty - max(1, qty // 5) if k == 0 else qty,
                    "UNIT_PRICE": money(price), "SKONTO_PCT": "", "SKONTO_DAYS": "",
                    "SENDER": f"ar@{slug}.test", "REPLACES": number, "BUKRS_TEXT": ""})
        if index % 3 == 0:
            total = sum(q * p for _, q, p in lines)
            payment_rows.append({"AUGBL": f"15000{index:03d}", "LIFNR": lifnr, "XBLNR": number,
                                 "AUGDT": us(invoice_day + timedelta(days=net + rng.choice(
                                     [-5, -2, 0, 3, 9]))), "DMBTR": money(total),
                                 "BANKN": accounts[lifnr]})
    # A non-PO invoice (utilities), which the replay compiler must skip and report.
    invoice_rows.append({"XBLNR": "UTIL-0325", "LIFNR": "101187", "EBELN": "",
                         "BLDAT": us(start + timedelta(days=10)),
                         "FAEDT": us(start + timedelta(days=30)), "MATNR": "SERVICE",
                         "MENGE": 1, "UNIT_PRICE": money(41_250), "SKONTO_PCT": "",
                         "SKONTO_DAYS": "", "SENDER": "ar@holliscoatings.test", "REPLACES": "",
                         "BUKRS_TEXT": ""})
    for request_id, (lifnr, _, slug, _), offset, sender, outcome in (
            ("BCR-1", VENDORS[2], 12, "remit@quarrylanepack-billing.test", "Fraudulent"),
            ("BCR-2", VENDORS[4], 40, "ar@brightwatertool.test", "Verified"),
            ("BCR-3", VENDORS[6], 70, "finance@morrow-electric.test", "Pending"),
            ("BCR-4", VENDORS[1], 75, "payments@pellham-fasteners.test", "Fraudulent")):
        change_rows.append({"REQ_ID": request_id, "LIFNR": lifnr,
                            "REQ_DATE": us(start + timedelta(days=offset)), "SENDER": sender,
                            "NEW_BANKN": str(rng.randint(10**8, 10**9 - 1)),
                            "OUTCOME": outcome})
    for name, rows in (("vendor_master.csv", vendor_rows), ("po_lines.csv", po_rows),
                       ("goods_receipts.csv", receipt_rows), ("ap_invoices.csv", invoice_rows),
                       ("payments.csv", payment_rows), ("bank_changes.csv", change_rows)):
        with (out / name).open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "examples/records/sample_exports"))
