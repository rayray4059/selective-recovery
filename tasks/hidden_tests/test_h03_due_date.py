from datetime import date

from billing.invoices import due_date


def test_due_in_same_month():
    assert due_date(date(2026, 3, 1)) == date(2026, 3, 31)


def test_due_across_month_boundary():
    assert due_date(date(2026, 1, 15)) == date(2026, 2, 14)


def test_due_across_year_boundary():
    assert due_date(date(2026, 12, 15)) == date(2027, 1, 14)


def test_returns_date():
    assert type(due_date(date(2026, 5, 5))) is date


def test_leap_year():
    assert due_date(date(2028, 1, 31)) == date(2028, 3, 1)
