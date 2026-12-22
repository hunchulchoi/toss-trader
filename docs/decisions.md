# Architecture Decisions

## ADR-019 Remove the Cursor CLI from the daily panel

Status: accepted 2026-12-22; supersedes the Cursor parts of the daily panel ADRs

- The panel runner no longer starts `cursor-agent`. In the two weeks before
  removal all 52 quant and skeptic opinions had already come from the API
  fallback.
- Analysts are direct API calls without MCP or web search: quant
  `anthropic/claude-sonnet-5-5`, skeptic `gemini/gemini-4-neon`, Risk
  `gemini/gemini-3.8-flash`, each falling back to the other provider. Stage
  names keep the keys `gpt`, `grok`, and `gemini` for stored history.
- Analyst prompts state that no tool is available and route omitted facts to
  the judge. The bounded `toss_paper_panel_evidence` and official-web research
  rules remain only in the judge prompt.

## ADR-018 Hold-period exits and a minimum trade risk floor

Status: accepted 2026-12-22

- A v2 position plan reacts only to completed 1m bars stamped after
  `opened_at`. Earlier bars of the entry session never ratchet the high-water
  mark or trigger a stop, target, or trailing exit. Before this, the 10:05
  Hunter entries of 2026-12-14 (`082740`) and 2026-12-16 (`142210`) were
  stopped by the 09:00–09:01 bars and filled at the 09:01–09:02 open. Those
  two paper fills stay in the ledger as recorded.
- Live sizing (`DEFAULT_POSITION_SIZING_POLICY` and
  `HERMES_EXPERIMENTAL_SIZING_POLICY`, including the Hunter liquidity policy)
  skips an entry whose final planned heat is below 25% of the per-trade risk
  budget (`min_trade_risk_rate=0.25`). The check runs after heat, cluster,
  order, cash, and single-lot limits and reports `min-trade-risk` with
  `below-one-lot`. Leftover heat or cash no longer buys one-share positions
  that use a daily BUY and one of ten position slots.
- Each completed 1m bar is judged once, in time order.
  `paper_v2_position_plans.exit_evaluated_through` stores the last judged bar;
  a cycle walks only later bars, checks stop and target against the stop in
  force before that bar, and only then lets the bar's high ratchet the
  trailing stop. A stop lifted by a later high is never applied to an earlier
  low of the same session. This relies on ADR-012: a bar stamped `T` is
  complete at `T`.
- A single high-priced lot that carries a real risk unit is still allowed.
  Research and shadow policies keep the floor at `0`.
- `TRADING_ENABLED=false` (paper-only) is unchanged.

## ADR-017 Toss Trader v3 active strategy, smart exits, dynamic heat, and direct Anthropic/Gemini LLM engine

Status: accepted 2026-12-03

- Add full exit lifecycle (`target_price`, `trailing_stop_price`,
  `high_water_mark`, `atr14`, `max_hold_sessions`) to `V2PositionPlan` and
  `paper_v2_position_plans` (SQLite + PostgreSQL backward-compatible columns).
  Lock breakeven (+0.3% buffer) at +1.0R, trail below high-water mark at +1.5R+
  by `max(1.2 * ATR14, 3% * HWM)`, execute `take-profit` at target, use rolling
  `max(entry_ma50, current_ma50)` for pullback exits, and exit stagnant
  positions via `time-stop`.
- Compute `open_v2_heat` and `cluster_v2_heat` dynamically from
  `plan.current_open_heat`: once trailing stop reaches or exceeds `entry_price`,
  remaining open risk drops to `0`, preventing profitable holdings from
  permanently deadlocking the portfolio heat budget.
- Make deterministic protective `SELL` exits advisory-only so LLM timeouts or
  rejections can never block stop-loss or take-profit execution.
