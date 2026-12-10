import billing
from billing.payments import is_refundable


def test_inside_window():
    assert is_refundable(0)
    assert is_refundable(45)


def test_last_day_allowed():
    assert is_refundable(90) is True


def test_after_window():
    assert is_refundable(91) is False
    assert is_refundable(365) is False


def test_version_bumped():
    assert billing.__version__ == "1.5.0"
