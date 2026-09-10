"""Auditable physical-probability baselines and conservative execution heuristics.

All model time is in seconds. Reported volatility is annualized on a 365-day
crypto calendar. Scenario bands are sensitivity envelopes, not confidence
intervals, and the scalp convergence rule has no fitted or proven edge.
"""

from __future__ import annotations

from collections import deque
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
import time
from typing import Any


YEAR_SECONDS = 365.0 * 24 * 60 * 60
COMPONENTS = ("fast", "slow", "stress")


def _finite(value: Any) -> bool:
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


def _positive(value: Any) -> bool:
    return _finite(value) and value > 0


class FeatureState:
    """Last observation per fixed bin; no synthetic ticks or stale replication.

    A bin is finalized when a subsequent bin arrives. Variance uses the actual
    elapsed source time between bin closes, so irregular arrival intervals do
    not acquire an invented sampling frequency. Large gaps break the return
    chain. Changing sources clears statistics to avoid trading a source basis
    discontinuity as if it were an ETH return.
    """

    def __init__(self, grid_seconds: float = 5.0, fast_half_life: float = 120.0,
                 slow_half_life: float = 1800.0, max_gap_seconds: float = 30.0,
                 max_samples: int = 4096):
        if not all(_positive(x) for x in (grid_seconds, fast_half_life, slow_half_life, max_gap_seconds)):
            raise ValueError("Feature intervals must be positive and finite")
        if max_samples < 2 or max_gap_seconds < grid_seconds:
            raise ValueError("History and gap limits are too small")
        self.grid_seconds = float(grid_seconds)
        self.fast_half_life = float(fast_half_life)
        self.slow_half_life = float(slow_half_life)
        self.max_gap_seconds = float(max_gap_seconds)
        self._returns: deque[tuple[float, float, float]] = deque(maxlen=max_samples)
        self._closes: deque[tuple[float, float]] = deque(maxlen=max_samples + 1)
        self._latest: dict | None = None
        self._pending: tuple[int, float, float] | None = None
        self._previous: tuple[float, float] | None = None
        self._vfast: float | None = None
        self._vslow: float | None = None
        self._source_key: tuple[str, bool] | None = None
        self._rejected = 0
        self._gaps = 0

    def _reset_statistics(self) -> None:
        self._returns.clear()
        self._closes.clear()
        self._pending = self._previous = None
        self._vfast = self._vslow = None

    def add(self, spot: dict) -> None:
        price, ts = spot.get("price"), spot.get("ts")
        if not _positive(price) or not _finite(ts):
            self._rejected += 1
            return
        received = spot.get("received_ts", ts)
        if not _finite(received) or ts > received + 2:
            self._rejected += 1
            return
        # Source timestamps, not poll/receive timestamps, establish novelty.
        if self._latest is not None and ts <= self._latest["ts"]:
            self._rejected += 1
            return
        key = (str(spot.get("source", "unknown")), bool(spot.get("official", False)))
        if self._source_key is not None and key != self._source_key:
            self._reset_statistics()
        elif self._latest is not None and ts - self._latest["ts"] > self.max_gap_seconds:
            # A long outage also requires fresh warmup; old quiet volatility
            # must not be carried through an unobserved move.
            self._gaps += 1
            self._reset_statistics()
        self._source_key = key
        self._latest = {"price": float(price), "ts": float(ts), "received_ts": float(received),
                        "source": key[0], "official": key[1]}
        bucket = math.floor(ts / self.grid_seconds)
        if self._pending is not None and bucket > self._pending[0]:
            _, close_ts, close_price = self._pending
            self._closes.append((close_ts, close_price))
            if self._previous is not None:
                previous_ts, previous_price = self._previous
                dt = close_ts - previous_ts
                if 0 < dt <= self.max_gap_seconds:
                    ret = math.log(close_price) - math.log(previous_price)
                    observation = ret * ret / dt
                    lf = math.exp(-math.log(2) * dt / self.fast_half_life)
                    ls = math.exp(-math.log(2) * dt / self.slow_half_life)
                    self._vfast = observation if self._vfast is None else lf * self._vfast + (1 - lf) * observation
                    self._vslow = observation if self._vslow is None else ls * self._vslow + (1 - ls) * observation
                    self._returns.append((close_ts, ret, dt))
            self._previous = (close_ts, close_price)
        self._pending = (bucket, float(ts), float(price))

    def summary(self) -> dict:
        if self._latest is None:
            return {"samples": 0, "price": None, "ts": None, "received_ts": None,
                    "source": "none", "official": False, "vol_fast": None,
                    "vol_slow": None, "momentum": 0.0, "valid": False,
                    "grid_seconds": self.grid_seconds, "rejected": self._rejected, "gaps": self._gaps}
        result = dict(self._latest)
        result.update(samples=len(self._returns),
                      vol_fast=math.sqrt(self._vfast * YEAR_SECONDS) if self._vfast is not None else None,
                      vol_slow=math.sqrt(self._vslow * YEAR_SECONDS) if self._vslow is not None else None,
                      variance_fast_per_second=self._vfast, variance_slow_per_second=self._vslow,
                      momentum=0.0, return_60s=0.0, valid=bool(self._returns),
                      grid_seconds=self.grid_seconds, rejected=self._rejected, gaps=self._gaps)
        anchor = next(((ts, p) for ts, p in reversed(self._closes) if ts <= result["ts"] - 60), None)
        if anchor is not None:
            ret = math.log(result["price"]) - math.log(anchor[1])
            denominator = math.sqrt((self._vslow or 0) * (result["ts"] - anchor[0]))
            result["return_60s"] = ret
            result["momentum"] = max(-10.0, min(10.0, ret / denominator)) if denominator > 0 else 0.0
        return result