- Calibrate entry sizing and setups for a KRW 1,000,000 paper portfolio:
  Rule `1.5% / 6% / 3% / 1.0x ATR` and Hermes `3% / 12% / 6% / 1.0x ATR` with a
  `1.5x` single-lot risk tolerance guard; add `SetupType.BREAKOUT` (20-day high
  with 1.3x volume); promote `RSI <= 40` oversold confirmation and intraday
  3-bar reclaim entries; widen daily arm window to 09:01–11:30 KST and Hunter
  entry window to 10:01–14:00 KST; stop blocking on benign IR (`기업설명회`) or
  expired unresolved preannouncements.
- Fix non-consecutive PIT flow gaps in `summarize_flow` (return `None` instead
  of raising `ValueError`), allow 2 auth retries on `TossClient` 401
  `token-revoked`, and allow n8n intraday workflow to forward valid shared
  snapshots to Hermes even on Rule `partial_failure`.
- Add direct stdlib `AnthropicAnalyzer` (`claude-sonnet-5-5` /
  `claude-haiku-5-5`) and `GeminiAnalyzer` (`gemini-3.8-flash` /
  `gemini-4-neon`) with automatic `MultiProviderAnalyzer` fallback using
  Infisical `ANTHROPIC_API_KEY` and `GEMINI_API_KEY`. Redesign
  `HermesTradeAdvisor` as an active portfolio manager returning conviction and
  `sizeMultiplier` (`0.5`–`1.5`) with accurate `observedAt` and D-1 5m liquidity
  baseline, and switch `hermes-panel-runner.py` to direct Anthropic/Gemini APIs.
- Keep `TRADING_ENABLED=false` (paper-only); live trading remains disabled.
- v3.1 calibration (supersedes the exit and stop values above, same day): after
  a 69-session replay (2026-08-25 to 2026-12-03, KOSPI -21.11%), add a
  `069500` D-1 close `>=` MA20 market regime gate (fails open below 20 bars)
  and an MA200 long-term trend filter; raise the ATR stop floor to `1.8x ATR`
  for both Rule and Hermes; set targets to `3.5R` (breakout/pullback, 20
  sessions), `2.5R` (oversold, 12 sessions), otherwise `3.0R` (15 sessions);
  lock breakeven at `+1.5R` and trail from `+2.0R` by
  `max(2.0 * ATR14, 6% * HWM)`. The replay result (+3.68%) is in-sample to
  this calibration; the 2026-12-04 paper reset is the first out-of-sample run.

## ADR-016 Scope RECLAIM_LOST to Hunter signals

Status: accepted 2026-08-26

- Keep `RECLAIM_LOST` as a valid Hermes trade veto only when
  `signal.reason` is Hunter momentum reclaim.
- If a daily setup-v2 / Hermes experimental response uses only that code,
  strip it and treat the advice as approved. Other vetoes stay fail-closed.
- Do not treat a one-morning counterfactual as proof that earlier entries
  are more profitable.

Reason: the prompt already prioritized reclaim for Hunter, but the allowlist
applied the same veto to v2.3 daily experiments. On 2026-08-26 the 09:05
four-name reject delayed 로보스타 into a cheaper print and 서산 into a chase.

## ADR-015 Gate hourly LLM analysis with deterministic anomaly detection

Status: accepted 2026-08-26

- Run the market-day watch at 10:03 through 15:03 KST, offset from the normal
  five-minute paper cycle. Persist every check, but invoke one Hermes judge and
  send Telegram only when the anomaly identity is new or materially changed.
- Use stored session bars, market context, portfolio reason transitions, and
  operational counters as primary evidence. Allow only the existing cutoff-bound
  panel MCP and official public web sources; preserve their post-cutoff labels.
- Treat a later outperforming no-BUY symbol as hindsight review evidence only.
  It cannot authorize a trade, relax a gate, or establish that an executable
  entry was missed.
- Show both the deterministic check and any Hermes judgment in the timeline
  conversation view. Store the Hermes content and token usage in the panel
  opinion ledger.

Reason: invoking an LLM every five minutes repeats the same frozen evidence and
creates alert and token noise. A deterministic hourly prefilter preserves the
audit trail while reserving research and Telegram for changed evidence.

## ADR-014 Give panel agents cutoff-bound evidence search

Status: accepted 2026-08-26

