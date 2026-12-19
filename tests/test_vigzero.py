#!/usr/bin/env python3
"""
VIGZERO // SYNDICATE TERMINAL — Full Verification Suite
Tests all mathematical, risk, exclusion, grading, CLV/Brier, and
anti-overfitting self-improvement rules in-memory without mutating
the clean production 100.00u betting_ledger.json.
"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agent0_market_scout as a0
import vigzero_engine as eng


def make_clean_ledger() -> dict:
    return {
        "terminal": "VIGZERO // SYNDICATE TERMINAL",
        "model_version": "vigzero_v1.0",
        "currency": "u",
        "timezone": "Europe/Sofia",
        "last_sync_eet": "2026-12-19T03:38:00+02:00",
        "bankroll": {
            "starting": 100.0,
            "current": 100.0,
            "peak": 100.0,
            "trough_since_peak": 100.0,
            "drawdown_pct": 0.0,
            "circuit_breaker_active": False,
            "circuit_breaker_recovery_target": None,
            "active_kelly_multiplier": 0.25,
            "base_kelly_multiplier": 0.25,
        },
        "bankroll_history": [],
        "bets": [],
    }


def make_clean_rules() -> dict:
    return eng.load_json(Path(__file__).resolve().parent.parent / "rules_changelog.json")


class TestAgent0MarketScout(unittest.TestCase):
    def test_exclusions(self) -> None:
        excluded_cases = [
            ("UEFA Youth League", "Arsenal U19", "Bayern U19"),
            ("Premier League 2 U21", "Chelsea U21", "Liverpool U21"),
            ("Italy Primavera 1", "Inter U19", "Milan U19"),
            ("England Reserves League", "Leeds Reserves", "Burnley Reserves"),
            ("WSL Women", "Arsenal W", "Chelsea W"),
            ("Liga F Femenina", "Barcelona", "Real Madrid"),
            ("Club Friendlies", "Ajax", "PSV"),
            ("International Friendlies", "Germany", "France"),
            ("Eerste Divisie", "Jong Ajax", "De Graafschap"),
            ("3. Liga", "Borussia Dortmund II", "1860 Munich"),
            ("Regional Amateur League", "FC Town", "SC Village"),
        ]
        for lg, h, a in excluded_cases:
            flag, _ = a0.is_excluded_fixture(lg, h, a)
            self.assertTrue(flag, f"Should exclude: {lg} | {h} vs {a}")

        kept_cases = [
            ("Premier League", "Arsenal", "Chelsea"),
            ("Serie A", "Inter", "Napoli"),
            ("Bundesliga", "Bayern Munich", "Bayer Leverkusen"),
            ("Champions League", "Real Madrid", "Liverpool"),
            ("First League", "Ludogorets", "Levski Sofia"),
        ]
        for lg, h, a in kept_cases:
            flag, reason = a0.is_excluded_fixture(lg, h, a)
            self.assertFalse(flag, f"Should keep: {lg} | {h} vs {a} (got {reason})")

    def test_power_novig_probabilities(self) -> None:
        # Standard Pinnacle 1X2 ~2.4% vig
        probs, margin = a0.compute_novig_probabilities({"Home": 2.10, "Draw": 3.45, "Away": 3.70})
        self.assertAlmostEqual(sum(probs.values()), 1.0, places=5)
        self.assertGreater(margin, 2.0)
        self.assertLess(margin, 4.5)
        # 2-way Pinnacle AH
        probs2, margin2 = a0.compute_novig_probabilities({"Home": 1.95, "Away": 1.95})
        self.assertAlmostEqual(probs2["Home"], 0.5, places=5)
        self.assertAlmostEqual(probs2["Away"], 0.5, places=5)
        self.assertAlmostEqual(margin2, 2.564, places=2)

    def test_line_movement_classification(self) -> None:
        lm_for = a0.classify_line_movement(2.15, 2.00, 0.465, 0.500)
        self.assertEqual(lm_for["direction"], "HEAVY_STEAM_FOR")
        lm_against = a0.classify_line_movement(2.00, 2.18, 0.500, 0.458)
        self.assertEqual(lm_against["direction"], "HEAVY_STEAM_AGAINST")
        lm_stable = a0.classify_line_movement(2.05, 2.06, 0.488, 0.485)
        self.assertEqual(lm_stable["direction"], "STABLE")


class TestQuantRiskAndAuditEngine(unittest.TestCase):
    def test_guardrails_singles_odds_ev_correlation_and_kelly(self) -> None:
        ledger = make_clean_ledger()
        rules = make_clean_rules()
        proposals = [
            # Valid Pinnacle single (+5.0% EV, odds 2.10, fair 0.50 -> f*=0.04545, 0.25x=1.136%)
            {
                "fixture_id": 1001,
                "kickoff_eet": "2026-12-19T19:00:00+02:00",
                "date_eet": "2026-12-19",
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "league": "Premier League",
                "country": "England",
                "liquidity_tier": "sharp",
                "bookmaker": "Pinnacle",
                "market_type": "Asian Handicap",
                "side": "Home",
                "line": -0.5,
                "selection": "Arsenal -0.5 AH",
                "odds": 2.10,
                "pinnacle_novig_prob": 0.476,
                "fair_prob": 0.50,
            },
            # Same fixture_id -> MUST be rejected by 1-bet-per-match correlation rule
            {
                "fixture_id": 1001,
                "kickoff_eet": "2026-12-19T19:00:00+02:00",
                "date_eet": "2026-12-19",
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "league": "Premier League",
                "country": "England",
                "liquidity_tier": "sharp",
                "bookmaker": "Pinnacle",
                "market_type": "Over/Under",
                "side": "Over",
                "line": 2.5,
                "selection": "Over 2.5 Goals",
                "odds": 2.00,
                "pinnacle_novig_prob": 0.49,
                "fair_prob": 0.515,
            },
            # Odds < 1.80 -> MUST reject
            {
                "fixture_id": 1002,
                "date_eet": "2026-12-19",
                "home_team": "Bayern",
                "away_team": "Mainz",
                "league": "Bundesliga",
                "liquidity_tier": "sharp",
                "market_type": "1X2",
                "side": "Home",
                "selection": "Bayern (1X2)",
                "odds": 1.65,
                "pinnacle_novig_prob": 0.60,
                "fair_prob": 0.65,
            },
            # Parlay -> MUST reject
            {
                "fixture_id": 1003,
                "date_eet": "2026-12-19",
                "bet_type": "PARLAY",
                "home_team": "A",
                "away_team": "B",
                "league": "Serie A",
                "market_type": "1X2",
                "odds": 3.20,
                "fair_prob": 0.40,
            },
            # Low liquidity with +2.5% EV (< +3.0% floor) -> MUST reject
            {
                "fixture_id": 1004,
                "date_eet": "2026-12-19",
                "home_team": "Team X",
                "away_team": "Team Y",
                "league": "Small League",
                "liquidity_tier": "low_liquidity",
                "market_type": "1X2",
                "side": "Home",
                "odds": 2.05,
                "fair_prob": 0.50,  # +2.5% EV
            },
            # Contrarian hype trap veto -> MUST reject
            {
                "fixture_id": 1005,
                "date_eet": "2026-12-19",
                "home_team": "Hype FC",
                "away_team": "Underdog FC",
                "league": "La Liga",
                "liquidity_tier": "sharp",
                "market_type": "1X2",
                "side": "Home",
                "odds": 2.10,
                "fair_prob": 0.52,
                "agent3_review": {"contrarian_veto": True},
            },
            # Heavy steam against (-3.0%) without public news -> halve stake
            {
                "fixture_id": 1006,
                "date_eet": "2026-12-19",
                "home_team": "Inter",
                "away_team": "Lazio",
                "league": "Serie A",
                "liquidity_tier": "sharp",
                "market_type": "1X2",
                "side": "Home",
                "selection": "Inter (1X2)",
                "odds": 2.10,
                "pinnacle_novig_prob": 0.47,
                "fair_prob": 0.53,  # f*=10.27%, 0.25x=2.57%, 0.5x steam=1.28%
                "line_movement": {"implied_prob_shift_pct": -3.0, "direction": "HEAVY_STEAM_AGAINST"},
                "agent3_review": {"steam_explained_by_public_news": False},
            },
        ]

        approved, rejected = eng.evaluate_and_size_slate(proposals, ledger, rules, pass_mode="final")
        self.assertEqual(len(approved), 2)
        self.assertEqual(len(rejected), 5)
        fids = {b["fixture_id"] for b in approved}
        self.assertEqual(fids, {1001, 1006})
        bet_1006 = next(b for b in approved if b["fixture_id"] == 1006)
        self.assertAlmostEqual(bet_1006["kelly_multiplier_used"], 0.125, places=4)

    def test_daily_15_pct_exposure_scaling_and_single_cap(self) -> None:
        ledger = make_clean_ledger()
        rules = make_clean_rules()
        # 6 huge-edge bets each hitting the 3.5% single cap = 21% raw -> must scale proportionally to 15.0%
        proposals = []
        for i in range(6):
            proposals.append(
                {
                    "fixture_id": 2000 + i,
                    "kickoff_eet": "2026-12-19T20:00:00+02:00",
                    "date_eet": "2026-12-19",
                    "home_team": f"Home {i}",
                    "away_team": f"Away {i}",
                    "league": "Premier League",
                    "liquidity_tier": "sharp",
                    "market_type": "1X2",
                    "side": "Home",
                    "selection": f"Home {i} (1X2)",
                    "odds": 2.20,
                    "pinnacle_novig_prob": 0.45,
                    "fair_prob": 0.58,  # f* = 23%, 0.25x = 5.75% -> capped at 3.5%
                }
            )
        approved, rejected = eng.evaluate_and_size_slate(proposals, ledger, rules, pass_mode="final")
        self.assertEqual(len(approved), 6)
        self.assertEqual(len(rejected), 0)
        total_pct = sum(b["stake_pct"] for b in approved)
        self.assertAlmostEqual(total_pct, 15.0, places=1)
        for b in approved:
            self.assertTrue(b["scaled_by_daily_cap"])
            self.assertAlmostEqual(b["stake_pct"], 2.5, places=2)

    def test_drawdown_circuit_breaker_and_50pct_recovery(self) -> None:
        ledger = make_clean_ledger()
        rules = make_clean_rules()["active_rules"]
        # Drop from peak 100 -> 84 (16% DD >= 15%) -> trigger 0.125x, recovery target = 92.0
        ledger["bankroll"]["current"] = 84.0
        bk = eng.refresh_bankroll_state(ledger, rules)
        self.assertTrue(bk["circuit_breaker_active"])
        self.assertAlmostEqual(bk["active_kelly_multiplier"], 0.125)
        self.assertAlmostEqual(bk["circuit_breaker_recovery_target"], 92.0)

        # Partial recovery to 90.0 -> still active!
        ledger["bankroll"]["current"] = 90.0
        bk = eng.refresh_bankroll_state(ledger, rules)
        self.assertTrue(bk["circuit_breaker_active"])
        self.assertAlmostEqual(bk["active_kelly_multiplier"], 0.125)

        # 50% drawdown recovered at 92.0 -> resets to 0.25x!
        ledger["bankroll"]["current"] = 92.0
        bk = eng.refresh_bankroll_state(ledger, rules)
        self.assertFalse(bk["circuit_breaker_active"])
        self.assertAlmostEqual(bk["active_kelly_multiplier"], 0.25)

    def test_asian_handicap_and_totals_grading(self) -> None:
        # Quarter AH -0.25 on 1-1 draw -> half-loss (-0.5 * stake)
        bet_q = {"market_type": "Asian Handicap", "side": "Home", "line": -0.25, "odds": 2.00, "stake_units": 2.0}
        st, pnl, brier_y = eng.grade_bet_outcome(bet_q, 1, 1)
        self.assertEqual(st, "LOST")
        self.assertAlmostEqual(pnl, -1.0)
        self.assertAlmostEqual(brier_y, 0.25)

        # Quarter AH -0.75 on 2-1 win -> half-win (+0.5 * stake * (odds-1))
        bet_q2 = {"market_type": "Asian Handicap", "side": "Home", "line": -0.75, "odds": 2.00, "stake_units": 2.0}
        st2, pnl2, brier_y2 = eng.grade_bet_outcome(bet_q2, 2, 1)
        self.assertEqual(st2, "WON")
        self.assertAlmostEqual(pnl2, 1.0)
        self.assertAlmostEqual(brier_y2, 0.75)

        # Whole Total Over 2.0 on 1-1 -> VOID
        bet_ou = {"market_type": "Over/Under", "side": "Over", "line": 2.0, "odds": 1.95, "stake_units": 2.0}
        st3, pnl3, brier_y3 = eng.grade_bet_outcome(bet_ou, 1, 1)
        self.assertEqual(st3, "VOID")
        self.assertAlmostEqual(pnl3, 0.0)
        self.assertIsNone(brier_y3)

    def test_agent4_anti_overfitting_and_self_improvement(self) -> None:
        ledger = make_clean_ledger()
        rules_doc = make_clean_rules()

        # 19 bets with bad CLV -> MUST NOT alter rules (< 20 threshold)
        settlements = []
        for i in range(19):
            bid = f"VZ-TEST-{i}"
            ledger["bets"].append(
                {
                    "id": bid,
                    "fixture_id": 3000 + i,
                    "date_eet": "2026-12-19",
                    "league": "Volatile League",
                    "market_type": "1X2",
                    "side": "Home",
                    "line": None,
                    "selection": "Home (1X2)",
                    "odds": 2.00,
                    "fair_prob": 0.52,
                    "ev_pct": 4.0,
                    "stake_units": 1.0,
                    "status": "PENDING",
                }
            )
            settlements.append(
                {
                    "bet_id": bid,
                    "home_goals_90": 1 if i % 2 == 0 else 0,
                    "away_goals_90": 0 if i % 2 == 0 else 1,
                    "closing_novig_odds": 2.04,  # -1.96% negative CLV
                }
            )

        rep19 = eng.run_agent4_audit(ledger, rules_doc, settlements)
        self.assertEqual(rep19["total_settled_non_void"], 19)
        self.assertEqual(len(rep19["rule_changes"]), 0)
        self.assertEqual(rules_doc["current_version"], "vigzero_v1.0")

        # 20th bet crosses >= 20 anti-overfitting gate -> MUST trigger rule update v1.0 -> v1.1
        bid20 = "VZ-TEST-19"
        ledger["bets"].append(
            {
                "id": bid20,
                "fixture_id": 3019,
                "date_eet": "2026-12-19",
                "league": "Volatile League",
                "market_type": "1X2",
                "side": "Home",
                "line": None,
                "selection": "Home (1X2)",
                "odds": 2.00,
                "fair_prob": 0.52,
                "ev_pct": 4.0,
                "stake_units": 1.0,
                "status": "PENDING",
            }
        )
        rep20 = eng.run_agent4_audit(
            ledger,
            rules_doc,
            [{"bet_id": bid20, "home_goals_90": 2, "away_goals_90": 0, "closing_novig_odds": 2.04}],
        )
        self.assertEqual(rep20["total_settled_non_void"], 20)
        self.assertGreater(len(rep20["rule_changes"]), 0)
        self.assertEqual(rules_doc["current_version"], "vigzero_v1.1")
        self.assertIn("Volatile League", rules_doc["active_rules"]["blacklisted_leagues"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