def fee(quantity: int, price: float, multiplier: float = 1.0) -> float:
    """Conservative aggregate taker fee; actual exchange fill fee is authoritative."""
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
        raise ValueError("Quantity must be a nonnegative integer")
    if not _finite(price) or not 0 <= price <= 1 or not _finite(multiplier) or multiplier < 0:
        raise ValueError("Invalid price or fee multiplier")
    p = Decimal(str(price))
    value = Decimal("0.07") * Decimal(str(multiplier)) * quantity * p * (1 - p)
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_CEILING))


def _normal_cdf(z: float) -> float:
    return 0.5 * math.erfc(-z / math.sqrt(2))


def _average_probability(spot: float, strike: float, times: list[float], known_sum: float,
                         annual_vol: float, count: int = 60) -> float:
    """Moment-match the future arithmetic sum under zero physical GBM drift.

    For sorted times u_i, sum_ij(expm1(v*min(u_i,u_j))) is the
    O(n) weighted sum below. This is the exact variance of the GBM sum;
    its lognormal distribution approximation is explicitly approximate.
    """
    threshold = count * strike - known_sum
    if not times:
        return float(known_sum / count > strike)
    if threshold <= 0:
        return 1.0  # GBM's remaining prices are strictly positive.
    n = len(times)
    mean = n * spot
    variance_rate = annual_vol * annual_vol / YEAR_SECONDS
    covariance_sum = sum((2 * (n - i) - 1) * math.expm1(variance_rate * max(0.0, u))
                         for i, u in enumerate(sorted(times)))
    log_variance = math.log1p(covariance_sum / (n * n))
    if log_variance <= 1e-20:
        return float((known_sum + mean) / count > strike)
    # log(threshold / mean) loses precision when threshold and mean are close;
    # separate logarithms also avoid an unnecessary overflow-prone division.
    z = (math.log(mean) - math.log(threshold) - 0.5 * log_variance) / math.sqrt(log_variance)
    return _normal_cdf(z)