- Keep the supplied panel JSON as the primary evidence. Allow GPT/Grok/Gemini
  reviewers and the Hermes judge to search only when a required fact is omitted
  or opinions conflict.
- Expose one fixed read-only MCP tool with two topics: session ledger summary and
  a trace for at most ten explicit symbols. Resolve the cutoff from the claimed
  panel's stored `briefing.observedAt`; reject future, unknown, or over-age panel
  IDs and never accept SQL text.
- Run Cursor in an empty temporary workspace with only the internal panel MCP.
  Split `/mcp` (three Telegram status tools) from `/panel-mcp` (one cutoff tool).
  Run the Hermes judge with explicit `web,toss-panel` toolsets so terminal, file,
  code execution, Grafana, and current-status tools are absent.
  Permit public research only from KRX, KIS Developers, OpenDART, and the Korean
  public data portal, with source time and post-cutoff labeling.
- Never convert post-cutoff research into historical strategy input or missed-buy
  evidence. Distinguish omitted panel fields, missing source data, and unsearched
  facts. `missing-price-setup` is a normal rejection, not a data outage.

Reason: compact panel JSON intentionally omits full transitions and fills. Forcing
agents to use only that JSON produced repeated “data missing” prose even when the
read-only ledger contained the answer. Arbitrary DB, terminal, Grafana, Toss API,
write, and order access remain outside the panel boundary.

## ADR-008 Hermes uses strategy gates as paper evidence

- Status: accepted
- Date: 2026-08-24

### Decision

Keep Rule on strict setup-v2.3. Give Hermes a separate, bounded paper-only pool:
Rule selections first, then D-1 liquidity-ranked static-eligible common stocks,
up to 30 symbols. Treat `missing-price-setup`, `rsi-chase`, and
`falling-knife` as advisor evidence rather than automatic Hermes vetoes.

Mandatory PIT/event data, imminent events, gap checks, integer-share sizing,
heat, cash, order/account Risk, market session, and the 09:30 entry cutoff stay
deterministic and fail-closed. Every Hermes entry is labeled
`hermes-experimental` and remains isolated from Rule results and real trading.
Rule retains 0.5% per-trade, 2% open, and 1% UNKNOWN-cluster heat. Hermes paper
uses 2% per-trade and 6% open/UNKNOWN-cluster heat; both retain ATR stops,
integer shares, the KRW 700,000 order ceiling, cash, and account RiskManager.

### Reason

The prior Hermes path could only review a signal after Rule's full strategy gate
approved it. With a KRW 1,000,000 portfolio and rare D-1 setups, both ledgers
therefore repeated the same zero-signal result and produced no independent
strategy sample. The new split tests discretionary evidence use without
weakening data integrity or execution safety.

### Failure contract

- Missing PIT/event facts or malformed market data never become model judgment.
- Hermes cannot override sizing, cash, RiskManager, calendar, or entry time.
- Advisor failure remains a rejected paper decision with no fill.
- Rule and Hermes results are asymmetric experiments, not direct A/B evidence.

## ADR-007 Opening entries use a D-1 setup-first known pool

- Status: accepted
- Date: 2026-08-21

### Decision

Build the entry pool by observing the prior completed session's KRX rows at
08:35 KST and intersecting them with `market_symbols`. Evaluate every statically eligible symbol's
completed 200-day history before applying the candidate cap, then rank actual
price-setup passes by D-1 trading value. Freeze that result for the next Seoul
session, including a valid zero-symbol result.

Same-day Toss and afternoon KRX rankings no longer change the production entry
membership. They may be retained later as non-authoritative shadow research.
The 1m runner reuses that prepared D-1 daily snapshot for the frozen Seoul
session; it must not recollect daily candles and silently revise membership
between universe selection and opening-bar evaluation.
The 10-minute entry window, opening gap check, sizing, heat, cash, account Risk,
and held-position SELL paths remain unchanged.

### Reason

The former process selected a realtime Top30 first and then looked for a rare
daily setup inside it. A five-session replay over the known pool observed only
34 price setups in 980 evaluations, so the ordering created avoidable candidate
misses and made afternoon membership changes unusable after the entry window.

