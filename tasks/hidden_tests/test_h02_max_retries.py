import pytest

from billing.config import load_config
from billing.errors import BillingError


def test_default_and_bounds_allowed():
    assert load_config()["max_retries"] == 3
    assert load_config({"max_retries": 0})["max_retries"] == 0
    assert load_config({"max_retries": 2})["max_retries"] == 2
    assert load_config({"max_retries": 5})["max_retries"] == 5


@pytest.mark.parametrize("value", [-1, 6, 100, 2.5, "3"])
def test_invalid_rejected(value):
    with pytest.raises(BillingError) as err:
        load_config({"max_retries": value})
    assert err.value.code == "invalid_retries"


def test_unknown_key_still_rejected():
    with pytest.raises(KeyError):
        load_config({"retries": 2})
