import pytest

from billing.errors import BillingError
from billing.invoices import apply_discount, invoice_subtotal


def test_basic_discount():
    assert apply_discount(1000, 10) == 900
    assert apply_discount(1000, 0) == 1000


def test_max_discount_allowed():
    assert apply_discount(1000, 30) == 700


def test_rounds_half_up_and_returns_int():
    result = apply_discount(2, 25)
    assert result == 2 and type(result) is int
    assert apply_discount(5, 10) == 5
    assert apply_discount(1001, 12.5) == 876


@pytest.mark.parametrize("percent", [30.5, 31, 50])
def test_too_large_rejected(percent):
    with pytest.raises(BillingError) as err:
        apply_discount(1000, percent)
    assert err.value.code == "discount_too_large"


@pytest.mark.parametrize("percent", [-1, -0.5])
def test_negative_rejected(percent):
    with pytest.raises(BillingError) as err:
        apply_discount(1000, percent)
    assert err.value.code == "invalid_discount"


def test_subtotal_unchanged():
    assert invoice_subtotal([(2, 500), (1, 250)]) == 1250
