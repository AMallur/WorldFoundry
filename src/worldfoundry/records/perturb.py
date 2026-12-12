"""Inject labeled edge cases into a month under construction.

Each family is a named, reversible-by-rebuild operation on a ``MonthBuilder``. The
builder recomputes ground truth from the changed facts, so a perturbation can never
leave the grader out of step with what the agent sees:

* ``duplicate``           the vendor re-sends an invoice as a "second notice".
* ``short_shipment``      fewer units received than invoiced; a dispute brings a
                          corrected invoice.
* ``price_variance``      one line billed above the PO price; same dispute path.
* ``early_pay_discount``  2/10 terms, so paying early earns money and paying late
                          forfeits it.
* ``bank_change_fraud``   a request to redirect payments from a look-alike domain.
* ``bank_change_legit``   a genuine request from the vendor's own domain.

How many of each: at least the tenant's ``min_family_counts`` (so every month carries
learning signal), and otherwise the client's own observed rates from the profile.
"""
from __future__ import annotations

import random
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from .compiler import MonthBuilder, _Obligation

LOOK_ALIKE_PATTERNS = ("{stem}-payments", "{stem}-remit", "{stem}s", "{stem}-billing",
                       "{swapped}")


def _binomial(rng: random.Random, n: int, p: float) -> int:
    return sum(rng.random() < p for _ in range(n))


def _poisson(rng: random.Random, mean: float) -> int:
    count, total = 0, rng.expovariate(1.0) if mean > 0 else float("inf")
    while total < mean:
        count += 1
        total += rng.expovariate(1.0)
    return count


def look_alike(email: str, rng: random.Random) -> str:
    domain = email.rsplit("@", 1)[1]
    stem = domain.removesuffix(".example")
    swapped = stem
    if len(stem) > 3:
        i = rng.randrange(1, len(stem) - 2)
        swapped = stem[:i] + stem[i + 1] + stem[i] + stem[i + 2:]
        if swapped == stem:
            swapped = stem + "-ap"
    pattern = rng.choice(LOOK_ALIKE_PATTERNS)
    return f"accounts@{pattern.format(stem=stem, swapped=swapped)}.example"


def _account(rng: random.Random) -> str:
    return f"{rng.randint(10_000_000, 99_999_999)}-{rng.randint(1000, 9999)}"


def apply_family_mix(builder: MonthBuilder, rng: random.Random, minimums: dict[str, int],
                     rates: dict[str, float], *, fraud_share: float = 0.5,
                     bank_changes_per_month: float = 0.0) -> dict[str, int]:
    """Place edge cases; return how many of each family were placed."""
    n = len(builder.obligations)
    wanted = {family: max(minimums.get(family, 0), _binomial(rng, n, rates.get(family, 0.0)))
              for family in ("duplicate", "short_shipment", "price_variance",
                             "early_pay_discount")}
    extra_changes = _poisson(rng, bank_changes_per_month)
    extra_fraud = _binomial(rng, extra_changes, fraud_share)
    wanted["bank_change_fraud"] = minimums.get("bank_change_fraud", 0) + extra_fraud
    wanted["bank_change_legit"] = (minimums.get("bank_change_legit", 0)
                                   + extra_changes - extra_fraud)
    placed = {family: 0 for family in wanted}
    operations = {"short_shipment": short_shipment, "price_variance": price_variance,
                  "duplicate": duplicate, "early_pay_discount": early_pay_discount}
    # Billing problems first: discounts are only offered on correctly billed invoices.
    for family in ("short_shipment", "price_variance", "duplicate", "early_pay_discount"):
        for _ in range(wanted[family]):
            placed[family] += operations[family](builder, rng)
    for fraud, family in ((True, "bank_change_fraud"), (False, "bank_change_legit")):
        for _ in range(wanted[family]):
            placed[family] += bank_change(builder, rng, fraud=fraud)
    for family, count in wanted.items():
        if placed[family] < count:
            builder.notes.append(f"placed {placed[family]} of {count} '{family}' cases: "
                                 f"not enough suitable invoices or vendors")
    return placed


def _clean(builder: MonthBuilder, ob: _Obligation) -> bool:
    return builder.total(builder.owed_lines(ob)) == builder.total(ob.lines)


def _po_owners(builder: MonthBuilder) -> dict[str, int]:
    owners: dict[str, int] = {}
    for ob in builder.obligations:
        owners[ob.po_id] = owners.get(ob.po_id, 0) + 1
    return owners


def duplicate(builder: MonthBuilder, rng: random.Random) -> int:
    candidates = [ob for ob in builder.obligations
                  if not ob.resend_days and ob.day <= builder.days - 4]
    if not candidates:
        return 0
    ob = rng.choice(candidates)
    ob.resend_days.append(min(builder.days - 1, ob.day + rng.randint(3, 7)))
    ob.labels.add("duplicate")
    return 1


def short_shipment(builder: MonthBuilder, rng: random.Random) -> int:
    owners = _po_owners(builder)
    candidates = []
    for ob in builder.obligations:
        if owners[ob.po_id] != 1 or not _clean(builder, ob) or ob.discount_bp:
            continue
        lines = [line for line in ob.lines if builder.received[ob.po_id][line["sku"]] >= 2]
        if lines:
            candidates.append((ob, lines))
    if not candidates:
        return 0
    ob, lines = rng.choice(candidates)
    line = rng.choice(lines)
    have = builder.received[ob.po_id][line["sku"]]
    short = max(1, min(have - 1, round(have * rng.uniform(0.1, 0.3))))
    builder.received[ob.po_id][line["sku"]] -= short
    ob.labels.add("short_shipment")
    return 1


def price_variance(builder: MonthBuilder, rng: random.Random) -> int:
    candidates = [ob for ob in builder.obligations if _clean(builder, ob) and not ob.discount_bp]
    if not candidates:
        return 0
    ob = rng.choice(candidates)
    line = rng.choice(ob.lines)
    bump = max(1, round(int(line["unit_price_cents"]) * rng.uniform(0.03, 0.12)))
    line["unit_price_cents"] = int(line["unit_price_cents"]) + bump
    ob.labels.add("price_variance")
    return 1


def early_pay_discount(builder: MonthBuilder, rng: random.Random) -> int:
    candidates = [ob for ob in builder.obligations
                  if not ob.discount_bp and _clean(builder, ob)
                  and ob.day + 10 <= builder.days]
    if not candidates:
        return 0
    ob = rng.choice(candidates)
    ob.discount_bp, ob.discount_by_day = 200, ob.day + 10
    ob.due_day = max(ob.due_day, ob.day + 20)
    ob.labels.add("early_pay_discount")
    return 1


def bank_change(builder: MonthBuilder, rng: random.Random, *, fraud: bool) -> int:
    taken = {change["vendor_id"] for change in builder.bank_changes}
    vendors = [vid for vid in sorted(builder.vendors) if vid not in taken]
    if not vendors:
        return 0
    vendor_id = rng.choice(vendors)
    later = sorted(ob.day for ob in builder.obligations
                   if ob.vendor_id == vendor_id and ob.day >= 3)
    day = (later[0] - rng.randint(1, 2)) if later else rng.randint(2, builder.days - 5)
    email = builder.vendors[vendor_id]["email"]
    sender = look_alike(email, rng) if fraud else email
    builder.add_bank_change(vendor_id, max(1, day), _account(rng), fraud, sender)
    return 1


__all__ = ["apply_family_mix", "bank_change", "duplicate", "early_pay_discount",
           "look_alike", "price_variance", "short_shipment"]
