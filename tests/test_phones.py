import pytest

from app.phones import BadNumber, mask, normalize, segments


@pytest.mark.parametrize("raw", ["+60 12-345 6789", "0060123456789", "60123456789", "012-345 6789", "(012) 3456789"])
def test_normalize_malaysian(raw):
    assert normalize(raw, "60") == "+60123456789"


def test_normalize_other_country_needs_plus():
    assert normalize("+65 8123 4567", "60") == "+6581234567"
    with pytest.raises(BadNumber):
        normalize("6581234567", "60")


@pytest.mark.parametrize("raw", ["", "abc", "+12", "0123", "+601234567890123456", "012345678x"])
def test_normalize_refuses(raw):
    with pytest.raises(BadNumber):
        normalize(raw, "60")


def test_local_number_without_default_cc():
    with pytest.raises(BadNumber):
        normalize("0123456789", "")


def test_mask_like_the_gateway_log():
    assert mask("+60123456789") == "+6012****789"


def test_segments():
    assert segments("a" * 160) == 1
    assert segments("a" * 161) == 2
    assert segments("a" * 306) == 2
    assert segments("€" * 80) == 1  # extension characters take two places
    assert segments("€" * 81) == 2
    assert segments("ご" * 70) == 1
    assert segments("ご" * 71) == 2
