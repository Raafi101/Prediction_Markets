"""Economic and numerical contract tests, independent of live feeds/accounts."""

import json
import math

import pytest

from engine.models import FeatureState, YEAR_SECONDS, _average_probability, choose_entry, estimate, fee


NOW = 1_800_000_000.0
CLOSE = NOW + 1800


def market(**changes):
    result = {"ticker": "KXETHD-TEST-T2000", "event_ticker": "KXETHD-TEST",
              "close_time": CLOSE, "strike": 2000.0, "status": "active",
              "tick_size": 0.01, "fee_multiplier": 1.0}
    result.update(changes)
    return result


def features(**changes):
    result = {"samples": 240, "price": 2000.0, "ts": NOW, "source": "test_proxy",
              "official": False, "vol_fast": 0.6, "vol_slow": 0.7}
    result.update(changes)
    return result


def quote(**changes):
    result = {"ticker": "KXETHD-TEST-T2000", "ts": NOW,
              "yes_bid": 0.39, "yes_ask": 0.40, "no_bid": 0.60, "no_ask": 0.61,
              "yes_bid_size": 100, "yes_ask_size": 100,
              "no_bid_size": 100, "no_ask_size": 100}
    result.update(changes)
    return result


def strong_model(**changes):
    result = {"valid": True, "p_yes": 0.84, "p_low": 0.80, "p_high": 0.88, "as_of": NOW}
    result.update(changes)
    return result


def official_window(close=CLOSE, price=2000.0):
    return [{"ts": close - 60 + i, "price": price} for i in range(60)]


def test_no_data_is_invalid_and_json_safe():
    result = estimate(market(), FeatureState().summary(), {}, now=NOW)
    assert not result["valid"]
    assert result["p_yes"] is None
    json.dumps(result, allow_nan=False)


def test_strike_monotonicity_and_basis_envelope():
    rows = [estimate(market(strike=k), features(), {}, now=NOW) for k in range(1970, 2031, 2)]
    for row in rows:
        assert row["valid"]
        assert 0 <= row["p_low"] <= row["p_yes"] <= row["p_high"] <= 1
        assert row["basis_warning"]
        assert row["delta"] >= 0
        assert "not a confidence interval" in row["band_type"]
        json.dumps(row, allow_nan=False)
    for previous, current in zip(rows, rows[1:]):
        for key in ("p_low", "p_yes", "p_high"):
            assert previous[key] >= current[key]


def test_spot_monotonicity():
    probabilities = [estimate(market(), features(price=s), {}, now=NOW)["p_yes"]
                     for s in range(1970, 2031, 2)]
    assert probabilities == sorted(probabilities)


def test_average_uses_correct_future_sample_times():
    result = estimate(market(), features(), {}, now=NOW)
    assert result["future_first_seconds"] == 1740
    assert result["future_last_seconds"] == 1799
    assert result["future_sample_count"] == 60
    near = estimate(market(), features(ts=CLOSE - 100), {}, now=CLOSE - 100)
    assert near["future_first_seconds"] == 40
    assert near["future_last_seconds"] == 99


def test_arithmetic_moment_formula_matches_independent_double_sum():
    times = [7, 31, 60, 85]
    spot, strike, vol, known = 2000, 1999.9, 0.8, 112000
    n = len(times)
    covariance = sum(math.expm1(vol * vol / YEAR_SECONDS * min(a, b))
                     for a in times for b in times)
    lv = math.log1p(covariance / n**2)
    z = (math.log(n * spot) - math.log(60 * strike - known) - lv / 2) / math.sqrt(lv)
    expected = 0.5 * math.erfc(-z / math.sqrt(2))
    assert _average_probability(spot, strike, times, known, vol) == pytest.approx(expected, abs=1e-13)


@pytest.mark.parametrize("strike,expected", [(2000.01, 0.0), (2000.0, 1.0), (2000.02, 0.0)])
def test_expiry_requires_strict_above_decimal_average(strike, expected):
    result = estimate(market(strike=strike), {}, {},
                      official_samples=official_window(price=2000.01), now=CLOSE)
    assert result["valid"]
    assert result["p_yes"] == result["p_low"] == result["p_high"] == expected
    assert result["settlement_average"] == 2000.01
    assert result["delta"] == result["gamma"] == result["theta"] == 0


