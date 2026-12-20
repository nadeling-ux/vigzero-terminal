---
name: vigzero-syndicate
description: Executes the isolated 5-agent VIGZERO sharp soccer betting syndicate (12:00 Early Slate Scan & 18:00 Quant Audit + Final Steam Scan), enforces deterministic Kelly/CLV guardrails, and pushes updated JSON ledgers to main.
---
# VIGZERO // 5-Agent Sharp Soccer Syndicate Workflow

Always operate inside `/home/antigravity/nadeling-ux/vigzero-terminal`.
Never commit `.env`, API keys, or files under `runtime/`. Only commit `betting_ledger.json`, `odds_snapshots.json`, and `rules_changelog.json`.

## Hard Portfolio Guardrails (Non-Negotiable)
- **Singles only**: `1X2`, `Asian Handicap`, `Over/Under`. Parlays/accumulators strictly forbidden.
- **Odds floor**: Decimal odds `>= 1.80`.
- **EV floor**: `>= +2.0%` over Pinnacle No-Vig (`>= +3.0%` low-liquidity / non-Pinnacle; `>= +3.5%` restricted leagues/markets; skip blacklisted leagues/markets from `rules_changelog.json`).
- **Volume**: Unlimited daily singles if all guardrails pass.
- **Correlation**: Maximum 1 bet per `fixture_id`.
- **Staking**: Quarter Kelly (`0.25x`, or `0.125x` if Drawdown Circuit Breaker is active at `>= 15%` below `peak_bankroll` until 50% recovered). Cap single bet at `3.5%`, skip `< 0.5%`, scale proportionally if daily open risk exceeds `15.0%`.
- **Exclusions**: Drop all youth (U17–U23), reserves, amateur, women's, and friendly matches.

## Zero-Gap End-to-End Coverage Protocol (`12:00 → 12:30` Next Day)
- **Window & DST Safety**: Agent 0 scans `[today 12:00:00 Europe/Sofia, tomorrow 12:30:00 Europe/Sofia)` using explicit wall-clock dates (`compute_scan_window`) and `--max-fixtures 0` (uncapped, up to 50 pages / 5,000 matches). The 30-minute overlap past tomorrow's `12:00` guarantees zero dropped fixtures from cloud-schedule jitter (`0–15 min`) or the `10-min` pre-kickoff lock, while `vigzero_engine.py`'s `1-bet-per-fixture` firewall prevents duplicate bets.
- **Full-Slate Quantitative Pre-Screen (No Truncation)**: After Agent 0 writes `runtime/slate_{mode}.json`, run a deterministic Python screen across **100% of `qualifying_fixtures`** (covering European afternoon/evening, Americas overnight, AND next-morning Asia/Australia matches — NEVER truncate to only the first N matches!). Verify `stats.pagination.complete == true`.
- **End-to-End Forwarding**: Forward **every** fixture passing the quantitative screen (e.g., xG/Poisson edge `>= +2.0%` vs Pinnacle No-Vig, significant Pinnacle steam/drift `|shift| >= 1.2%`, or high-conviction mispricing signal across ALL regions in the window) through Agent 1 (live web search 5-point context) → Agent 2 (clean context) → Agent 3 (blank context).
- **Late-Opening Line Catch**: The `18:00` final pass re-scans **all remaining unstarted fixtures** through `12:30` tomorrow so overnight Americas & next-morning Asia/Oceania fixtures whose Pinnacle lines open in the afternoon are also captured and priced.

