# VIGZERO // 5-Agent Isolated Syndicate Runbook

## Strict Cognitive Isolation Architecture

To prevent narrative anchoring and confirmation bias, the VIGZERO syndicate enforces strict information boundaries between its 5 specialized agents:

| Agent | Role | Execution Mode | Context Boundary | Inputs | Outputs |
|---|---|---|---|---|---|
| **Agent 0** | Market, Steam & xG Scout | Deterministic Python (`agent0_market_scout.py`) | Stateless TheStatsAPI script | `THESTATSAPI_API_KEY`, `odds_snapshots.json`, `rules_changelog.json` | `runtime/slate_{early\|final}.json` (with Pinnacle No-Vig odds + team/match xG), `runtime/settlement_input.json`, updated `odds_snapshots.json` |
| **Agent 1** | Deep Context Scout | Isolated Subagent (Live Web Search) | Only sees fixture matchups (NO fair probabilities, NO Agent 2/3 views) | Fixture list from Agent 0 (Pinnacle priority, non-blacklisted leagues) | Concise 5-point brief per fixture: Team News, Tactics, Motivation, Weather, Public Sentiment |
| **Agent 2** | Sharp Pricing & +EV Analyst | Isolated Subagent (**Clean Context**) | Sees ONLY Agent 0 No-Vig odds + line movement + xG context, Agent 1 5-point brief, and `rules_changelog.json` active rules | `slate_{mode}.json` + Agent 1 briefs + active rules | Fair win probabilities (`0.00–1.00`), explicit `EV% = (decimal_odds * fair_prob) - 1`, proposed singles `>= +2.0%` (`+3.0%` low-liq, `+3.5%` restricted) |
| **Agent 3** | Syndicate Risk Manager & Devil's Advocate | Isolated Subagent (**Blank Context**) + `vigzero_engine.py apply-risk` | Fresh blank context window; MUST attack Agent 2's thesis before sizing | Agent 2 proposals + Pinnacle 12:00→18:00 line movement + Agent 1 sentiment brief + `betting_ledger.json` | Final `APPROVE` (exact Kelly % & units) or `NO BET` verdicts committed to `betting_ledger.json` |
| **Agent 4** | Quant Auditor & Self-Improver | `vigzero_engine.py audit` + Qualitative Post-Match Lesson Review | Evaluates settled results strictly on process (No-Vig CLV% & Brier Score) | `settlement_input.json`, `betting_ledger.json`, `rules_changelog.json` | Graded W/L/V ledger, updated bankroll/peak/circuit breaker, segment matrix, versioned `rules_changelog.json` |

---

## Daily Schedule (Timezone: `Europe/Sofia`)

### Pass 1 — 12:00 Daily: Prior-Day Settlement, Early Slate Scan & Odds Snapshot
0. **Agent 0 (Settlement) & Agent 4 (Quant Audit)**: `python3 agent0_market_scout.py --mode settle && python3 vigzero_engine.py audit --settlements runtime/settlement_input.json --commit`
   - Grades any completed prior-day/overnight `PENDING`/`PROVISIONAL` bets so finished matches clear out of `Active Pending Slate` and today's stakes size off the updated bankroll.
1. **Agent 0**: `python3 agent0_market_scout.py --mode early`
   - Pulls 100% of daily senior fixtures (auto-dropping youth U17–U23, reserves, amateur, women's, friendlies).
   - Pulls Pinnacle odds (sharp fallback), computes Power No-Vig probabilities, saves 12:00 baseline in `odds_snapshots.json`, writes `runtime/slate_early.json`.
2. **Agent 1 (Subagent)**: Runs live web search for qualifying fixtures and produces 5-point context briefs:
   - (1) Team News (injuries, suspensions, expected lineups, rest days)
   - (2) Tactics (pressing vs low block, set-piece mismatch, style clash)
   - (3) Motivation & Schedule Spot (relegation, dead rubber, European look-ahead)
   - (4) Weather (wind/rain/pitch impacting tempo/totals)
   - (5) Public Sentiment (media hype or recency bias creating contrarian value)
3. **Agent 2 (Clean-Context Subagent)**: Prices fair probabilities (`0.00–1.00`) against Pinnacle No-Vig lines and outputs qualifying `+EV` singles (`odds >= 1.80`, respecting active league/market EV floors).
4. **Agent 3 (Blank-Context Subagent + `vigzero_engine.py`)**: Devil's Advocate audit + contrarian hype check + deterministic Kelly/cap sizing. Commits `PROVISIONAL` bets to `betting_ledger.json`.
5. **Git Publish**: `git add betting_ledger.json odds_snapshots.json rules_changelog.json && git commit -m "syndicate(early): 12:00 EET odds snapshot & provisional slate" && git push origin main`.

### Pass 2 — 18:00 Daily: Quant Audit, CLV Review & Final Lineup/Steam Scan
1. **Agent 0 (Settlement Fetch)**: `python3 agent0_market_scout.py --mode settle`
   - Fetches 90-minute final scores and closing Pinnacle No-Vig odds for all completed `PENDING`/`PROVISIONAL` singles.
2. **Agent 4 (Quant Audit & Self-Improver)**: `python3 vigzero_engine.py audit --settlements runtime/settlement_input.json --commit`
   - Grades W/L/V, updates `current_bankroll`, `peak_bankroll`, Drawdown Circuit Breaker (`>= 15%` -> `0.125x` Kelly until 50% recovery), computes No-Vig CLV% & Brier Score, and applies the strict `>= 20` settled bet anti-overfitting self-improvement protocol.
3. **Agent 0 (Final Scan & Steam/Drift)**: `python3 agent0_market_scout.py --mode final`
   - Compares 18:00 Pinnacle odds vs 12:00 `odds_snapshots.json` to calculate exact steam/drift (`STEAM_FOR`, `STEAM_AGAINST`, `HEAVY_STEAM_AGAINST`).
4. **Agent 1 → Agent 2 (Clean Context) → Agent 3 (Blank Context + `vigzero_engine.py`)**:
   - Re-checks confirmed/late lineups, enforces Pinnacle reverse-steam veto/half-stake rule (`<= -2.5%` implied prob shift without public news), upgrades confirmed picks to `PENDING` (and drops invalidated `PROVISIONAL` picks), enforces 15% daily exposure cap and 1-bet-per-fixture firewall.
5. **Git Publish**: `git add betting_ledger.json odds_snapshots.json rules_changelog.json && git commit -m "syndicate(final): 18:00 EET quant audit & final pending slate" && git push origin main`.