def test_average_not_final_spot_determines_observed_outcome():
    samples = official_window(price=2001)
    samples[-1]["price"] = 1970
    result = estimate(market(), features(price=1970, ts=CLOSE), {}, official_samples=samples, now=CLOSE)
    assert result["p_yes"] == 1  # 59*2001+1970 is above 60*2000.


def test_final_window_conditions_on_known_samples_and_ignores_future_data():
    now = CLOSE - 30.5
    samples = official_window(price=2001)
    before = estimate(market(), features(ts=now, official=True), {}, official_samples=samples, now=now)
    for row in samples:
        if row["ts"] > now:
            row["price"] = 1_000_000
    after = estimate(market(), features(ts=now, official=True), {}, official_samples=samples, now=now)
    assert before["valid"] and after["valid"]
    assert before["p_yes"] == after["p_yes"]
    assert before["official_sample_count"] == 30
    assert before["future_sample_count"] == 30
    assert before["future_first_seconds"] == 0.5
    assert before["future_last_seconds"] == 29.5


def test_missing_past_official_samples_cannot_use_proxy():
    result = estimate(market(), features(ts=CLOSE - 30), {}, now=CLOSE - 30)
    assert not result["valid"]
    assert "sample missing" in result["reason"]
    result = estimate(market(), features(ts=CLOSE, official=True), {}, now=CLOSE,
                      official_samples=official_window()[:-1])
    assert not result["valid"]


def test_duplicate_official_seconds_do_not_complete_window():
    samples = official_window()[:-1]
    samples.append(dict(samples[-1]))
    assert not estimate(market(), {}, {}, official_samples=samples, now=CLOSE)["valid"]


def test_stale_spot_unwarmed_and_wrong_maturity_fail_closed():
    assert not estimate(market(), features(ts=NOW - 11), {}, now=NOW)["valid"]
    assert not estimate(market(), features(samples=119), {}, now=NOW)["valid"]
    assert not estimate(market(close_time=NOW + 7200), features(), {}, now=NOW)["valid"]
    assert not estimate(market(strike_type="between"), features(), {}, now=NOW)["valid"]
    assert not estimate(market(), features(vol_fast=3.0), {}, now=NOW)["valid"]


def test_volatility_is_annual_not_per_second():
    # A one-second GBM at the strike has probability close to one half,
    # not the huge lognormal skew obtained by using annual variance as per-second.
    actual = _average_probability(2000, 2000, [1] * 60, 0, 1.0)
    expected = 0.5 * math.erfc(0.5 / math.sqrt(YEAR_SECONDS) / math.sqrt(2))
    assert actual == pytest.approx(expected, abs=1e-10)


def test_invalid_weights_and_model_json_finiteness():
    assert not estimate(market(), features(), {}, weights={"fast": float("nan")}, now=NOW)["valid"]
    assert not estimate(market(), features(), {}, weights={}, now=NOW)["valid"]
    for spot in (0.0001, 1000, 2000, 100000):
        result = estimate(market(), features(price=spot), {}, now=NOW)
        json.dumps(result, allow_nan=False)


def test_fixed_grid_rejects_stale_duplicates_and_uses_observed_time():
    state = FeatureState(grid_seconds=5)
    state.add({"price": 2000, "ts": 0, "source": "test"})
    for _ in range(100):
        state.add({"price": 2100, "ts": 0, "received_ts": 100, "source": "test"})
    assert state.summary()["samples"] == 0
    assert state.summary()["price"] == 2000
    # Bin 0 closes at 4, bin 1 at 6: observed dt is 2, not grid size 5.
    state.add({"price": 2001, "ts": 4, "source": "test"})
    state.add({"price": 2002, "ts": 6, "source": "test"})
    state.add({"price": 2003, "ts": 10, "source": "test"})
    summary = state.summary()
    assert summary["samples"] == 1
    expected_var = math.log(2002 / 2001) ** 2 / 2
    assert summary["variance_fast_per_second"] == pytest.approx(expected_var, rel=1e-10)
    assert summary["vol_fast"] == pytest.approx(math.sqrt(expected_var * YEAR_SECONDS), rel=1e-10)
    assert summary["rejected"] == 100


def test_grid_counts_returns_not_polling_frequency():
    state = FeatureState(grid_seconds=5)
    for i in range(51):
        state.add({"price": 2000 + i / 100, "ts": i / 10, "source": "test"})
    assert state.summary()["samples"] == 0
    for i in range(51, 101):
        state.add({"price": 2000 + i / 100, "ts": i / 10, "source": "test"})
    assert state.summary()["samples"] == 1


