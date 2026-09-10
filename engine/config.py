"""Validated, versioned settings; changes become visible only between decisions."""
from __future__ import annotations

import hashlib
import json
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    enabled: bool = False
    live_enabled: bool = False
    max_trade_dollars: float = Field(2.0, ge=0.10, le=100)
    max_exposure_dollars: float = Field(6.0, ge=0.10, le=500)
    daily_loss_limit: float = Field(10.0, gt=0, le=500)
    min_edge: float = Field(0.04, ge=0.01, le=0.50)
    min_net_roi: float = Field(0.03, ge=0.01, le=0.50)
    take_profit_roi: float = Field(0.08, ge=0.01, le=1)
    stop_loss_roi: float = Field(0.15, ge=0.01, le=0.75)
    max_hold_seconds: int = Field(600, ge=30, le=3600)
    entry_cutoff_seconds: int = Field(180, ge=90, le=1800)
    exit_buffer_seconds: int = Field(90, ge=65, le=900)
    cooldown_seconds: int = Field(1800, ge=30, le=14400)
    max_trades_per_hour: int = Field(2, ge=1, le=10)
    max_spread: float = Field(0.08, ge=0.01, le=0.30)
    max_quote_age_seconds: float = Field(5, ge=1, le=15)
    max_spot_age_seconds: float = Field(10, ge=1, le=30)
    min_samples: int = Field(120, ge=30, le=3600)
    basis_bps: float = Field(8, ge=1, le=100)
    slippage_cents: float = Field(1, ge=0.1, le=10)
    min_contract_price: float = Field(0.08, ge=0.01, le=0.80)
    max_contract_price: float = Field(0.90, ge=0.10, le=0.99)
    vol_floor: float = Field(0.25, ge=0.05, le=2)
    vol_cap: float = Field(2.5, ge=0.5, le=10)
    fee_multiplier: float = Field(1, ge=1, le=5)
    scalp_reversion: float = Field(0.35, ge=0.05, le=0.75)
    scalp_horizon_seconds: int = Field(300, ge=30, le=900)
    adaptation_rate: float = Field(0.05, ge=0, le=0.1)
    adaptation_min_events: int = Field(24, ge=24, le=1000)
    allow_settlement: bool = False
    snapshot_seconds: int = Field(5, ge=2, le=60)
    tracked_strikes: int = Field(12, ge=3, le=20)
    max_data_gb: float = Field(5, ge=.25, le=100)
    retention_days: int = Field(30, ge=1, le=365)
    grid_seconds: int = Field(5, ge=1, le=15)
    fast_half_life: int = Field(120, ge=30, le=900)
    slow_half_life: int = Field(1800, ge=300, le=7200)

    @model_validator(mode="after")
    def consistent(self):
        if self.max_trade_dollars > self.max_exposure_dollars:
            raise ValueError("Trade limit must be at most the total exposure limit")
        if self.entry_cutoff_seconds <= self.exit_buffer_seconds:
            raise ValueError("Entry cutoff must exceed the exit buffer")
        if self.min_contract_price >= self.max_contract_price:
            raise ValueError("Minimum contract price must be below maximum")
        if self.vol_floor >= self.vol_cap:
            raise ValueError("Volatility floor must be below cap")
        if self.fast_half_life >= self.slow_half_life:
            raise ValueError("Fast volatility half-life must be below slow half-life")
        return self

    @property
    def version(self):
        return hashlib.sha256(json.dumps(self.model_dump(), sort_keys=True).encode()).hexdigest()[:12]


PARAMETERS = {
    "Risk limits": ["max_trade_dollars", "max_exposure_dollars", "daily_loss_limit", "max_trades_per_hour", "cooldown_seconds"],
    "Entry and exit": ["min_edge", "min_net_roi", "take_profit_roi", "stop_loss_roi", "max_hold_seconds", "entry_cutoff_seconds", "exit_buffer_seconds", "allow_settlement", "max_spread", "min_contract_price", "max_contract_price"],
    "Model assumptions": ["basis_bps", "vol_floor", "vol_cap", "min_samples", "grid_seconds", "fast_half_life", "slow_half_life", "scalp_reversion", "scalp_horizon_seconds", "adaptation_rate", "adaptation_min_events"],
    "Data and costs": ["slippage_cents", "fee_multiplier", "max_quote_age_seconds", "max_spot_age_seconds", "snapshot_seconds", "tracked_strikes", "max_data_gb", "retention_days"],
}