## 12:00 Daily Procedure (`early` pass)
0. **Settle completed prior-day/overnight bets first** (so finished matches clear out of `Active Pending Slate` and Quarter-Kelly sizes today's picks off the true bankroll):
   ```bash
   python3 agent0_market_scout.py --mode settle
   python3 vigzero_engine.py audit --settlements runtime/settlement_input.json --commit
   ```
1. Run **Agent 0** (uncapped full window):
   ```bash
   python3 agent0_market_scout.py --mode early
   ```
   Inspect `runtime/slate_early.json`. Confirm `stats.pagination.complete == true` and note `window_start_eet` → `window_end_eet`. If `qualifying_fixtures == 0`, skip Agents 1–3 and commit `betting_ledger.json` / `odds_snapshots.json` / `rules_changelog.json` if changed.
2. **Quantitative Pre-Screen (100% of `qualifying_fixtures`)**:
   - Evaluate EVERY qualifying fixture in `runtime/slate_early.json` (all leagues & all kickoff hours through `12:30` tomorrow) using xG/Dixon-Coles model edge vs Pinnacle No-Vig and opening-to-current movement so zero regions or late kickoffs are missed.
3. Spawn **Agent 1 (Deep Context Scout)** via `invoke_subagent` (`TypeName: "research"` or `"self"` with live web search):
   - Pass ALL shortlisted fixtures from the 100% pre-screen (prioritize Pinnacle-priced fixtures in active leagues, covering every time block in the 12:00–12:30 window).
   - Require a concise 5-point brief per fixture: `(1) Team News`, `(2) Tactics`, `(3) Motivation & Schedule Spot`, `(4) Weather`, `(5) Public Sentiment`.
   - Write output to `runtime/agent1_briefs.json`.
4. Spawn **Agent 2 (Sharp Pricing & +EV Analyst)** via a **fresh** `invoke_subagent` (clean context):
   - Give it ONLY `runtime/slate_early.json` (Pinnacle No-Vig odds, line movement, and TheStatsAPI team/match `xg_context` when `xg_available` is true), `runtime/agent1_briefs.json`, and `rules_changelog.json`.
   - Require explicit `fair_prob` (`0.00–1.00`), `EV% = (decimal_odds * fair_prob) - 1`, and a concise pricing thesis for every single `>= +2.0%` EV (`+3.0%` low-liq / `+3.5%` restricted).
   - Write proposals to `runtime/agent2_proposals.json`.
5. Spawn **Agent 3 (Syndicate Risk Manager & Devil's Advocate)** via a **fresh blank-context** `invoke_subagent`:
   - Give it `runtime/agent2_proposals.json`, `runtime/agent1_briefs.json` (sentiment & news only), and `betting_ledger.json`.
   - Require it to attack every thesis, enforce the Contrarian Sentiment check (set `contrarian_veto: true` if buying into public hype), and check Pinnacle steam.
   - Write audited proposals to `runtime/agent3_audited.json`.
6. Run the deterministic sizing & guardrail engine:
   ```bash
   python3 vigzero_engine.py apply-risk --proposals runtime/agent3_audited.json --pass-mode early --commit
   ```
7. Commit, push & verify GitHub Pages terminal update:
   ```bash
   gh auth status
   git add betting_ledger.json odds_snapshots.json rules_changelog.json
   git diff --cached --quiet || git commit -m "syndicate(early): $(TZ=Europe/Sofia date +%Y-%m-%d) 12:00 EET scan"
   for i in 1 2 3; do git push origin main && break || sleep 5; done
   gh api repos/nadeling-ux/vigzero-terminal/pages/builds/latest --jq '{status, commit, updated_at, error}'
   ```

## 18:00 Daily Procedure (`final` pass)
1. Run **Agent 0 (Settlement)** & **Agent 4 (Quant Auditor)**:
   ```bash
   python3 agent0_market_scout.py --mode settle
   python3 vigzero_engine.py audit --settlements runtime/settlement_input.json --commit
   ```
   Review any newly settled bets in `betting_ledger.json` and enrich `agent4_audit.lesson` if specific tactical/lineup post-mortem context applies. Never violate the `< 20` settled bet anti-overfitting lock.
2. Run **Agent 0 (Final Line Movement & Late-Opening Scan)**:
   ```bash
   python3 agent0_market_scout.py --mode final
   ```
   Confirm `stats.pagination.complete == true` across all remaining fixtures through `12:30` tomorrow.
3. **Quantitative Pre-Screen (100% of remaining `qualifying_fixtures`)** + isolated **Agent 1 → Agent 2 (Clean Context) → Agent 3 (Blank Context)** on `runtime/slate_final.json`:
   - Screen 100% of unstarted fixtures through `12:30` tomorrow (including newly priced Americas overnight & next-morning Asia/Oceania matches plus all existing `PROVISIONAL` bets).
   - Agent 1 refreshes late lineup confirmations / injury scratches / weather shifts.
   - Agent 2 re-prices with updated Pinnacle No-Vig odds & 12:00→18:00 line movement.
   - Agent 3 enforces Contrarian Sentiment check AND Pinnacle Reverse-Steam check (if sharp money steamed heavily against our side `<= -2.5%` implied prob shift between 12:00 and 18:00 without public news, veto or halve stake).
   - Remove any `PROVISIONAL` bets from today that failed final lineup/steam confirmation before committing confirmed `PENDING` bets.
4. Run deterministic sizing & commit:
   ```bash
   python3 vigzero_engine.py apply-risk --proposals runtime/agent3_audited.json --pass-mode final --commit
   ```
5. Commit, push & verify GitHub Pages terminal update:
   ```bash
   gh auth status
   git add betting_ledger.json odds_snapshots.json rules_changelog.json
   git diff --cached --quiet || git commit -m "syndicate(final): $(TZ=Europe/Sofia date +%Y-%m-%d) 18:00 EET audit & slate"
   for i in 1 2 3; do git push origin main && break || sleep 5; done
   gh api repos/nadeling-ux/vigzero-terminal/pages/builds/latest --jq '{status, commit, updated_at, error}'
   ```