def test_source_change_and_outage_reset_warmup():
    state = FeatureState()
    for i in range(10):
        state.add({"price": 2000 + i, "ts": i * 5, "source": "one"})
    assert state.summary()["samples"] > 0
    state.add({"price": 2020, "ts": 50, "source": "two"})
    assert state.summary()["samples"] == 0
    for i in range(11, 20):
        state.add({"price": 2020 + i, "ts": i * 5, "source": "two"})
    assert state.summary()["samples"] > 0
    state.add({"price": 2500, "ts": 200, "source": "two"})
    assert state.summary()["samples"] == 0
    assert state.summary()["gaps"] == 1


def test_fee_aggregate_rounding_and_symmetry():
    assert fee(0, 0.5) == 0
    assert fee(1, 0.5) == 0.02
    assert fee(100, 0.5) == 1.75
    assert fee(3, 0.4) == fee(3, 0.6) == 0.06
    assert fee(10, 0.25, 2) == 0.27
    with pytest.raises(ValueError):
        fee(1.5, 0.5)
    with pytest.raises(ValueError):
        fee(1, float("nan"))


def test_candidate_includes_both_fees_slippage_and_two_dollar_cap():
    candidate = choose_entry(market(), quote(), strong_model(), {})
    assert candidate is not None
    assert candidate["side"] == "yes"
    assert candidate["price"] == 0.41  # observed 0.40 plus one cent reserve
    assert candidate["quantity"] == 4
    assert candidate["cost"] == pytest.approx(4 * 0.41 + 4 * fee(1, 0.41))
    assert candidate["cost"] <= 2
    assert candidate["expected_exit"] == 0.52
    assert candidate["net_ev"] == pytest.approx(4 * 0.52 - 4 * fee(1, 0.52) - candidate["cost"])
    assert candidate["net_roi"] >= 0.03
    assert candidate["heuristic"] and not candidate["model_validated"]


def test_no_side_uses_complement_of_upper_probability_bound():
    book = quote(yes_bid=0.59, yes_ask=0.60, no_bid=0.40, no_ask=0.41)
    candidate = choose_entry(market(), book, strong_model(p_yes=0.16, p_low=0.12, p_high=0.20), {})
    assert candidate is not None and candidate["side"] == "no"


@pytest.mark.parametrize("changes", [{"yes_bid": None}, {"yes_ask": None},
                                    {"yes_bid_size": 0}, {"yes_ask_size": 0},
                                    {"yes_bid_size": None}, {"yes_bid": 0.41},
                                    {"ts": NOW - 6}, {"ticker": "wrong"}])
def test_missing_or_invalid_executable_liquidity_has_no_candidate(changes):
    assert choose_entry(market(), quote(**changes), strong_model(), {}) is None


def test_market_fee_multiplier_and_depth_affect_quantity():
    candidate = choose_entry(market(fee_multiplier=2), quote(yes_ask_size=2, yes_bid_size=3), strong_model(), {})
    assert candidate is not None
    assert candidate["quantity"] == 2
    assert candidate["fee"] == 2 * fee(1, candidate["price"], 2)
    assert candidate["cost"] <= 2


def test_budget_includes_fee_not_just_contract_notional():
    candidate = choose_entry(market(), quote(yes_bid=0.49, yes_ask=0.50), strong_model(),
                             {"slippage_cents": 0, "scalp_reversion": 1})
    assert candidate is not None
    assert candidate["quantity"] == 3  # four at .50 would breach budget once fee is added
    assert candidate["cost"] <= 2


def test_sub_one_contract_budget_and_zero_convergence_have_no_candidate():
    assert choose_entry(market(), quote(), strong_model(), {"max_trade_dollars": 0.4}) is None
    assert choose_entry(market(), quote(), strong_model(), {"scalp_reversion": 0}) is None


def test_expiry_cutoff_and_bad_model_prevent_entries():
    assert choose_entry(market(close_time=NOW + 180), quote(), strong_model(), {}) is None
    assert choose_entry(market(), quote(), strong_model(valid=False), {}) is None
    assert choose_entry(market(), quote(), strong_model(p_low=0.95), {}) is None
    assert choose_entry(market(status="settled"), quote(), strong_model(), {}) is None
