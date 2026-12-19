# Antigravity Scheduled Automation — 18:00 Daily (Europe/Sofia)

- **Name**: `VIGZERO 18:00 Quant Audit & Final Scan`
- **Schedule**: `Daily at 18:00` (`6:00 PM`)
- **Timezone**: `Europe/Sofia`
- **Repository**: `nadeling-ux/vigzero-terminal`

## Automation Prompt
```text
Execute the 18:00 Daily Quant Audit, CLV Review & Final Lineup/Steam Scan for VIGZERO // SYNDICATE TERMINAL following `.agents/skills/vigzero-syndicate/SKILL.md` and `agents/SYNDICATE_RUNBOOK.md`:

1. Run Agent 0 Settlement (`python3 agent0_market_scout.py --mode settle`) to pull 90-minute final scores and closing Pinnacle No-Vig odds for all completed open bets.
2. Run Agent 4 Quant Auditor (`python3 vigzero_engine.py audit --settlements runtime/settlement_input.json --commit`) to grade W/L/V, update bankroll/peak/drawdown circuit breaker, compute No-Vig CLV% & Brier Score, and apply the strict >=20 settled bet anti-overfitting self-improvement protocol in `rules_changelog.json`.
3. Run Agent 0 Final Scan (`python3 agent0_market_scout.py --mode final`) to re-scan 100% of unstarted fixtures through `12:30` tomorrow (catching late-opening Americas/Asia Pinnacle lines as well as European evening kickoffs), verify `stats.pagination.complete == true`, and compare 18:00 Pinnacle odds against the 12:00 baseline snapshot in `odds_snapshots.json` to calculate exact line movement (steam/drift).
4. Quantitatively pre-screen 100% of remaining `qualifying_fixtures` in `runtime/slate_final.json` (plus all open `PROVISIONAL` bets), then run isolated Agent 1 (late lineup & weather refresh) -> Agent 2 (clean-context pricing) -> Agent 3 (blank-context Devil's Advocate, Contrarian check, and Pinnacle reverse-steam veto/half-stake rule) -> `python3 vigzero_engine.py apply-risk --proposals runtime/agent3_audited.json --pass-mode final --commit` to finalize today's PENDING singles within the 15% daily exposure cap.
5. Automatically `git add betting_ledger.json odds_snapshots.json rules_changelog.json`, `git commit`, and `git push origin main`.
```