### Failure contract

- D-1 rows must have `available_at <= decision time`.
- Acquisition or parse errors fail the run and do not create a success cache.
- Completed evaluation with no setup is a normal zero-symbol success.
- No late entry, opening-price backfill, or retroactive fill is allowed.

## ADR-006 Daily analysis runs in the main Hermes container

- Status: accepted
- Date: 2026-08-19

### Decision

The n8n closing workflow persists a daily panel job after both paper portfolios
finish. A no-agent Hermes cron script claims the job and invokes three fixed,
read-only Cursor models in two isolated rounds:

- Grok `cursor-grok-4.6-high-fast`: quant analyst
- Grok `cursor-grok-4.6-high-fast`: skeptic / anomaly detector
- Gemini `gemini-3.7-flash-high`: Risk Manager

Hermes `openai-codex/gpt-5.6-terra` judges the six labeled responses. Every
opinion and provider-reported token count is persisted before the final judge
text is sent through the existing Alertmanager-to-Telegram path.

### Reason

Hermes `terminal` runs in a separate Python container without Cursor binaries.
The authenticated `cursor-agent` exists only in the main Hermes container.
Running the fixed script there preserves that boundary and avoids exposing the
Docker socket, Cursor credentials, or arbitrary shell execution to n8n.
The runner pins `HOME=/opt/data` and `XDG_CONFIG_HOME=/opt/data/.config` for
Cursor subprocesses because the Hermes scheduler inherits the root wrapper's
environment even though jobs execute as the `hermes` user.

### Failure contract

- Any missing model round fails the panel and suppresses the final report.
- Opinions completed before a peer failure remain stored with token usage.
- A running job may be reclaimed after 30 minutes; opinion writes are
  idempotent by `(panel_id, stage)`.
- The closing cycle queue and panel execution are separate. n8n never waits for
  model latency.

## ADR-005 Official PIT inputs remain fail-closed

Status: accepted 2026-08-15

- Preserve OpenDART CFS and OFS account facts; derive valuation in a separate,
  versioned snapshot and prefer CFS.
- Unknown filing time becomes next observed market session 08:00 KST.
- Unscheduled events may only block after availability, never before receipt.
- DataGo archive rows are not assumed available at the historical close.
- DataGo universe `published_at` records source provenance. Strategy
  `available_at` is the later of the conservative D+2 08:00 KST policy and the
  row's actual timezone-aware `retrieved_at`; unresolved recent sessions remain
  unavailable.
- `security_type=UNKNOWN` forbids TopN eligibility. Name heuristics are not an
  official instrument master.
- Forward-consensus multipliers remain x1.0 until licensed PIT snapshots exist.

## ADR-001 Agent worktree isolation

- Status: accepted
- Date: 2026-08-14

### Decision

Use Herdr for terminal/session state and assign one Git worktree per role:

- Codex builder: `agent/codex`
- Cursor reviewer/UI: `agent/cursor`
- agy researcher: `agent/agy`

The canonical checkout remains the integration point for `main`.

### Reason

- Concurrent edits do not overwrite each other.
- Review remains independent from implementation.
- Role names survive future agent or model changes.

### Coordination consequence

Git branches do not provide real-time shared files. `docs/tasks.md` on `main` is
canonical; agents fetch/rebase before claiming work and hand off with a commit
hash. Herdr prompts carry urgent state between sync points.
## ADR-009 Hermes reviews Hunter without execution authority

Status: accepted 2026-08-24

- Hunter remains `strategyInput=false` and `shadowOnly=true`.
- Hermes reviews the daily selected set once as `approve/watch/reject`; it cannot
  call RiskManager, create a signal, fill an order, or change Hunter ranking.
- Persist the full opinion and token usage separately from the deterministic plan.
- Compare all Hunter plans with the Hermes-approved subset using stored 1m candles.
  Same-bar stop/target ambiguity resolves to stop and no fees or slippage are claimed.
- Hermes unavailability is an audit event, never a paper-cycle failure.

