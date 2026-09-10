# Hourly ETH research specification

Research checked 10 September 2026. This document distinguishes implemented calculations from research hypotheses. No historical or forward profitability has been established for this new strategy. Passing software tests establishes specific numerical and execution invariants, not an economic edge.

## What the contract actually measures

The current [Kalshi ETH contract terms](https://assets.kalshi.com/contract_terms/ETH.pdf) specify the arithmetic mean of the final 60 seconds of CF Benchmarks' Ethereum Real-Time Index. The example market's `rules_primary` specifies strict **above** the threshold. A tie resolves NO for this above-strike contract. The earlier 2024 regulatory filing used a trimmed five-minute mean; that historical version is not the current modeling target.

Direct public reads of [the KXETHD series endpoint](https://api.elections.kalshi.com/trade-api/v2/series/KXETHD) returned `frequency: hourly`, `fee_type: quadratic`, `fee_multiplier: 1`, and metadata describing 60 samples in the final minute. Its metadata was last updated 24 August 2026. Archive current metadata and rule versions with observations. If rules change, require a supported interpretation before generating entries.

The observed market `KXETHD-26SEP1001-T3244.99` had `close_time: 2026-09-10T05:00:00Z`, `expected_expiration_time: 2026-09-10T05:05:00Z`, and `expiration_time: 2026-09-17T05:00:00Z`. The latter is a contingency horizon, not the remaining price-risk horizon. Discovery must match the **next exact top-of-hour close** in series KXETHD. Do not choose the smallest expiration field or a fixed daily listing. Use `floor_strike` and `strike_type` from the API; do not infer contractual comparisons from display text alone.

[CF Benchmarks describes ERTI](https://www.cfbenchmarks.com/data/indices/ETHUSD_RTI) as a composite of eligible exchange order data. Its website indicates licensing arrangements for real-time or historical feed access. A Coinbase or Kraken spot observation is a useful proxy, but does not become an official index sample. The source timestamp, receipt timestamp, provider and official/proxy status must survive storage and replay. A configured basis stress is a scenario, not a proven bound on index/proxy divergence.

## Implemented probability model

The initial engine uses a zero-physical-drift geometric Brownian motion (GBM) baseline. It does not assume the user can continuously hedge a Kalshi digital contract. The familiar terminal diagnostic is

`p_terminal = Phi((log(S/K) - 0.5*sigma^2*tau) / (sigma*sqrt(tau)))`.

Here `sigma` and `tau` must use compatible units. Internally variance is per second and elapsed time is in seconds. Display volatility uses a 365-day, 24-hour crypto year. Replacing physical drift with a risk-free rate gives a risk-neutral benchmark, not a demonstrated winning probability. [Black and Scholes (1973)](https://doi.org/10.1086/260062) supplies the option-pricing foundation; its replication assumptions do not establish that a discrepancy against a market quote is collectible profit.

The implemented calculation accounts for the arithmetic settlement average rather than plugging the current spot into a terminal digital formula. Its 60 sample slots are `close_time - 60, ..., close_time - 1`, keyed by UTC second. For every slot already elapsed, a valid official observation is required. Future samples in a supplied history are ignored. Repeated samples in one second do not count as extra seconds.

Let the known sample sum be `B`, and let the `n` remaining future sample times measured from now be `u_i`. Under zero-drift GBM with variance rate `v`, the future price sum `R` has

```
E[R] = n*S
Var[R] = S^2 * sum_i sum_j expm1(v*min(u_i,u_j))
```

For sorted `u_i`, the covariance sum equals `sum_i (2*(n-i)-1)*expm1(v*u_i)` with zero-based indexing. This reduces each moment evaluation from quadratic to linear work in at most 60 samples. The first two moments are exact under the specified GBM; the distribution of an arithmetic sum of correlated lognormals is not itself exactly lognormal.

The code moment-matches the remaining sum to a lognormal:

```
v_L = log1p(Var[R] / E[R]^2)
m_L = log(E[R]) - v_L/2
p_yes ~= 1 - Phi((log(60*K-B)-m_L)/sqrt(v_L))
```

The comparison becomes certain if the remaining threshold is nonpositive. Once all 60 official samples exist, the implementation performs the strict arithmetic comparison using decimal arithmetic so a decimal tie cannot become a false YES through binary-float summation. An observed outcome under the contract rule is still distinct from the exchange's posted settlement result and any review or correction process; position settlement must use the exchange result.

An elapsed missing official sample invalidates the estimate. An exchange proxy cannot silently fill a gap. Before the averaging window, fresh proxy observations can support research estimates with explicit basis stress. This distinction is especially material near the strike and expiry.

## Volatility and model uncertainty

Feature construction finalizes the last source observation in each five-second bin when a later bin arrives. Source timestamps establish novelty: polling a stale quote repeatedly creates no returns. Returns use actual elapsed source time between finalized bin closes. Empty periods are not filled with invented ticks. A source change or a gap above the configured threshold clears the return chain and requires fresh warmup.

For return `r` across actual elapsed time `dt`, the variance observation is `r^2/dt`. The two EWMAs use `lambda=exp(-log(2)*dt/half_life)` with initial half-lives of 120 and 1,800 seconds. At the default five-second sampling, 120 real return observations require approximately ten minutes. The summary also exposes a normalized 60-second momentum diagnostic; the probability model does not turn that indicator into an unfitted directional drift.

The ensemble combines fast EWMA, slow EWMA and a 1.35-times stressed-volatility component. Annualized floors protect against overconfidence after an unusually quiet path. Observed volatility above the cap invalidates the estimate instead of silently capping measured risk. Positive normalized ensemble weights preserve monotonic probabilities across strikes. Default weights and the stress multiplier are transparent starting assumptions, not optimized parameters.

`p_low` and `p_high` cover component and configured proxy-basis scenarios. They are **sensitivity envelopes, not calibrated confidence intervals**. They do not imply 90%, 95% or any other coverage guarantee. Numerical delta, gamma and theta are diagnostics of the approximate model; theta is per elapsed second while spot and already known samples are held fixed. It is not a guaranteed dollar-per-second decay.

[Corsi (2009)](https://people.unipi.it/fulvio_corsi/pubblicazioni/) motivates parsimonious combinations of realized-volatility horizons. Its original daily/weekly/monthly evidence is not a validation of these intrahour ETH parameters. Fitted HAR, jump models, Student-t innovations or filtered historical simulation are future challengers subject to a common held-out comparison.

## What can make an intrahour trade profitable

The settlement model estimates a probability of an eventual outcome. Selling intrahour requires a buyer at an executable price. A favorable settlement-value estimate is insufficient to forecast that bid or the time at which it arrives.

The current candidate generator therefore labels its exit estimate an **unvalidated partial-convergence heuristic**. For a side with current bid `b`, ask `a`, scenario-haircut fair value `p*` and convergence fraction `kappa`, it assumes

`future_bid = b + kappa*(p* - (a+b)/2)`.

The settlement-edge hurdle uses `p_low` for YES and `1-p_high` for NO. The exit target `p*` is halfway between that conservative scenario and the weighted ensemble's side probability, so learned ensemble weights influence the exit estimate. Effective convergence over horizon `h` is `1-(1-0.35)^(h/300)` by default. This rate is an assumption, not an empirically estimated speed. The configured entry slippage is added to the ask and rounded upward to a permissible tick to form the buy limit. Exit slippage is subtracted from the hypothetical future bid and rounded downward. Both entry and exit fees are included. Current ask and bid depth must both cover the chosen quantity, although today's bid depth is no guarantee of future depth.

```
cost = quantity*entry_limit + entry_fee
net_EV_heuristic = quantity*expected_exit - exit_fee - cost
net_ROI_heuristic = net_EV_heuristic/cost
```

Candidate quantity is the largest eligible integer that fits the fee-inclusive budget and visible depth. The default $2 limit includes entry fees and slippage reserve. Fees are not omitted because an order is expected to be small. A caller must also enforce portfolio, event, pending-order, cooldown and daily risk limits. The heuristic may generate paper candidates; it is not by itself evidence sufficient to promote a live strategy.

Kalshi's [current orderbook API](https://docs.kalshi.com/api-reference/market/get-market-orderbook) returns YES and NO bids. YES ask is the complement of NO bid, with the corresponding opposite-side size. Last trade and midpoint are not executable liquidation prices. A missing bid remains missing; it is not replaced by a model price or zero-valued phantom fill.

The [July 7, 2026 fee schedule](https://kalshi.com/docs/kalshi-fee-schedule.pdf) gives taker fees `0.07*M*C*P*(1-P)`, and a maker formula with coefficient `0.0175`; settlement has no fee. Its written rounding language now refers to centicent precision, while its illustrative tables retain whole-cent examples. The fee utility conservatively rounds aggregate taker fees upward to a cent. Entry budgets, candidate economics, and replay additionally reserve per-contract rounding to cover fragmented fills. Actual fill fee fields remain authoritative in live accounting. Market metadata overrides a lower configured multiplier. These estimates deliberately overstate typical fees; they must not understate realized ledger costs.

At the unrounded standard taker formula, a 50-cent entry sold for 55 cents earns about 2.9% net after both fees, before additional spread or slippage. A 10% gross price move can therefore miss the user's 3% net goal. Whole-cent conservative rounding may reduce the modeled return further.

## Trade frequency and correlated risk

The objective is expected net profit with controlled drawdown, not a quota of hourly trades. An empty candidate set is a valid result. Small winners do not imply low risk: 3% wins against 25% losses require a win rate above 89.3% just to break even before further costs. Max loss can be the entire paid premium when an exit is unavailable; a stop-loss threshold is not an execution guarantee.

All strikes at one close are exposed to the same settlement average. If `K_i<K_j`, then `p_i>=p_j` and the covariance of their YES indicators is `p_j-p_i*p_j`. A portfolio of many strikes is not a portfolio of independent bets. [Markowitz (1952)](https://doi.org/10.1111/j.1540-6261.1952.tb01525.x) motivates accounting for covariance; simple aggregate event exposure limits are more defensible initially than a poorly estimated optimizer.

[Shleifer and Vishny (1997)](https://shleifer.scholars.harvard.edu/publications/limits-arbitrage) emphasizes that apparent arbitrage typically consumes capital and bears risk. Here the relevant limitations include lack of a reliable hedge, uncertain convergence time, sparse exit liquidity, settlement basis and operational outages. A model discount should not be labeled risk-free arbitrage.

## Research and promotion design

1. Preserve source and receipt times. A replay may only use data received before a decision; source event time alone can create look-ahead when messages arrive late. Save book/depth snapshots, spot provider, model features, probabilities, settings and model versions, order intents, acknowledgements, fills, cancellations, actual fees and official outcomes.
2. Use chronological train, validation and test periods. Every strike and snapshot sharing an hourly outcome belongs in the same event group. Purge training labels that overlap the validation/test horizon. Never randomly split adjacent snapshots as though they were independent observations.
3. Separate predictive and economic evaluations. Score Brier and log loss, reliability by moneyness and time to close, and variance forecast error. Score the strategy by net dollars, drawdown, turnover, holding time, fill rate, adverse-selection markouts and tail loss. [Gneiting and Raftery (2007)](https://sites.stat.washington.edu/people/raftery/Research/PDF/Gneiting2007jasa.pdf) motivates proper probability scores and calibration.
4. Replay observed executable prices and depth with explicit latency and fees. A passive order touching the market does not prove it filled: queue position and prior volume matter. With snapshot-only data, use a conservative taker replay or mark passive fills unknowable. Preserve gaps and unresolved orders; do not manufacture profitable exits when books disappear.
5. Compare against the quoted-market baseline, simple zero-drift variance model, and no trading. Keep every attempted feature, threshold and strategy version. [Bailey, Borwein, Lopez de Prado and Zhu](https://escholarship.org/uc/item/4w1110bb) addresses backtest-selection risk; the [Deflated Sharpe Ratio](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf) also accounts for repeated search and non-normal returns. Their techniques do not turn inadequate data into proof.
6. Estimate uncertainty by event/day blocks, with enough varied market regimes. A million correlated snapshots do not represent a million independent outcomes. Stress higher fees, slower feeds, wider spreads, lower fills and index basis. Follow an untouched test with forward paper observations before claiming a result.
7. Calibrate model probabilities on resolved events. Logistic/beta or isotonic calibration requires a separated calibration set and adequate coverage. An exact confidence level must not be invented from ensemble dispersion.

Live deployment requires an operationally correct execution pipeline plus evidence that an explicitly versioned model and execution policy survive prospective evaluation. This document supplies no profitability claim and no prescribed percentage return forecast.

## Sequential adaptation

Evaluate models only after official labels arrive. An hourly close is not necessarily a settled result. Keep each issued prediction with its historical model version so later revisions do not overwrite the forecasts being evaluated.

A bounded update candidate is `w_new[m] proportional to w_old[m]*exp(-eta*event_loss[m])`. Aggregate a model's prediction losses within an hourly event before applying one update; correlated snapshots and strikes must not amplify one outcome into hundreds of learning steps. Proper scoring losses, weight floors, minimum effective event counts, maximum per-update changes and versioned rollback support stability. An evaluation each hour does not require a parameter change each hour. The numerical module accepts externally supplied nonnegative weights and does not retrain on its own.

Intrahour exit-model weights must be judged against realized executable-horizon outcomes rather than only terminal YES/NO labels. Save shadow outcomes for all eligible candidates, not only accepted trades, to expose selection bias. A failed challenger should remain in the research record. Background evaluation should prepare an artifact, validate it and publish it atomically; it must not block market collection or order reconciliation.

## Critical review of the requested papers and extra signals

| Source | Useful lesson | Relevance to the initial engine |
| --- | --- | --- |
| [Black and Scholes (1973)](https://doi.org/10.1086/260062) | Coherent option valuation and sensitivity diagnostics | Implement a transparent baseline, correcting the arithmetic-average target and distinguishing physical probability from a risk-neutral benchmark. |
| [Fama (1970)](https://doi.org/10.1111/j.1540-6261.1970.tb00518.x) | Make efficiency and predictive information testable | Treat inefficiency as a hypothesis. An assumption that retail participants are unsophisticated is not evidence of an edge. |
| [Markowitz (1952)](https://doi.org/10.1111/j.1540-6261.1952.tb01525.x) | Joint risk matters | Apply event and aggregate exposure controls; neighboring strikes share outcomes. |
| [Sharpe (1964)](https://doi.org/10.1111/j.1540-6261.1964.tb02865.x) | Systematic risk and equilibrium returns | Background for factor risk. CAPM is not a direct minute-ahead ETH forecast. |
| [Ross (1976)](https://doi.org/10.1016/0022-0531%2876%2990046-6) | Factor structure and arbitrage pricing restrictions | Useful risk framing; no ready-made hourly binary trading signal. |
| [Jensen and Meckling (1976)](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=94043) | Incentives and agency costs in corporate ownership | Governance background, with little direct predictive relevance to ETH settlement. |
| [Shleifer and Vishny (1997)](https://shleifer.scholars.harvard.edu/publications/limits-arbitrage) | Capital and convergence risks can sustain discrepancies | Require executable costs and liquidity assumptions. |
| [Trzetrzelewski, Relativistic Black-Scholes](https://arxiv.org/abs/1307.5122) | A finite-propagation theoretical extension changes volatility shape | The paper investigates European vanilla options. It does not establish superiority on hourly ETH arithmetic-average binaries. Research challenger only. |
| [Zeng et al., FCOC (2025)](https://arxiv.org/html/2511.10365v1) | Fractal features and alternative network dynamics for variance forecasting | It studies next-day S&P 500/DJI realized variance using intraday inputs and long feature windows. It does not validate ETH binaries, executable scalp returns or transaction costs; crypto/trading extensions are left for future research. Not implemented. |

[Cont, Kukanov and Stoikov](https://arxiv.org/abs/1011.6402) finds informative short-horizon order-flow imbalance in US stock data. This motivates testing underlying and contract-book imbalance, trade sign, depth and lead-lag, with honest timestamps. It does not justify copying a coefficient to ETH or Kalshi.

[Lo, Mamaysky and Wang](https://business.columbia.edu/sites/default/files-efs/pubfiles/19268/Lo-Mamaysky_wang_foundations.pdf) illustrates formalizing technical patterns and testing them empirically. EMA gaps, SMA, RSI/stochastic and Fibonacci-derived features must compete with simple returns and volatility; correlated transformations should not receive many independent votes. Momentum in the present module is diagnostic only.

News, Reddit sentiment, on-chain whale transfers, options-implied volatility and exchange funding are research candidates. Published time, receipt latency, availability, source reliability and label construction must be specified before backtesting them. A wallet transfer can be internal bookkeeping rather than directional buying. Unverified sentiment and narrative interpretation should not trigger live orders in the initial version.

The operational interpretation of the user's quantitative philosophy is reproducible hypotheses, reliable data, controlled experiments, accurate execution accounting and willingness to discard unprofitable ideas. No named manager's private strategy is claimed to have been reproduced.

## Numerical validation delivered

Focused automated tests cover monotonic strike/spot probabilities, sensitivity envelopes, the arithmetic-sum covariance formula against an independent double sum, exact future sample times, conditioning on already observed official prints, rejection of leaked future samples, missing official seconds, strict decimal ties, time/volatility units, source-time duplicate handling, grid sampling, warmup reset after outages/source changes, conservative fee rounding, complement-side probability handling, fee-inclusive $2 sizing, visible depth, quote freshness and entry cutoff.

These tests use synthetic fixtures. They do not report a backtest, forecast accuracy, annualized return, live fill performance or demonstrated profitability. Historical data assessment, exchange integration and complete operational tests are separate requirements described above.
