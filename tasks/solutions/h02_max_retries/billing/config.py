"""Billing settings: defaults merged with caller overrides."""

from billing.errors import BillingError

DEFAULTS = {
    "region": "us-east",
    "timeout_s": 30,
    "currency": "USD",
    "max_retries": 3,
}


def load_config(overrides=None):
    """Return the defaults merged with any overrides. Unknown keys are an error."""
    config = dict(DEFAULTS)
    for key, value in (overrides or {}).items():
        if key not in DEFAULTS:
            raise KeyError(f"unknown config key: {key}")
        config[key] = value
    retries = config["max_retries"]
    if not isinstance(retries, int) or not 0 <= retries <= 5:
        raise BillingError("invalid_retries", repr(retries))
    return config
