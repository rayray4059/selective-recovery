"""Invoice totals."""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from billing.errors import BillingError


def invoice_subtotal(lines):
    """lines is a list of (quantity, unit_price_cents). Returns the subtotal in cents."""
    return sum(quantity * price for quantity, price in lines)


def invoice_total(lines):
    """Total amount due for an invoice, in cents."""
    return invoice_subtotal(lines)


def apply_discount(subtotal_cents, percent):
    """Return the subtotal in cents after taking a percentage discount."""
    percent = Decimal(str(percent))
    if percent < 0:
        raise BillingError("invalid_discount", str(percent))
    if percent > 30:
        raise BillingError("discount_too_large", str(percent))
    discounted = Decimal(subtotal_cents) * (100 - percent) / 100
    return int(discounted.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def due_date(issue_date):
    """Return the date an invoice is due: 30 days after the issue date."""
    return issue_date + timedelta(days=30)