## ADR-010 Promote approved Hunter plans to Hermes paper only

Status: accepted 2026-08-25; supersedes ADR-009 execution authority only

- Preserve the original `momentum-shadow-v2` audit as `strategyInput=false` and
  `shadowOnly=true`; historical research meaning must not be rewritten.
- Promote only deterministic Top2 candidates with a persisted Hermes `approve`
  into the shared `hunterEntry` snapshot. Mark this derived copy
  `strategyInput=true`, `shadowOnly=false`, and `paperOnly=true`.
- Rule never consumes `hunterEntry`. Hermes may enter only from 10:01 through
  10:05 KST, using the latest completed 1m close plus adverse slippage rather
  than the stale 10:01 research price.
- Revalidate same-session provenance, a current completed bar, untouched stop,
  target not already reached, and stop distance at most 3%. Then require both
  the normal Hermes trade advisor and the unchanged RiskManager.
- Persist an ordinary v2 position plan so later cycles keep hard-stop and SELL
  observation even if the symbol leaves the next shared candidate snapshot.
- Keep `TRADING_ENABLED=false`; this authority is paper-only and supplies no
  live-trading authorization or profitability claim.

## ADR-011 Make final Hunter review advisory and size by liquidity

Status: accepted 2026-08-25; refines ADR-010

- Keep the batched Hunter `approve` as the only LLM direction decision. The
  later Trade Hermes call remains persisted with opinion and token usage, but
  its rejection or unavailability cannot block a Hunter paper signal.
- Preserve fail-closed Trade Hermes behavior for every non-Hunter signal and
  preserve the unchanged RiskManager for all signals.
- Before Hunter sizing, require five consecutive completed one-minute bars,
  the reclaim floor, at least 50% of the prior five-minute trading value, and
  untouched stop/target constraints.
- Limit Hunter notional to 10% of the recent five-minute average per-minute
  trading value, then apply the existing risk/cash/heat/700,000 KRW limits.
  Reject a result below one share.
- Give Trade Hermes normalized liquidity, acceleration, order participation,
  constrained veto codes, and explicit evidence. Qualitative resistance claims
  without evidence remain commentary, not execution authority.

## ADR-012 Use the current completed minute for v2 entry execution

Status: accepted 2026-08-25; refines ADR-007 entry execution

- Keep the first completed bar's open as immutable evidence for the D+1 gap and
  setup-low validity checks.
- At each 09:01~09:30 evaluation, use the latest completed 1m close for paper
  execution, sizing, cash, heat, and slippage. If that minute is unavailable,
  wait; never reuse the first bar's open as a later-cycle fill.
- Toss minute timestamps are completion labels. A candle stamped `09:05` is
  complete at `09:05`; do not add another minute before exposing it to v2.
- An opening at or below the prior setup low invalidates the authoritative Rule
  entry for the whole arm window. From 09:15 through 09:30, a reclaim followed
  by three consecutive closes above 99.5% of the setup low may be stored as
  `setup-v2:shadow:invalid-stop-reclaim` with no signal, Risk call, or fill.
- Preserve Rule sizing at 0.5% per trade, 2% total heat, and 1% UNKNOWN-cluster
  heat. This correction creates no new live-trading authority.

## ADR-013 Observe invalid-stop reclaims without extending Rule entry

Status: accepted 2026-08-25; refines ADR-012 research only

- Keep the authoritative Rule entry window unchanged through 09:30.
- From 09:15 through the final scheduled 15:20 cycle, scan every crossing back
  above the prior setup low. A failed three-bar hold must not prevent a later
  crossing from being evaluated.
- Persist the first valid crossing, three-bar completion, 99.5% hold floor,
  next-bar hypothetical entry evidence when available, and intraday low through
  the hold. Label a hold completed after 09:30 as
  `setup-v2:shadow:invalid-stop-reclaim-late`.
- These records never create a signal, call Hermes/RiskManager, reserve cash or
  heat, or write a paper fill. Repeated cycle observations are analysis rows,
  not independent samples.
