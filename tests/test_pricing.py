from types import SimpleNamespace

import pytest

from agent.pricing import cost_usd, estimate_cost_usd


def usage(input_tokens=0, output_tokens=0, cache_read=0, cache_write=0):
    return SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=cache_read,
        cache_creation_input_tokens=cache_write,
    )


def test_one_million_tokens_each_way_on_opus():
    # $4 per 1M input + $20 per 1M output
    assert cost_usd("claude-opus-5-5", usage(1_000_000, 1_000_000)) == pytest.approx(24.0)


def test_typical_support_reply_costs_a_fraction_of_a_rupee():
    # ~300 input tokens, ~120 output tokens on Opus 5.5
    usd = cost_usd("claude-opus-5-5", usage(300, 120))
    assert usd == pytest.approx(0.0036)
    assert usd * 85 < 1  # under one rupee


def test_cache_reads_are_cheaper_than_fresh_input():
    fresh = cost_usd("claude-opus-5-5", usage(input_tokens=10_000))
    cached = cost_usd("claude-opus-5-5", usage(cache_read=10_000))
    assert cached < fresh / 10


def test_missing_cache_fields_count_as_zero():
    u = SimpleNamespace(
        input_tokens=100,
        output_tokens=10,
        cache_read_input_tokens=None,
        cache_creation_input_tokens=None,
    )
    assert cost_usd("claude-opus-5-5", u) == pytest.approx(0.0006)


def test_unknown_model_fails_loudly():
    with pytest.raises(KeyError):
        cost_usd("some-unknown-model", usage(1, 1))


def test_gateway_alias_falls_back_to_configured_model():
    # LiteLLM may report an alias; the configured model name still finds the price
    assert estimate_cost_usd(usage(1_000_000, 0), "support-opus", "claude-opus-5-5") == 4.0


def test_unknown_alias_gives_none_instead_of_crashing():
    assert estimate_cost_usd(usage(100, 10), "support-opus") is None
