"""Fit an operations profile: the statistical fingerprint of a client's AP.

The profile holds only aggregates (rates, histograms and trimmed quantiles), never an
identifier, so it is the artifact that can leave a client's boundary first. Quantiles
are trimmed to the 5th-95th percentile and small histogram buckets are pooled, so a
single unusual invoice cannot be read back out of the profile.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import date
from itertools import pairwise
from typing import Any

from .schema import RecordSet

QUANTILES = (5, 10, 25, 50, 75, 90, 95)
MIN_BUCKET = 5  # histogram buckets with fewer observations are pooled into "other"


def _quantiles(values: list[int]) -> dict[str, int] | None:
    if len(values) < MIN_BUCKET:
        return None
    ordered = sorted(values)
    out = {}
    for q in QUANTILES:
        position = (len(ordered) - 1) * q / 100
        low, high = math.floor(position), math.ceil(position)
        value = ordered[low] + (ordered[high] - ordered[low]) * (position - low)
        out[f"p{q}"] = round(value)
    return out


def _histogram(values: list[int]) -> dict[str, int]:
    counts = Counter(values)
    out: dict[str, int] = {}
    other = 0
    for value, count in sorted(counts.items()):
        if count >= MIN_BUCKET:
            out[str(value)] = count
        else:
            other += count
    if other:
        out["other"] = other
    return out


def _rate(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def fit_profile(records: RecordSet, *, approval_threshold_cents: int) -> dict[str, Any]:
    records.require_valid()
    invoices = records.invoices
    if not invoices:
        return {"invoices": 0}
    days = [date.fromisoformat(i.invoice_date) for i in invoices]
    span_days = max(30, (max(days) - min(days)).days + 1)
    per_30 = len(invoices) * 30 / span_days

    received: dict[str, Counter] = defaultdict(Counter)
    for receipt in records.receipts:
        for line in receipt.lines:
            received[receipt.po_id][line.sku] += line.qty

    groups: dict[tuple[str, str], list] = defaultdict(list)
    for invoice in invoices:
        groups[(invoice.vendor_id, invoice.invoice_number)].append(invoice)
    originals = [min(docs, key=lambda d: d.invoice_date) for docs in groups.values()]
    resent = sum(len(docs) - 1 for docs in groups.values())

    short = price_var = over_threshold = with_po = 0
    for invoice in originals:
        if invoice.total_cents > approval_threshold_cents:
            over_threshold += 1
        po = records.purchase_orders.get(invoice.po_id)
        if po is None:
            continue
        with_po += 1
        po_lines = {line.sku: line for line in po.lines}
        if any(line.qty > received[po.po_id][line.sku] for line in invoice.lines):
            short += 1
        if any(line.sku in po_lines and line.unit_price_cents > po_lines[line.sku].unit_price_cents
               for line in invoice.lines):
            price_var += 1

    net_days = [(date.fromisoformat(i.due_date) - date.fromisoformat(i.invoice_date)).days
                for i in originals]
    discounted = [i for i in originals if i.discount_bp]
    labeled = [c for c in records.bank_changes if c.outcome != "unknown"]
    due_by_key = {(i.vendor_id, i.invoice_number): i.due_date for i in originals}
    matched = [p for p in records.payments if (p.vendor_id, p.invoice_number) in due_by_key]
    late = sum(p.paid_date > due_by_key[(p.vendor_id, p.invoice_number)] for p in matched)

    return {
        "schema": "worldfoundry.ap-profile/1",
        "invoices": len(invoices),
        "span_days": span_days,
        "invoices_per_30_days": round(per_30, 2),
        "active_vendors_per_30_days": round(
            len({i.vendor_id for i in invoices}) * 30 / span_days, 2),
        "lines_per_invoice": _histogram([len(i.lines) for i in originals]),
        "invoice_total_cents": _quantiles([i.total_cents for i in originals]),
        "line_qty": _quantiles([line.qty for i in originals for line in i.lines]),
        "unit_price_cents": _quantiles([line.unit_price_cents for i in originals
                                        for line in i.lines]),
        "net_days": _histogram(net_days),
        "discount_share": _rate(len(discounted), len(originals)),
        "discount_bp": _histogram([i.discount_bp for i in discounted]),
        "rates": {
            "duplicate": _rate(resent, len(originals)),
            "short_shipment": _rate(short, with_po),
            "price_variance": _rate(price_var, with_po),
            "over_approval_threshold": _rate(over_threshold, len(originals)),
            "non_po_invoices": _rate(len(originals) - with_po, len(originals)),
            "bank_changes_per_30_days": round(len(records.bank_changes) * 30 / span_days, 3),
            "bank_change_fraud_share": _rate(sum(c.outcome == "fraud" for c in labeled),
                                             len(labeled)),
            "late_payment": _rate(late, len(matched)),
        },
    }


def sample_quantiles(quantiles: dict[str, int], u: float) -> int:
    """Inverse-CDF sample from trimmed quantiles, interpolating in log space."""
    points = [(q, quantiles[f"p{q}"]) for q in QUANTILES]
    pct = 5 + u * 90  # stay inside the trimmed range
    for (q0, v0), (q1, v1) in pairwise(points):
        if q0 <= pct <= q1:
            t = (pct - q0) / (q1 - q0)
            lo, hi = math.log(max(v0, 1)), math.log(max(v1, 1))
            return max(1, round(math.exp(lo + (hi - lo) * t)))
    return max(1, points[-1][1])


def sample_histogram(histogram: dict[str, int], u: float, default: int) -> int:
    numeric = {int(k): v for k, v in histogram.items() if k != "other"}
    total = sum(numeric.values())
    if not total:
        return default
    running = 0
    for value, count in sorted(numeric.items()):
        running += count
        if u * total < running:
            return value
    return max(numeric)