def _invalid(reason: str, now: float, seconds_to_close: float | None = None) -> dict:
    return {"p_yes": None, "p_low": None, "p_high": None, "components": {},
            "delta": None, "gamma": None, "theta": None, "vol": None,
            "basis_warning": True, "valid": False, "reason": reason,
            "as_of": now, "seconds_to_close": seconds_to_close,
            "band_type": "scenario sensitivity envelope; not a confidence interval",
            "model_validated": False}


def estimate(market: dict, feature_summary: dict, settings: dict, weights: dict | None = None,
             official_samples: list[dict] | None = None, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    if not _finite(now):
        return _invalid("Invalid evaluation time", time.time())
    close, strike = market.get("close_time"), market.get("strike")
    if not _finite(close) or not _positive(strike):
        return _invalid("Missing close time or positive strike", now)
    ttl = close - now
    # The series is hourly; farther maturities are outside this model's scope.
    if ttl > 3600.0 + 1e-6:
        return _invalid("Market is not the next hourly close", now, ttl)
    if market.get("strike_type", "greater") not in ("greater", "greater_than"):
        return _invalid("Only strict above-strike contracts are supported", now, ttl)
    slot_start = math.floor(close) - 60
    slots: dict[int, tuple[float, float]] = {}
    for sample in official_samples or []:
        ts, price = sample.get("ts"), sample.get("price")
        if not _finite(ts) or not _positive(price) or ts > now:
            continue
        second = math.floor(ts)
        if slot_start <= second < slot_start + 60:
            if second not in slots or ts > slots[second][0]:
                slots[second] = (ts, price)
    known_sum = 0.0
    known_decimal = Decimal(0)
    future: list[float] = []
    for second in range(slot_start, slot_start + 60):
        if second > now:
            future.append(second - now)
        elif second in slots:
            known_sum += slots[second][1]
            known_decimal += Decimal(str(slots[second][1]))
        else:
            return _invalid("Official settlement-window sample missing; spot proxy cannot replace it", now, ttl)
    if not future:
        # Preserve the strict strike boundary for decimal benchmark prints;
        # summing binary floats can turn an exact tie into a false YES.
        p = float(known_decimal > Decimal(str(strike)) * 60)
        return {"p_yes": p, "p_low": p, "p_high": p,
                "components": {name: p for name in COMPONENTS}, "delta": 0.0,
                "gamma": 0.0, "theta": 0.0, "vol": 0.0, "basis_warning": False,
                "valid": True, "reason": "All 60 official samples observed; strict arithmetic-average comparison",
                "as_of": now, "seconds_to_close": ttl, "official_sample_count": 60,
                "band_type": "fully observed outcome under current contract rule",
                "model_validated": False, "settlement_average": float(known_decimal / 60)}
    price, ts = feature_summary.get("price"), feature_summary.get("ts")
    if not _positive(price) or not _finite(ts):
        return _invalid("No usable spot observations", now, ttl)
    if ts > now + 2 or now - ts > settings.get("max_spot_age_seconds", 10):
        return _invalid("Spot observation is stale or future-dated", now, ttl)
    if feature_summary.get("samples", 0) < settings.get("min_samples", 120):
        return _invalid("Insufficient observed return samples for model warmup", now, ttl)
    vf, vs = feature_summary.get("vol_fast"), feature_summary.get("vol_slow")
    if not _finite(vf) or not _finite(vs) or min(vf, vs) < 0:
        return _invalid("Observed-time variance estimates unavailable", now, ttl)
    floor, cap = settings.get("vol_floor", 0.25), settings.get("vol_cap", 2.5)
    if not _positive(floor) or not _positive(cap) or cap < floor:
        return _invalid("Invalid annualized volatility bounds", now, ttl)
    if max(vf, vs) > cap:
        return _invalid("Observed volatility exceeds configured risk cap", now, ttl)
    volatilities = {"fast": max(floor, vf), "slow": max(floor, vs),
                    "stress": max(floor, vf, vs) * 1.35}
    raw_weights = weights if weights is not None else {"fast": 0.45, "slow": 0.40, "stress": 0.15}
    w = {name: raw_weights.get(name, 0.0) for name in COMPONENTS}
    if any(not _finite(x) or x < 0 for x in w.values()) or sum(w.values()) <= 0:
        return _invalid("Invalid ensemble weights", now, ttl)
    total_weight = sum(w.values())
    w = {name: value / total_weight for name, value in w.items()}

    def components_at(s: float, times: list[float] | None = None) -> dict[str, float]:
        return {name: _average_probability(s, strike, future if times is None else times, known_sum, vol)
                for name, vol in volatilities.items()}

    def ensemble_at(s: float, times: list[float] | None = None) -> float:
        values = components_at(s, times)
        return sum(w[name] * values[name] for name in COMPONENTS)

    components = components_at(price)
    p = sum(w[name] * components[name] for name in COMPONENTS)
    proxy = not bool(feature_summary.get("official", False))
    basis = settings.get("basis_bps", 8) / 10000 if proxy else 0.0
    if not _finite(basis) or not 0 <= basis < 1:
        return _invalid("Invalid basis stress", now, ttl)
    scenarios = list(components.values()) + list(components_at(price * (1 - basis)).values()) + list(components_at(price * (1 + basis)).values())
    h = min(max(price * 1e-5, 0.001), price * 0.25)
    up, down = ensemble_at(price + h), ensemble_at(price - h)
    theta_step = min(1.0, min(future) / 2)
    theta = ((ensemble_at(price, [u - theta_step for u in future]) - p) / theta_step
             if theta_step > 1e-6 else 0.0)
    result = {"p_yes": p, "p_low": min(scenarios), "p_high": max(scenarios),
              "components": components, "weights": w, "delta": (up - down) / (2 * h),
              "gamma": (up - 2 * p + down) / (h * h), "theta": theta,
              "vol": sum(w[name] * volatilities[name] for name in COMPONENTS),
              "volatilities": volatilities, "basis_warning": proxy,
              "valid": True, "reason": "Zero-drift physical GBM mixture; arithmetic-average moment approximation",
              "as_of": now, "seconds_to_close": ttl, "official_sample_count": len(slots),
              "future_sample_count": len(future), "future_first_seconds": min(future),
              "future_last_seconds": max(future), "volatility_floor_active": min(vf, vs) < floor,
              "band_type": "scenario sensitivity envelope; not a confidence interval",
              "model_validated": False, "greek_units": {"delta": "probability per ETH dollar",
              "gamma": "probability per ETH dollar squared", "theta": "probability per elapsed second"}}
    if not all(math.isfinite(result[name]) for name in ("p_yes", "p_low", "p_high", "delta", "gamma", "theta", "vol")):
        return _invalid("Nonfinite model calculation", now, ttl)
    return result


def _tick_round(price: float | Decimal, tick: float, up: bool) -> float:
    d, step = Decimal(str(price)), Decimal(str(tick))
    return float((d / step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * step)


def choose_entry(market: dict, quote: dict, estimate: dict, settings: dict) -> dict | None:
    """Select a fee/depth-aware candidate using UNVALIDATED convergence.

    This is deliberately a candidate heuristic, not a trained exit forecast.
    The caller controls execution permission and live promotion independently.
    """
    if not estimate.get("valid"):
        return None
    if market.get("fractional_trading_enabled", False):
        return None
    now = estimate.get("as_of", time.time())
    quote_ts = quote.get("ts")
    if not _finite(quote_ts) or not _finite(now) or not 0 <= now - quote_ts <= settings.get("max_quote_age_seconds", 5):
        return None
    if quote.get("ticker") != market.get("ticker"):
        return None
    if market.get("status", "active") not in ("active", "open", "initialized"):
        return None
    close = market.get("close_time")
    if not _finite(close) or close - now <= settings.get("entry_cutoff_seconds", 180):
        return None
    tick = market.get("tick_size", 0.01)
    if not _positive(tick) or tick >= 1:
        return None
    p, low, high = estimate.get("p_yes"), estimate.get("p_low"), estimate.get("p_high")
    if not all(_finite(x) for x in (p, low, high)) or not 0 <= low <= p <= high <= 1:
        return None
    configured_multiplier = settings.get("fee_multiplier", 1)
    market_multiplier = market.get("fee_multiplier", configured_multiplier)
    if not all(_finite(x) and x >= 0 for x in (configured_multiplier, market_multiplier)):
        return None
    multiplier = max(configured_multiplier, market_multiplier)
    budget = settings.get("max_trade_dollars", 2)
    slippage = settings.get("slippage_cents", 1) / 100
    reversion = settings.get("scalp_reversion", 0.35)
    if not _positive(budget) or not _finite(slippage) or slippage < 0 or not _finite(reversion) or not 0 <= reversion <= 1:
        return None
    candidates = []
    for side, conservative_p in (("yes", low), ("no", 1 - high)):
        bid, ask = quote.get(f"{side}_bid"), quote.get(f"{side}_ask")
        bid_size, ask_size = quote.get(f"{side}_bid_size"), quote.get(f"{side}_ask_size")
        if not all(_finite(x) for x in (bid, ask, bid_size, ask_size)):
            continue
        if not 0 < bid <= ask < 1 or min(bid_size, ask_size) < 1:
            continue
        spread = ask - bid
        if spread > settings.get("max_spread", 0.08) + 1e-12:
            continue
        price = _tick_round(Decimal(str(ask)) + Decimal(str(slippage)), tick, up=True)
        if not settings.get("min_contract_price", 0.08) <= price <= settings.get("max_contract_price", 0.90):
            continue
        midpoint = (Decimal(str(bid)) + Decimal(str(ask))) / 2
        horizon = min(settings.get("scalp_horizon_seconds", 300), close - now - settings.get("exit_buffer_seconds", 90))
        if horizon <= 0:
            continue
        effective_reversion = 1 - (1 - reversion) ** (horizon / 300)
        side_probability = p if side == "yes" else 1 - p
        # The ensemble influences the exit target; half its distance to the
        # least-favorable scenario is removed as an explicit model haircut.
        exit_target = (side_probability + conservative_p) / 2
        future_bid = Decimal(str(bid)) + Decimal(str(effective_reversion)) * (Decimal(str(exit_target)) - midpoint)
        expected_exit = _tick_round(min(Decimal(1) - Decimal(str(tick)),
                                        future_bid - Decimal(str(slippage))), tick, up=False)
        if expected_exit <= price or expected_exit >= 1:
            continue
        maximum = min(int(budget / price), int(bid_size), int(ask_size))
        for q in range(maximum, 0, -1):
            # Reserve per-contract rounding, matching the broker's fragmented-fill budget.
            entry_fee = round(q * fee(1, price, multiplier), 8)
            exit_fee = round(q * fee(1, expected_exit, multiplier), 8)
            cost = float(Decimal(str(price)) * q + Decimal(str(entry_fee)))
            if cost > budget:
                continue
            net_ev = round(q * expected_exit - exit_fee - cost, 10)
            net_roi = net_ev / cost
            net_settlement_edge = conservative_p - price - entry_fee / q
            if net_settlement_edge < settings.get("min_edge", 0.04) or net_ev <= 0 or net_roi < settings.get("min_net_roi", 0.03):
                continue
            candidates.append({"side": side, "price": price, "quantity": q, "cost": cost,
                               "fee": entry_fee, "net_ev": net_ev, "net_roi": net_roi,
                               "expected_exit": expected_exit, "expected_exit_fee": exit_fee,
                               "net_settlement_edge": net_settlement_edge, "spread": spread,
                               "horizon_seconds": min(settings.get("scalp_horizon_seconds", 300),
                                                      close - now - settings.get("exit_buffer_seconds", 90)),
                               "fee_multiplier": multiplier, "heuristic": True,
                               "model_validated": False,
                               "reason": "Unvalidated partial-convergence scalp heuristic; scenario haircut, both fees, both-side slippage and visible depth included"})
            break
    return max(candidates, key=lambda c: c["net_ev"], default=None)
