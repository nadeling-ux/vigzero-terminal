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

## 12:00 Daily Procedure (`early` pass)
1. Run **Agent 0**:
   ```bash
   python3 agent0_market_scout.py --mode early
   ```
   Inspect `runtime/slate_early.json`. If `qualifying_fixtures == 0`, skip Agents 1–3 and commit `odds_snapshots.json` if changed.
2. Spawn **Agent 1 (Deep Context Scout)** via `invoke_subagent` (`TypeName: "research"` or `"self"` with live web search):
   - Pass ONLY the qualifying fixtures from `runtime/slate_early.json` (prioritize Pinnacle-priced fixtures in active leagues).
   - Require a concise 5-point brief per fixture: `(1) Team News`, `(2) Tactics`, `(3) Motivation & Schedule Spot`, `(4) Weather`, `(5) Public Sentiment`.
   - Write output to `runtime/agent1_briefs.json`.
3. Spawn **Agent 2 (Sharp Pricing & +EV Analyst)** via a **fresh** `invoke_subagent` (clean context):
   - Give it ONLY `runtime/slate_early.json` (Pinnacle No-Vig odds, line movement, and TheStatsAPI team/match `xg_context` when `xg_available` is true), `runtime/agent1_briefs.json`, and `rules_changelog.json`.
   - Require explicit `fair_prob` (`0.00–1.00`), `EV% = (decimal_odds * fair_prob) - 1`, and a concise pricing thesis for every single `>= +2.0%` EV (`+3.0%` low-liq / `+3.5%` restricted).
   - Write proposals to `runtime/agent2_proposals.json`.
4. Spawn **Agent 3 (Syndicate Risk Manager & Devil's Advocate)** via a **fresh blank-context** `invoke_subagent`:
   - Give it `runtime/agent2_proposals.json`, `runtime/agent1_briefs.json` (sentiment & news only), and `betting_ledger.json`.
   - Require it to attack every thesis, enforce the Contrarian Sentiment check (set `contrarian_veto: true` if buying into public hype), and check Pinnacle steam.
   - Write audited proposals to `runtime/agent3_audited.json`.
5. Run the deterministic sizing & guardrail engine:
   ```bash
   python3 vigzero_engine.py apply-risk --proposals runtime/agent3_audited.json --pass-mode early --commit
   ```
6. Commit & push updated JSON files:
   ```bash
   git add betting_ledger.json odds_snapshots.json rules_changelog.json
   git diff --cached --quiet || (git commit -m "syndicate(early): $(TZ=Europe/Sofia date +%Y-%m-%d) 12:00 EET scan" && git push origin main)
   ```

## 18:00 Daily Procedure (`final` pass)
1. Run **Agent 0 (Settlement)** & **Agent 4 (Quant Auditor)**:
   ```bash
   python3 agent0_market_scout.py --mode settle
   python3 vigzero_engine.py audit --settlements runtime/settlement_input.json --commit
   ```
   Review any newly settled bets in `betting_ledger.json` and enrich `agent4_audit.lesson` if specific tactical/lineup post-mortem context applies. Never violate the `< 20` settled bet anti-overfitting lock.
2. Run **Agent 0 (Final Line Movement Scan)**:
   ```bash
   python3 agent0_market_scout.py --mode final
   ```
3. Run isolated **Agent 1 → Agent 2 (Clean Context) → Agent 3 (Blank Context)** on `runtime/slate_final.json`:
   - Agent 1 refreshes late lineup confirmations / injury scratches / weather shifts.
   - Agent 2 re-prices with updated Pinnacle No-Vig odds & 12:00→18:00 line movement.
   - Agent 3 enforces Contrarian Sentiment check AND Pinnacle Reverse-Steam check (if sharp money steamed heavily against our side `<= -2.5%` implied prob shift between 12:00 and 18:00 without public news, veto or halve stake).
   - Remove any `PROVISIONAL` bets from today that failed final lineup/steam confirmation before committing confirmed `PENDING` bets.
4. Run deterministic sizing & commit:
   ```bash
   python3 vigzero_engine.py apply-risk --proposals runtime/agent3_audited.json --pass-mode final --commit
   ```
5. Commit & push updated JSON files:
   ```bash
   git add betting_ledger.json odds_snapshots.json rules_changelog.json
   git diff --cached --quiet || (git commit -m "syndicate(final): $(TZ=Europe/Sofia date +%Y-%m-%d) 18:00 EET audit & slate" && git push origin main)
   ```
