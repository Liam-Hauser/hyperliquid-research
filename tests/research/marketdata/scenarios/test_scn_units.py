"""Scenario tests: exactness of the fixed-point conversion on adversarial inputs."""

import pytest

from research.marketdata.units import to_fixed


def test_to_fixed_never_rounds_long_inputs():
    """A value whose 10^8-scaled form needs more than 28 digits must raise, not be silently rounded."""
    with pytest.raises(ValueError):
        to_fixed("1.000000000000000000000000000001")
    with pytest.raises(ValueError):
        to_fixed("12345678901234567890.123456789")
