# VIGZERO // SYNDICATE TERMINAL

Institutional 5-agent sharp soccer betting syndicate, No-Vig CLV auditor, and live web terminal (`index.html`).

## Core Portfolio & Risk Guardrails
- **Markets**: Singles only (`1X2`, `Asian Handicap`, `Over/Under`). Parlays/accumulators strictly forbidden.
- **Odds & Edge Floor**: Decimal odds `>= 1.80`; minimum `+2.0% EV` over Pinnacle No-Vig (`+3.0%` for lower-liquidity/non-Pinnacle leagues; `+3.5%` for restricted segments).
- **Volume & Correlation**: Unlimited daily singles passing all guardrails; max `1` bet per fixture.
- **Staking**: Quarter Kelly (`0.25x`), single bet cap `3.5%`, minimum bet `0.5%`, simultaneous daily open exposure cap `15.0%` (proportional scaling).
- **Drawdown Circuit Breaker**: Tracks `peak_bankroll`; if drawdown reaches `>= 15.0%`, cuts Kelly multiplier to `0.125x` until `50%` of the peak-to-trough drawdown is recovered.
- **Exclusions**: Automatically drops youth (`U17–U23`), reserves, amateur, women's, and friendly matches.

## Architecture
| File | Purpose |
|---|---|
| `index.html` | Single-file institutional dark terminal (Chart.js CDN, 5 KPI cards, 3 tabs, 6-column ledger table, hidden 4-card expandable agent notes drawer, CSV export, cache-busted JSON loading) |
| `agent0_market_scout.py` | **Agent 0**: TheStatsAPI client (`Authorization: Bearer $THESTATSAPI_API_KEY`), exclusion filters, Pinnacle priority + sharp fallback, Power No-Vig de-vigging, team/match xG enrichment (`xg_available`), 12:30/17:30 line-movement steam/drift, 90-minute settlement & closing Pinnacle odds fetcher |
| `vigzero_engine.py` | Deterministic quant engine for **Agent 3** (Kelly sizing, caps, correlation firewall, steam/contrarian checks, drawdown breaker) and **Agent 4** (W/L/V & quarter-line AH/OU grading, No-Vig CLV%, Brier Score, >=20-bet anti-overfitting self-improvement) |
| `betting_ledger.json` | Live bankroll, active pending slate, settled archive, and equity history (initialized at `100.00 u`) |
| `odds_snapshots.json` | 12:30 EET baseline odds & 17:30 EET comparison snapshots |
| `rules_changelog.json` | Active model parameters (`vigzero_v1.0`) and Agent 4 versioned self-improvement changelog |
| `agents/SYNDICATE_RUNBOOK.md` | Full 5-agent cognitive isolation specification |
| `.agents/skills/vigzero-syndicate/SKILL.md` | Reusable Antigravity repo skill for unattended cloud runs |
| `automations/` | Ready-to-schedule `12:30` and `17:30` (`Europe/Sofia`) Antigravity automation prompts |
| `.github/workflows/` | Scheduled GitHub Actions workflows (`12:30` & `17:30` `Europe/Sofia` with DST guards) |
| `tests/test_vigzero.py` | Unit and integration verification suite |

## Quick Test
```bash
python3 tests/test_vigzero.py
python3 agent0_market_scout.py --mode healthcheck
```
