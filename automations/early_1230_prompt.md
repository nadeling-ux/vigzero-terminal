# Antigravity Scheduled Automation — 12:00 Daily (Europe/Sofia)
> Compatibility alias for `automations/early_1200_prompt.md` (kept so existing automations referencing this path continue working cleanly).

- **Name**: `VIGZERO 12:00 Early Slate Scan`
- **Schedule**: `Daily at 12:00` (`12:00 PM`)
- **Timezone**: `Europe/Sofia`
- **Repository**: `nadeling-ux/vigzero-terminal`

## Automation Prompt
```text
Execute the 12:00 Daily Early Slate Scan & Odds Snapshot for VIGZERO // SYNDICATE TERMINAL following `.agents/skills/vigzero-syndicate/SKILL.md` and `agents/SYNDICATE_RUNBOOK.md`:

1. Run Agent 0 (`python3 agent0_market_scout.py --mode early`) to pull 100% of senior soccer fixtures in the rolling 24h noon-to-noon window (dropping youth U17-U23, reserves, amateur, women's, friendlies), fetch Pinnacle odds (with sharp fallback), compute Power No-Vig probabilities, and save the 12:00 baseline snapshot in `odds_snapshots.json`.
2. Run Agent 1 (Deep Context Scout via live web search) on qualifying fixtures for concise 5-point briefs (Team News, Tactics, Motivation, Weather, Public Sentiment).
3. Run Agent 2 (Sharp Pricing & +EV Analyst) in a clean isolated subagent context to compute explicit fair probabilities and propose qualifying singles (odds >= 1.80, EV >= +2.0% sharp / +3.0% low-liq / active rules).
4. Run Agent 3 (Syndicate Risk Manager & Devil's Advocate) in a blank isolated subagent context to attack theses, enforce Contrarian Sentiment checks, then run `python3 vigzero_engine.py apply-risk --proposals runtime/agent3_audited.json --pass-mode early --commit` to size Quarter-Kelly stakes (0.125x if drawdown circuit breaker is active), cap single bets at 3.5%, skip <0.5%, enforce max 1 bet/fixture, and scale proportionally if daily open exposure exceeds 15%.
5. Automatically `git add betting_ledger.json odds_snapshots.json rules_changelog.json`, `git commit`, and `git push origin main`.
```
