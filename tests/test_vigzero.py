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
        # Country-tagged amateur divisions (e.g. England Amateur -> National League South)
        flag_am, _ = a0.is_excluded_fixture("National League South", "Torquay", "Truro", country="England Amateur")
        self.assertTrue(flag_am, "Should exclude England Amateur country tag")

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
        self.assertAlmostEqual(lm_for["early_odds_1200"], 2.15)
        self.assertAlmostEqual(lm_for["final_odds_1800"], 2.00)
        lm_against = a0.classify_line_movement(2.00, 2.18, 0.500, 0.458)
        self.assertEqual(lm_against["direction"], "HEAVY_STEAM_AGAINST")
        lm_stable = a0.classify_line_movement(2.05, 2.06, 0.488, 0.485)
        self.assertEqual(lm_stable["direction"], "STABLE")

        # Verify settlement snapshot fallback supports both 12:00/18:00 and legacy 12:30/17:30 slots
        snaps = {
            "snapshots": {
                "2026-12-19": {
                    "mt_legacy": {"final_1730": {"selections": {"1X2|Home": {"novig_odds": 2.04, "novig_prob": 0.4902}}}},
                    "mt_new": {"final_1800": {"selections": {"1X2|Home": {"novig_odds": 1.98, "novig_prob": 0.5051}}}},
                }
            }
        }
        o_leg, p_leg = a0._lookup_snapshot_novig({"fixture_id": "mt_legacy", "date_eet": "2026-12-19", "market_key": "1X2|Home"}, snaps)
        self.assertAlmostEqual(o_leg, 2.04)
        self.assertAlmostEqual(p_leg, 0.4902)
        o_new, p_new = a0._lookup_snapshot_novig({"fixture_id": "mt_new", "date_eet": "2026-12-19", "market_key": "1X2|Home"}, snaps)
        self.assertAlmostEqual(o_new, 1.98)
        self.assertAlmostEqual(p_new, 0.5051)

    def test_thestatsapi_odds_and_closing_novig_parsing(self) -> None:
        sample_odds = {
            "match_id": "mt_838955483",
            "bookmakers": [
                {
                    "bookmaker": "Bet365",
                    "markets": {
                        "match_odds": {
                            "home": {"opening": "2.00", "last_seen": "2.05"},
                            "draw": {"opening": "3.40", "last_seen": "3.40"},
                            "away": {"opening": "3.70", "last_seen": "3.60"},
                        }
                    },
                },
                {
                    "bookmaker": "Pinnacle",
                    "markets": {
                        "match_odds": {
                            "home": {"opening": "2.120", "last_seen": "2.040"},
                            "draw": {"opening": "3.500", "last_seen": "3.550"},
                            "away": {"opening": "3.700", "last_seen": "3.850"},
                        },
                        "asian_handicap": {
                            "home": {
                                "-0.5": {"opening": "2.100", "last_seen": "2.020"},
                                "+0.0": {"opening": "1.520", "last_seen": "1.480"},
                            },
                            "away": {
                                "+0.5": {"opening": "1.830", "last_seen": "1.900"},
                                "+0.0": {"opening": "2.620", "last_seen": "2.740"},
                            },
                        },
                        "total_goals": {
                            "2.5": {
                                "over": {"opening": "1.880", "last_seen": "1.940"},
                                "under": {"opening": "2.020", "last_seen": "1.960"},
                            }
                        },
                    },
                },
            ],
        }
        best_bm, is_pin = a0.select_best_bookmaker(sample_odds["bookmakers"])
        self.assertTrue(is_pin)
        self.assertEqual(best_bm["bookmaker"], "Pinnacle")

        parsed = a0.extract_markets_from_bookmaker(best_bm, "Arsenal", "Chelsea")
        self.assertIn("1X2", parsed["markets"])
        self.assertIn("-0.5", parsed["markets"]["Asian Handicap"])
        self.assertIn("0", parsed["markets"]["Asian Handicap"])
        self.assertIn("2.5", parsed["markets"]["Over/Under"])
        # All qualifying selections must be >= 1.80
        self.assertTrue(all(s["odds"] >= 1.80 for s in parsed["qualifying_selections"]))

        # Verify closing No-Vig extraction for AH -0.5 Home
        close_odds, close_prob = a0._lookup_closing_novig_from_odds(
            {"home_team": "Arsenal", "away_team": "Chelsea", "market_type": "Asian Handicap", "side": "Home", "line": -0.5},
            sample_odds,
        )
        self.assertIsNotNone(close_odds)
        self.assertIsNotNone(close_prob)
        self.assertAlmostEqual(close_odds, 1.0 / close_prob, places=3)

    def test_thestatsapi_xg_extraction(self) -> None:
        team_xg = a0._summarize_team_xg(
            {
                "matches_played": 16,
                "position": 1,
                "points": 38,
                "form": "WWDWW",
                "goals_for": 34,
                "goals_against": 12,
                "expected_goals_for": 30.4,
                "expected_goals_against": 14.4,
                "xg_matches": 16,
            }
        )
        self.assertAlmostEqual(team_xg["xg_for_per_match"], 1.9, places=2)
        self.assertAlmostEqual(team_xg["xg_against_per_match"], 0.9, places=2)
        self.assertAlmostEqual(team_xg["xgd_per_match"], 1.0, places=2)

        match_xg = a0.extract_match_xg_from_stats(
            {
                "overview": {
                    "expected_goals": {"all": {"home": 2.15, "away": 0.84}},
                    "big_chances": {"all": {"home": 4, "away": 1}},
                    "total_shots": {"all": {"home": 18, "away": 7}},
                    "ball_possession": {"all": {"home": 61, "away": 39}},
                }
            }
        )
        self.assertEqual(match_xg["xg_home"], 2.15)
        self.assertEqual(match_xg["xg_away"], 0.84)

    def test_dst_safe_scan_window_and_noon_overlap(self) -> None:
        from datetime import timezone

        # Normal winter day (EET +02:00): 12:00 -> 12:30 next day (24.5 real UTC hours)
        s_win, e_win = a0.compute_scan_window("2026-12-19", overlap_minutes=30)
        self.assertEqual(s_win.isoformat(timespec="seconds"), "2026-12-19T12:00:00+02:00")
        self.assertEqual(e_win.isoformat(timespec="seconds"), "2026-12-20T12:30:00+02:00")
        self.assertAlmostEqual((e_win.astimezone(timezone.utc) - s_win.astimezone(timezone.utc)).total_seconds() / 3600.0, 24.5, places=4)

        # Spring forward DST (2026-03-28 -> 2026-03-29): clocks jump 03:00 -> 04:00 (23.5 real UTC hours, exact 12:30 wall clock)
        s_spr, e_spr = a0.compute_scan_window("2026-03-28", overlap_minutes=30)
        self.assertEqual(s_spr.isoformat(timespec="seconds"), "2026-03-28T12:00:00+02:00")
        self.assertEqual(e_spr.isoformat(timespec="seconds"), "2026-03-29T12:30:00+03:00")
        self.assertAlmostEqual((e_spr.astimezone(timezone.utc) - s_spr.astimezone(timezone.utc)).total_seconds() / 3600.0, 23.5, places=4)

        # Autumn fall-back DST (2026-10-24 -> 2026-10-25): clocks repeat 03:00 -> 04:00 (25.5 real UTC hours, exact 12:30 wall clock)
        s_aut, e_aut = a0.compute_scan_window("2026-10-24", overlap_minutes=30)
        self.assertEqual(s_aut.isoformat(timespec="seconds"), "2026-10-24T12:00:00+03:00")
        self.assertEqual(e_aut.isoformat(timespec="seconds"), "2026-10-25T12:30:00+02:00")
        self.assertAlmostEqual((e_aut.astimezone(timezone.utc) - s_aut.astimezone(timezone.utc)).total_seconds() / 3600.0, 25.5, places=4)

        # Seam fixture kicking off at 12:05 next day MUST be covered by Day 1's window (even after UTC conversion)
        seam_ko = a0.datetime.fromisoformat("2026-12-20T10:05:00+00:00").astimezone(a0.SOFIA_TZ)
        self.assertTrue(s_win <= seam_ko < e_win)
        # Fall-back 11:30 EET (09:30 UTC) next day MUST be inside Day 1's window
        aut_ko = a0.datetime.fromisoformat("2026-10-25T09:30:00+00:00").astimezone(a0.SOFIA_TZ)
        self.assertTrue(s_aut <= aut_ko < e_aut)

    def test_cloud_runner_prescreen_full_window(self) -> None:
        import vigzero_cloud_runner as cr

        slate = {
            "fixtures": [
                {
                    "fixture_id": "mt_late_au",
                    "kickoff_eet": "2026-12-21T10:00:00+02:00",
                    "home_team": "Home AU",
                    "away_team": "Away AU",
                    "league": "A-League Men",
                    "is_pinnacle": True,
                    "min_ev_required_pct": 2.0,
                    "xg_context": {
                        "home_season": {"xg_matches": 10, "xg_for_per_match": 1.8, "xg_against_per_match": 1.1},
                        "away_season": {"xg_matches": 10, "xg_for_per_match": 1.0, "xg_against_per_match": 1.7},
                    },
                    "qualifying_selections": [
                        {
                            "market_key": "1X2|Home",
                            "market_type": "1X2",
                            "side": "Home",
                            "line": None,
                            "selection": "Home AU (1X2)",
                            "odds": 2.15,
                            "novig_prob": 0.47,
                            "novig_odds": 2.1277,
                            "line_movement": {"implied_prob_shift_pct": 1.5},
                        }
                    ],
                }
            ]
        }
        res = cr.prescreen_slate(slate, make_clean_ledger(), max_shortlist=10)
        self.assertEqual(res["total_screened"], 1)
        self.assertEqual(res["shortlisted"], 1)
        self.assertEqual(res["items"][0]["fixture"]["fixture_id"], "mt_late_au")

    def test_prescreen_blocks_uncalibrated_longshots_and_prioritizes_sharp_edges(self) -> None:
        import vigzero_cloud_runner as cr

        slate = {
            "fixtures": [
                # Extreme Poisson longshot (22.00) with ZERO steam -> MUST NOT crowd out or even qualify
                {
                    "fixture_id": "mt_fake_longshot",
                    "kickoff_eet": "2026-12-21T14:00:00+02:00",
                    "home_team": "Giant FC",
                    "away_team": "Minnow FC",
                    "league": "Eredivisie",
                    "is_pinnacle": True,
                    "min_ev_required_pct": 2.0,
                    "xg_context": {
                        "home_season": {"xg_matches": 14, "xg_for_per_match": 2.1, "xg_against_per_match": 1.1},
                        "away_season": {"xg_matches": 14, "xg_for_per_match": 1.0, "xg_against_per_match": 1.6},
                    },
                    "qualifying_selections": [
                        {
                            "market_key": "1X2|Away",
                            "market_type": "1X2",
                            "side": "Away",
                            "line": None,
                            "selection": "Minnow FC (1X2)",
                            "odds": 22.00,
                            "novig_prob": 0.045,
                            "novig_odds": 22.22,
                            "line_movement": {"implied_prob_shift_pct": 0.0},
                        }
                    ],
                },
                # Small-sample (<10 matches) moderate underdog (3.90)
                {
                    "fixture_id": "mt_small_sample",
                    "kickoff_eet": "2026-12-21T15:00:00+02:00",
                    "home_team": "Early Season A",
                    "away_team": "Early Season B",
                    "league": "A-League Men",
                    "is_pinnacle": True,
                    "min_ev_required_pct": 2.0,
                    "xg_context": {
                        "home_season": {"xg_matches": 6, "xg_for_per_match": 1.2, "xg_against_per_match": 1.6},
                        "away_season": {"xg_matches": 6, "xg_for_per_match": 1.5, "xg_against_per_match": 1.2},
                    },
                    "qualifying_selections": [
                        {
                            "market_key": "1X2|Away",
                            "market_type": "1X2",
                            "side": "Away",
                            "line": None,
                            "selection": "Early Season B (1X2)",
                            "odds": 3.90,
                            "novig_prob": 0.255,
                            "novig_odds": 3.92,
                            "line_movement": {"implied_prob_shift_pct": 0.2},
                        }
                    ],
                },
                # Genuine mature-sample (>=10 matches) sharp core value pick @ 2.05
                {
                    "fixture_id": "mt_sharp_core",
                    "kickoff_eet": "2026-12-21T18:00:00+02:00",
                    "home_team": "Sharp Home",
                    "away_team": "Sharp Away",
                    "league": "La Liga",
                    "is_pinnacle": True,
                    "min_ev_required_pct": 2.0,
                    "xg_context": {
                        "home_season": {"xg_matches": 16, "xg_for_per_match": 1.85, "xg_against_per_match": 0.95},
                        "away_season": {"xg_matches": 16, "xg_for_per_match": 1.00, "xg_against_per_match": 1.55},
                    },
                    "qualifying_selections": [
                        {
                            "market_key": "AH|Home|-0.25",
                            "market_type": "Asian Handicap",
                            "side": "Home",
                            "line": -0.25,
                            "selection": "Sharp Home -0.25 AH",
                            "odds": 2.05,
                            "novig_prob": 0.495,
                            "novig_odds": 2.02,
                            "line_movement": {"implied_prob_shift_pct": 0.8},
                        }
                    ],
                },
            ]
        }

        res = cr.prescreen_slate(slate, make_clean_ledger(), max_shortlist=24)
        ids = [it["fixture"]["fixture_id"] for it in res["items"]]
        self.assertNotIn("mt_fake_longshot", ids)
        self.assertGreaterEqual(len(ids), 1)
        self.assertEqual(ids[0], "mt_sharp_core")

        # Verify _prioritize_selections_for_agent2 always keeps best_market_key at index 0 even past 18 items
        many_sels = [
            {"market_key": f"1X2|Long{i}", "odds": 6.50 + i * 0.2}
            for i in range(22)
        ] + [{"market_key": "OU|Under|2.5", "odds": 2.02}]
        ordered = cr._prioritize_selections_for_agent2(many_sels, best_market_key="OU|Under|2.5", limit=18)
        self.assertEqual(len(ordered), 18)
        self.assertEqual(ordered[0]["market_key"], "OU|Under|2.5")


class TestQuantRiskAndAuditEngine(unittest.TestCase):
    def test_guardrails_singles_odds_ev_correlation_and_kelly(self) -> None:
        ledger = make_clean_ledger()
        rules = make_clean_rules()
        proposals = [
            # Valid Pinnacle single (+5.0% EV, odds 2.10, fair 0.50 -> f*=0.04545, 0.25x=1.136%)
            {
                "fixture_id": "mt_1001",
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
                "line": -0.25,
                "selection": "Arsenal -0.25 AH",
                "odds": 2.10,
                "pinnacle_novig_prob": 0.476,
                "fair_prob": 0.50,
            },
            # Same fixture_id -> MUST be rejected by 1-bet-per-match correlation rule
            {
                "fixture_id": "mt_1001",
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
        self.assertEqual(fids, {"mt_1001", "1006"})
        bet_1006 = next(b for b in approved if b["fixture_id"] == "1006")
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
        self.assertEqual(rules_doc["current_version"], "vigzero_v2.1")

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
        self.assertEqual(rules_doc["current_version"], "vigzero_v2.2")
        self.assertIn("Volatile League", rules_doc["active_rules"]["blacklisted_leagues"])

    def test_cloud_runner_stage0_settlement_continues_to_stage1(self) -> None:
        import tempfile
        from unittest import mock
        import vigzero_cloud_runner as cr

        ledger = make_clean_ledger()
        ledger["bets"].append(
            {
                "id": "VZ-SETTLE-1",
                "fixture_id": "mt_settle_1",
                "date_eet": "2026-12-20",
                "league": "Premier League",
                "market_type": "1X2",
                "side": "Home",
                "line": None,
                "selection": "Home FC (1X2)",
                "odds": 2.10,
                "fair_prob": 0.50,
                "ev_pct": 5.0,
                "stake_units": 1.0,
                "status": "PENDING",
            }
        )
        rules_doc = make_clean_rules()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_ledger = Path(tmpdir) / "betting_ledger.json"
            tmp_rules = Path(tmpdir) / "rules_changelog.json"
            eng.save_json(tmp_ledger, ledger)
            eng.save_json(tmp_rules, rules_doc)

            scan_called = {"count": 0}

            def _fake_settle():
                return {
                    "ready_to_settle": [
                        {
                            "bet_id": "VZ-SETTLE-1",
                            "home_goals_90": 2,
                            "away_goals_90": 0,
                            "final_score": "2-0",
                            "closing_novig_odds": 2.02,
                            "closing_novig_prob": 0.495,
                        }
                    ]
                }

            def _fake_scan(**kwargs):
                scan_called["count"] += 1
                return {"fixtures": [], "stats": {"qualifying_fixtures": 0, "pinnacle_priced_fixtures": 0, "xg_enriched_fixtures": 0}}

            with mock.patch.object(cr, "LEDGER_PATH", tmp_ledger), \
                 mock.patch.object(cr, "CHANGELOG_PATH", tmp_rules), \
                 mock.patch.object(cr.a0, "run_settlement_fetch", side_effect=_fake_settle), \
                 mock.patch.object(cr.a0, "run_slate_scan", side_effect=_fake_scan):
                rc = cr.run_cloud_pass(mode="early", date_str="2026-12-21")

            self.assertEqual(rc, 0)
            self.assertEqual(scan_called["count"], 1, "Stage 1 scan MUST execute after Stage 0 settlement grades bets")
            updated_ledger = eng.load_json(tmp_ledger)
            self.assertEqual(updated_ledger["bets"][0]["status"], "WON")
            self.assertGreater(updated_ledger["bankroll"]["current"], 100.0)

    def test_non_xg_fallback_and_standard_vs_optional_tiers(self) -> None:
        import vigzero_cloud_runner as cr

        # 1. Verify NON_XG fixture qualifies in prescreen_slate via season goals/match fallback (even with 0 steam)
        non_xg_fx = {
            "fixture_id": "mt_non_xg_ke",
            "kickoff_eet": "2026-12-21T16:00:00+02:00",
            "home_team": "Gor Mahia",
            "away_team": "Tusker FC",
            "league": "Kenyan Premier League",
            "is_pinnacle": True,
            "xg_available": False,
            "data_tier": "NON_XG",
            "min_ev_required_pct": 2.0,
            "xg_context": {
                "xg_available": False,
                "data_tier": "NON_XG",
                "home_season": {"matches_played": 14, "goals_for": 26, "goals_against": 10, "goals_for_per_match": 1.857, "goals_against_per_match": 0.714},
                "away_season": {"matches_played": 14, "goals_for": 11, "goals_against": 24, "goals_for_per_match": 0.786, "goals_against_per_match": 1.714},
            },
            "qualifying_selections": [
                {
                    "market_key": "1X2::Home",
                    "market_type": "1X2",
                    "side": "Home",
                    "line": None,
                    "selection": "Gor Mahia (1X2)",
                    "odds": 2.10,
                    "novig_prob": 0.48,
                    "novig_odds": 2.0833,
                    "line_movement": {"implied_prob_shift_pct": 0.0},
                }
            ],
        }
        screen = cr.prescreen_slate({"fixtures": [non_xg_fx]}, make_clean_ledger(), max_shortlist=24)
        self.assertEqual(screen["shortlisted"], 1)
        self.assertEqual(screen["items"][0]["data_tier"], "NON_XG")
        self.assertIsNotNone(screen["items"][0]["lambdas"])

        # 2. Verify STANDARD bets always >= 1.00u, while OPTIONAL (NO-xG, longshot, Wave 2) are always < 1.00u & flagged
        ledger = make_clean_ledger()
        rules = make_clean_rules()
        proposals = [
            # Normal mature xG sharp pick whose raw Quarter Kelly (~0.625%) is < 1.00u -> MUST floor to 1.00u STANDARD
            {
                "fixture_id": "mt_std_1",
                "date_eet": "2026-12-21",
                "home_team": "Trabzonspor",
                "away_team": "Kocaelispor",
                "league": "Trendyol Süper Lig",
                "liquidity_tier": "sharp",
                "data_tier": "XG",
                "xg_available": True,
                "shortlist_wave": 1,
                "xg_sample_matches": {"home": 16, "away": 16, "min_matches": 16},
                "market_type": "Asian Handicap",
                "side": "Away",
                "line": 1.0,
                "selection": "Kocaelispor +1.0 AH",
                "odds": 2.00,
                "pinnacle_novig_prob": 0.50,
                "fair_prob": 0.513,  # +2.6% EV -> raw 0.25x Kelly = 0.65% (< 1.00u) -> STANDARD floor = 1.00u
            },
            # NON_XG pick -> MUST be flagged OPTIONAL + NO_XG_DATA and sized strictly < 1.00u
            {
                "fixture_id": "mt_non_xg_ke",
                "date_eet": "2026-12-21",
                "home_team": "Gor Mahia",
                "away_team": "Tusker FC",
                "league": "Kenyan Premier League",
                "liquidity_tier": "sharp",
                "data_tier": "NON_XG",
                "xg_available": False,
                "shortlist_wave": 1,
                "xg_sample_matches": {"home": 14, "away": 14, "min_matches": 14},
                "market_type": "1X2",
                "side": "Home",
                "line": None,
                "selection": "Gor Mahia (1X2)",
                "odds": 2.10,
                "pinnacle_novig_prob": 0.48,
                "fair_prob": 0.54,  # strong EV -> raw Kelly > 1.00u, MUST cap < 1.00u (0.95u) as OPTIONAL
            },
            # Wave 2 expanded shortlist pick -> MUST be flagged OPTIONAL + EXPANDED_SHORTLIST_WAVE2 and sized < 1.00u
            {
                "fixture_id": "mt_wave2_pick",
                "date_eet": "2026-12-21",
                "home_team": "Team W2A",
                "away_team": "Team W2B",
                "league": "LaLiga 2",
                "liquidity_tier": "sharp",
                "data_tier": "XG",
                "xg_available": True,
                "shortlist_wave": 2,
                "xg_sample_matches": {"home": 18, "away": 18, "min_matches": 18},
                "market_type": "Over/Under",
                "side": "Under",
                "line": 2.5,
                "selection": "Under 2.5 Goals",
                "odds": 2.00,
                "pinnacle_novig_prob": 0.50,
                "fair_prob": 0.535,
            },
        ]
        approved, rejected = eng.evaluate_and_size_slate(proposals, ledger, rules, pass_mode="final")
        self.assertEqual(len(approved), 3)
        by_fid = {b["fixture_id"]: b for b in approved}

        std_b = by_fid["mt_std_1"]
        self.assertEqual(std_b["risk_tier"], "STANDARD")
        self.assertFalse(std_b["is_optional"])
        self.assertGreaterEqual(std_b["stake_units"], 1.00)

        nonxg_b = by_fid["mt_non_xg_ke"]
        self.assertEqual(nonxg_b["data_tier"], "NON_XG")
        self.assertEqual(nonxg_b["risk_tier"], "OPTIONAL")
        self.assertTrue(nonxg_b["is_optional"])
        self.assertIn("NO_XG_DATA", nonxg_b["optional_reasons"])
        self.assertLess(nonxg_b["stake_units"], 1.00)
        self.assertGreaterEqual(nonxg_b["stake_units"], 0.50)

        w2_b = by_fid["mt_wave2_pick"]
        self.assertEqual(w2_b["risk_tier"], "OPTIONAL")
        self.assertTrue(w2_b["is_optional"])
        self.assertIn("EXPANDED_SHORTLIST_WAVE2", w2_b["optional_reasons"])
        self.assertLess(w2_b["stake_units"], 1.00)

        # 3. Verify OPTIONAL_FALLBACK_SLATE (+1.0% EV) is rejected in core mode, approved at 0.50-0.75u in fallback mode
        fb_prop = [
            {
                "fixture_id": "mt_fb_1",
                "date_eet": "2026-12-21",
                "home_team": "Chelsea",
                "away_team": "Aston Villa",
                "league": "Premier League",
                "liquidity_tier": "sharp",
                "data_tier": "XG",
                "xg_available": True,
                "is_optional_fallback": True,
                "market_type": "Over/Under",
                "side": "Over",
                "line": 2.5,
                "selection": "Over 2.5 Goals",
                "odds": 2.00,
                "pinnacle_novig_prob": 0.50,
                "fair_prob": 0.505,  # +1.0% EV (< +2.0% core floor, >= +0.5% fallback floor)
            }
        ]
        app_core, rej_core = eng.evaluate_and_size_slate(fb_prop, make_clean_ledger(), rules, pass_mode="final", allow_optional_fallback=False)
        self.assertEqual(len(app_core), 0)
        self.assertEqual(len(rej_core), 1)

        app_fb, rej_fb = eng.evaluate_and_size_slate(fb_prop, make_clean_ledger(), rules, pass_mode="final", allow_optional_fallback=True)
        self.assertEqual(len(app_fb), 1)
        self.assertEqual(app_fb[0]["risk_tier"], "OPTIONAL")
        self.assertIn("OPTIONAL_FALLBACK_SLATE", app_fb[0]["optional_reasons"])
        self.assertGreaterEqual(app_fb[0]["stake_units"], 0.50)
        self.assertLessEqual(app_fb[0]["stake_units"], 0.75)

    def test_provisional_never_dropped_preserves_earliest_odds_and_logs_clv(self) -> None:
        import vigzero_cloud_runner as cr

        ledger = make_clean_ledger()
        ledger["bets"].append(
            {
                "id": "VZ-20261221-mt_895249097",
                "fixture_id": "mt_895249097",
                "kickoff_eet": "2026-12-21T19:00:00+02:00",
                "date_eet": "2026-12-21",
                "home_team": "Trabzonspor",
                "away_team": "Kocaelispor",
                "league": "Trendyol Süper Lig",
                "market_key": "AH::Away::1.0",
                "market_type": "Asian Handicap",
                "side": "Away",
                "line": 1.0,
                "selection": "Kocaelispor +1 AH",
                "odds": 1.99,
                "pinnacle_novig_prob": 0.4903,
                "pinnacle_novig_odds": 2.0395,
                "fair_prob": 0.52,
                "ev_pct": 3.48,
                "stake_units": 1.0,
                "stake_pct": 1.0,
                "status": "PROVISIONAL",
                "created_eet": "2026-12-21T12:05:00+02:00",
                "agent_notes": {"agent3_risk": {"steam_check": "PASS — Baseline 12:00"}},
            }
        )
        # At 18:00, sharp steam pushed Kocaelispor +1 AH down to 1.78 (< 1.80, so absent from qualifying_selections, present in full markets)
        slate_1800 = {
            "fixtures": [
                {
                    "fixture_id": "mt_895249097",
                    "qualifying_selections": [],
                    "markets": {
                        "Asian Handicap": {
                            "-1": {
                                "home_line": -1.0,
                                "away_line": 1.0,
                                "odds": {"Home": 2.13, "Away": 1.78},
                                "novig_probs": {"Home": 0.4543, "Away": 0.5457},
                            }
                        }
                    },
                }
            ]
        }

        rec = cr.reconcile_provisional_bets_on_final_pass(
            ledger,
            slate_1800,
            approved_fids=set(),
            rejected_proposals=[
                {"fixture_id": "mt_895249097", "market_key": "AH::Away::1.0", "rejection_reasons": ["ODDS_BELOW_1_80"]}
            ],
        )
        self.assertEqual(rec["promoted"], 1)
        self.assertEqual(rec["dropped"], 0)
        b = ledger["bets"][0]
        self.assertEqual(b["status"], "PENDING")
        # Earliest 12:00 odds preserved for all stats
        self.assertAlmostEqual(b["odds"], 1.99, places=4)
        self.assertAlmostEqual(b["earliest_odds"], 1.99, places=4)
        # 18:00 steam/EV/CLV deltas recorded cleanly
        upd = b["latest_market_update"]
        self.assertAlmostEqual(upd["final_1800_odds"], 1.78, places=4)
        self.assertEqual(upd["status_note"], "STEAM_CONFIRMED_BELOW_180")
        self.assertGreater(upd["interim_clv_pct"], 7.0)
        self.assertIn("18:00 Update [STEAM_CONFIRMED_BELOW_180]", b["agent_notes"]["agent3_risk"]["steam_check"])

        # Case 2: Heavy sharp steam AGAINST (shift <= -2.5%, no public news) -> DROPPED from slate
        ledger_adv = make_clean_ledger()
        ledger_adv["bets"].append(
            {
                "id": "VZ-ADV-HEAVY",
                "fixture_id": "mt_adv_heavy",
                "home_team": "Team A",
                "away_team": "Team B",
                "league": "Test League",
                "market_key": "1X2::Home",
                "market_type": "1X2",
                "side": "Home",
                "selection": "Team A Win",
                "odds": 2.00,
                "pinnacle_novig_prob": 0.49,
                "fair_prob": 0.52,
                "status": "PROVISIONAL",
                "agent_notes": {"agent3_risk": {"steam_check": "PASS"}},
            }
        )
        # Case 3: Moderate drift AGAINST (-1.2%..-2.5%) + explicit 18:00 Agent 3 veto -> DROPPED
        ledger_adv["bets"].append(
            {
                "id": "VZ-ADV-VETO",
                "fixture_id": "mt_adv_veto",
                "home_team": "Team C",
                "away_team": "Team D",
                "league": "Test League",
                "market_key": "1X2::Home",
                "market_type": "1X2",
                "side": "Home",
                "selection": "Team C Win",
                "odds": 2.00,
                "pinnacle_novig_prob": 0.49,
                "fair_prob": 0.52,
                "status": "PROVISIONAL",
                "agent_notes": {"agent3_risk": {"steam_check": "PASS"}},
            }
        )
        # Case 4: Moderate drift AGAINST (-1.2%..-2.5%) WITHOUT any 18:00 veto -> KEPT & promoted
        ledger_adv["bets"].append(
            {
                "id": "VZ-ADV-KEEP",
                "fixture_id": "mt_adv_keep",
                "home_team": "Team E",
                "away_team": "Team F",
                "league": "Test League",
                "market_key": "1X2::Home",
                "market_type": "1X2",
                "side": "Home",
                "selection": "Team E Win",
                "odds": 2.00,
                "pinnacle_novig_prob": 0.49,
                "fair_prob": 0.52,
                "status": "PROVISIONAL",
                "agent_notes": {"agent3_risk": {"steam_check": "PASS"}},
            }
        )
        slate_adv = {
            "fixtures": [
                {
                    "fixture_id": "mt_adv_heavy",
                    "qualifying_selections": [
                        {"market_key": "1X2::Home", "odds": 2.35, "novig_odds": 2.40, "novig_prob": 0.4167}
                    ],
                },
                {
                    "fixture_id": "mt_adv_veto",
                    "qualifying_selections": [
                        {"market_key": "1X2::Home", "odds": 2.12, "novig_odds": 2.16, "novig_prob": 0.472}
                    ],
                },
                {
                    "fixture_id": "mt_adv_keep",
                    "qualifying_selections": [
                        {"market_key": "1X2::Home", "odds": 2.12, "novig_odds": 2.16, "novig_prob": 0.472}
                    ],
                },
            ]
        }
        rec_adv = cr.reconcile_provisional_bets_on_final_pass(
            ledger_adv,
            slate_adv,
            approved_fids=set(),
            rejected_proposals=[
                {
                    "fixture_id": "mt_adv_veto",
                    "market_key": "1X2::Home",
                    "rejection_reasons": ["AGENT3_VETO: Key striker ruled out in confirmed XI"],
                }
            ],
        )
        self.assertEqual(rec_adv["dropped"], 2)
        self.assertEqual(rec_adv["promoted"], 1)
        remaining_ids = [x["id"] for x in ledger_adv["bets"]]
        self.assertEqual(remaining_ids, ["VZ-ADV-KEEP"])
        self.assertEqual(ledger_adv["bets"][0]["status"], "PENDING")
        self.assertEqual(ledger_adv["bets"][0]["latest_market_update"]["status_note"], "REVERSE_DRIFT_NOTED")

        # Also verify commit_approved_bets preserves earliest 12:00 odds when re-confirming a PROVISIONAL pick
        ledger2 = make_clean_ledger()
        ledger2["bets"].append(copy.deepcopy(ledger["bets"][0]))
        ledger2["bets"][0]["status"] = "PROVISIONAL"
        incoming_1800 = copy.deepcopy(ledger2["bets"][0])
        incoming_1800["status"] = "PENDING"
        incoming_1800["odds"] = 1.90
        incoming_1800["pinnacle_novig_odds"] = 1.94
        incoming_1800["ev_pct"] = 1.8
        eng.commit_approved_bets(ledger2, [incoming_1800])
        b2 = ledger2["bets"][0]
        self.assertEqual(b2["status"], "PENDING")
        self.assertAlmostEqual(b2["odds"], 1.99, places=4)
        self.assertAlmostEqual(b2["latest_market_update"]["final_1800_odds"], 1.90, places=4)
        self.assertGreater(b2["latest_market_update"]["interim_clv_pct"], 2.0)

    def test_optional_picks_excluded_from_official_stats_and_tracked_separately(self) -> None:
        ledger = make_clean_ledger()
        rules_doc = make_clean_rules()

        # 20 OPTIONAL bets with negative CLV -> MUST NOT change official bankroll or official core rules,
        # MUST populate optional_stats and trigger separate OPTIONAL_SELF_IMPROVEMENT
        settlements = []
        for i in range(20):
            bid = f"VZ-OPT-{i}"
            ledger["bets"].append(
                {
                    "id": bid,
                    "fixture_id": f"mt_opt_{i}",
                    "date_eet": "2026-12-21",
                    "league": "Optional Test League",
                    "market_type": "1X2",
                    "side": "Home",
                    "line": None,
                    "selection": "Home (1X2)",
                    "odds": 2.10,
                    "fair_prob": 0.50,
                    "ev_pct": 5.0,
                    "stake_units": 0.75,
                    "risk_tier": "OPTIONAL",
                    "is_optional": True,
                    "optional_reasons": ["OPTIONAL_FALLBACK_SLATE", "NO_XG_DATA"],
                    "status": "PENDING",
                }
            )
            settlements.append(
                {
                    "bet_id": bid,
                    "home_goals_90": 0,
                    "away_goals_90": 1,
                    "closing_novig_odds": 2.16,  # negative CLV (-2.78%)
                }
            )

        rep = eng.run_agent4_audit(ledger, rules_doc, settlements)
        # Official bankroll & official core stats MUST remain 100% untouched!
        self.assertAlmostEqual(ledger["bankroll"]["current"], 100.0, places=4)
        self.assertEqual(rep["total_settled_non_void"], 0)
        self.assertEqual(len(rep["rule_changes"]), 0)
        self.assertEqual(rules_doc["current_version"], "vigzero_v2.1")
        self.assertNotIn("Optional Test League", rules_doc["active_rules"]["blacklisted_leagues"])

        # Separate optional track MUST record all 20 bets & self-improve optional_rules
        opt = ledger["optional_stats"]
        self.assertEqual(opt["settled_non_void"], 20)
        self.assertEqual(opt["losses"], 20)
        self.assertAlmostEqual(opt["pnl_units"], -15.0, places=2)
        self.assertIn("OPTIONAL_FALLBACK_SLATE", opt["by_reason"])
        self.assertIn("NO_XG_DATA", opt["by_reason"])
        self.assertGreater(len(rep["optional_rule_changes"]), 0)
        self.assertGreater(rules_doc["active_rules"]["optional_rules"]["min_ev_pct_fallback"], 0.0)
        self.assertIn("Optional Test League", rules_doc["active_rules"]["optional_rules"]["blacklisted_optional_leagues"])

    def test_gemini_circuit_breaker_demotes_timed_out_models(self) -> None:
        import vigzero_cloud_runner as cr

        orig_catalog = cr._DISCOVERED_CATALOG_CACHE
        orig_working = dict(cr._WORKING_MODEL_BY_ROLE)
        orig_cooldown = dict(cr._MODEL_COOLDOWN_UNTIL)
        orig_quota = set(cr._QUOTA_BLOCKED_MODELS)
        orig_dead = set(cr._DEAD_MODELS)
        try:
            cr._DISCOVERED_CATALOG_CACHE = [
                "gemini-helium",
                "gemini-4-helium",
                "gemini-3.5-flash-lite",
            ]
            cr._WORKING_MODEL_BY_ROLE.clear()
            cr._MODEL_COOLDOWN_UNTIL.clear()
            cr._QUOTA_BLOCKED_MODELS.clear()
            cr._DEAD_MODELS.clear()

            # Initially helium is prioritized ahead of flash-lite
            before = cr.discover_gemini_models("fake-key", role="reasoning")
            self.assertEqual(before[0], "gemini-helium")

            # After circuit-breaker cooldown, hung models drop behind healthy models
            cr._mark_model_unhealthy("gemini-helium", "reasoning", "timed out x2", cooldown_sec=600.0)
            cr._mark_model_unhealthy("gemini-4-helium", "reasoning", "HTTP 503 x2", cooldown_sec=600.0)
            after = cr.discover_gemini_models("fake-key", role="reasoning")
            self.assertEqual(after[0], "gemini-3.5-flash-lite")
            self.assertEqual(after[-2:], ["gemini-helium", "gemini-4-helium"])
        finally:
            cr._DISCOVERED_CATALOG_CACHE = orig_catalog
            cr._WORKING_MODEL_BY_ROLE.clear()
            cr._WORKING_MODEL_BY_ROLE.update(orig_working)
            cr._MODEL_COOLDOWN_UNTIL.clear()
            cr._MODEL_COOLDOWN_UNTIL.update(orig_cooldown)
            cr._QUOTA_BLOCKED_MODELS.clear()
            cr._QUOTA_BLOCKED_MODELS.update(orig_quota)
            cr._DEAD_MODELS.clear()
            cr._DEAD_MODELS.update(orig_dead)

    def test_vigzero_v2_handicap_bans_and_sharp_fair_price_optional_tier(self) -> None:
        ledger = make_clean_ledger()
        rules_doc = make_clean_rules()
        rules_doc["current_version"] = "vigzero_v2.0"
        rules_doc["active_rules"]["handicap_guardrails"] = {
            "ban_minus_half_ah": True,
            "ban_steep_favorite_ah_at_or_below": -1.25,
            "steep_ah_override_min_steam_pct": 1.5,
        }
        rules_doc["active_rules"]["optional_rules"] = {
            "min_ev_pct_fallback": 0.0,
            "min_ev_pct_fair_price": 0.0,
            "require_sharp_liquidity_for_fallback": True,
            "max_stake_units": 0.95,
            "fallback_max_stake_units": 0.85,
            "fair_price_max_stake_units": 0.85,
            "blacklisted_optional_leagues": [],
        }

        proposals = [
            # 1. Naked -0.5 AH -> MUST BE BANNED
            {
                "fixture_id": "v2_f1",
                "home_team": "Fav A",
                "away_team": "Dog B",
                "league": "Premier League",
                "liquidity_tier": "sharp",
                "market_type": "Asian Handicap",
                "side": "Home",
                "line": -0.5,
                "selection": "Fav A -0.5 AH",
                "odds": 1.95,
                "pinnacle_novig_prob": 0.50,
                "fair_prob": 0.54,
                "agent3_review": {"verdict": "APPROVE"},
            },
            # 2. Steep -1.25 AH WITHOUT strong supportive steam -> MUST BE BANNED
            {
                "fixture_id": "v2_f2",
                "home_team": "Liverpool",
                "away_team": "Hull City",
                "league": "Premier League",
                "liquidity_tier": "sharp",
                "market_type": "Asian Handicap",
                "side": "Home",
                "line": -1.25,
                "selection": "Liverpool -1.25 AH",
                "odds": 2.03,
                "pinnacle_novig_prob": 0.49,
                "fair_prob": 0.52,
                "line_movement": {"implied_prob_shift_pct": 0.2},
                "agent3_review": {"verdict": "APPROVE"},
            },
            # 3. Draw-protected +1.25 AH underdog cushion -> MUST PASS as STANDARD (>= 1.00 u)
            {
                "fixture_id": "v2_f3",
                "home_team": "Hull City",
                "away_team": "Liverpool",
                "league": "Premier League",
                "liquidity_tier": "sharp",
                "market_type": "Asian Handicap",
                "side": "Home",
                "line": 1.25,
                "selection": "Hull City +1.25 AH",
                "odds": 1.92,
                "pinnacle_novig_prob": 0.51,
                "fair_prob": 0.545,
                "agent3_review": {"verdict": "APPROVE"},
            },
        ]
        approved, rejected = eng.evaluate_and_size_slate(proposals, ledger, rules_doc, pass_mode="early")
        self.assertEqual(len(approved), 1)
        self.assertEqual(approved[0]["fixture_id"], "v2_f3")
        self.assertEqual(approved[0]["risk_tier"], "STANDARD")
        self.assertGreaterEqual(approved[0]["stake_units"], 1.0)
        rej_by_fid = {r["fixture_id"]: r["reasons"] for r in rejected}
        self.assertTrue(any("BANNED_MINUS_HALF_AH" in x for x in rej_by_fid["v2_f1"]))
        self.assertTrue(any("BANNED_STEEP_FAVORITE_AH" in x for x in rej_by_fid["v2_f2"]))

        # Fair-Price Optional tier: MUST block low_liquidity & reverse steam, MUST approve sharp draw-protected EV>=0.0%
        fp_props = [
            {
                "fixture_id": "fp_thin",
                "home_team": "Bali",
                "away_team": "Persebaya",
                "league": "Indonesia Liga 1",
                "liquidity_tier": "low_liquidity",
                "market_type": "Asian Handicap",
                "side": "Away",
                "line": 0.25,
                "selection": "Persebaya +0.25 AH",
                "odds": 2.10,
                "pinnacle_novig_prob": 0.48,
                "fair_prob": 0.49,
                "is_optional_fallback": True,
                "optional_tier_tag": "HIGH_CONFIDENCE_FAIR_PRICE",
                "agent3_review": {"verdict": "APPROVE"},
            },
            {
                "fixture_id": "fp_rev",
                "home_team": "Chelsea",
                "away_team": "Coventry",
                "league": "Premier League",
                "liquidity_tier": "sharp",
                "market_type": "Asian Handicap",
                "side": "Away",
                "line": 1.0,
                "selection": "Coventry +1.0 AH",
                "odds": 1.88,
                "pinnacle_novig_prob": 0.53,
                "fair_prob": 0.54,
                "line_movement": {"implied_prob_shift_pct": -1.5},
                "is_optional_fallback": True,
                "optional_tier_tag": "HIGH_CONFIDENCE_FAIR_PRICE",
                "agent3_review": {"verdict": "APPROVE"},
            },
            {
                "fixture_id": "fp_ok",
                "home_team": "Anderlecht",
                "away_team": "Sint-Truiden",
                "league": "Belgian Pro League",
                "liquidity_tier": "sharp",
                "market_type": "Asian Handicap",
                "side": "Home",
                "line": -0.75,
                "selection": "Anderlecht -0.75 AH",
                "odds": 1.88,
                "pinnacle_novig_prob": 0.532,
                "fair_prob": 0.535,  # ~+0.58% EV (Fair Price)
                "line_movement": {"implied_prob_shift_pct": 0.3},
                "is_optional_fallback": True,
                "optional_tier_tag": "HIGH_CONFIDENCE_FAIR_PRICE",
                "agent3_review": {"verdict": "APPROVE"},
            },
        ]
        app_fp, rej_fp = eng.evaluate_and_size_slate(
            fp_props, ledger, rules_doc, pass_mode="early", allow_optional_fallback=True
        )
        self.assertEqual(len(app_fp), 1)
        self.assertEqual(app_fp[0]["fixture_id"], "fp_ok")
        self.assertEqual(app_fp[0]["risk_tier"], "OPTIONAL")
        self.assertIn("HIGH_CONFIDENCE_FAIR_PRICE", app_fp[0]["optional_reasons"])
        self.assertGreaterEqual(app_fp[0]["stake_units"], 0.50)
        self.assertLessEqual(app_fp[0]["stake_units"], 0.85)
        rej_fp_map = {r["fixture_id"]: r["reasons"] for r in rej_fp}
        self.assertTrue(any("REQUIRES_SHARP_LIQUIDITY" in x for x in rej_fp_map["fp_thin"]))
        self.assertTrue(any("REVERSE_STEAM" in x for x in rej_fp_map["fp_rev"]))

    def test_vigzero_v21_rich_news_gate_kelly_cap_and_rss_cleanup(self) -> None:
        import vigzero_cloud_runner as cr

        self.assertEqual(cr._clean_team_query_name("Burgos Club de Fútbol"), "Burgos")
        self.assertEqual(cr._clean_team_query_name("KRC Genk"), "Genk")
        self.assertEqual(cr._clean_team_query_name("Lommel SK"), "Lommel")
        self.assertEqual(cr._clean_team_query_name("Bali United FC"), "Bali United")

        ledger = make_clean_ledger()
        rules_doc = make_clean_rules()
        proposals = [
            # 1. THIN NEWS on low_liquidity without strong steam -> MUST BE BLOCKED
            {
                "fixture_id": "v21_thin_low",
                "home_team": "Wadi Degla",
                "away_team": "Asyut Petroleum",
                "league": "Egyptian Premier League",
                "liquidity_tier": "low_liquidity",
                "market_type": "Asian Handicap",
                "side": "Away",
                "line": 0.25,
                "selection": "Asyut +0.25 AH",
                "odds": 2.90,
                "pinnacle_novig_prob": 0.32,
                "fair_prob": 0.37,
                "line_movement": {"implied_prob_shift_pct": 0.4},
                "agent1_context": {"team_news": "Thin public reporting; headlines contain no injury news."},
                "agent3_review": {"verdict": "APPROVE"},
            },
            # 2. THIN NEWS on sharp league without strong steam -> MUST BE DEMOTED TO OPTIONAL <= 0.75u
            {
                "fixture_id": "v21_thin_sharp",
                "home_team": "Hull City",
                "away_team": "Leeds United",
                "league": "Premier League",
                "liquidity_tier": "sharp",
                "market_type": "Asian Handicap",
                "side": "Home",
                "line": 0.25,
                "selection": "Hull City +0.25 AH",
                "odds": 2.57,
                "pinnacle_novig_prob": 0.375,
                "fair_prob": 0.443,
                "line_movement": {"implied_prob_shift_pct": 0.1},
                "agent1_context": {"team_news": "Thin public reporting"},
                "agent3_review": {"verdict": "APPROVE"},
            },
            # 3. RICH NEWS with +10pp raw prob spike & NO strong steam -> STANDARD, Kelly prob-edge capped at +6pp (< 2.0u)
            {
                "fixture_id": "v21_rich_cap",
                "home_team": "KRC Genk",
                "away_team": "Lommel SK",
                "league": "Pro League",
                "liquidity_tier": "sharp",
                "market_type": "Asian Handicap",
                "side": "Away",
                "line": 1.0,
                "selection": "Lommel SK +1 AH",
                "odds": 2.63,
                "pinnacle_novig_prob": 0.363,
                "fair_prob": 0.460,  # +9.7pp above Pinnacle -> Kelly must cap at 0.423 (+6pp)
                "line_movement": {"implied_prob_shift_pct": -0.5},
                "agent1_context": {"team_news": "Genk missing starting striker Durosinmi and captain Heynen ahead of derby."},
                "agent3_review": {"verdict": "APPROVE", "audit_summary": "Verified derby absence edge."},
            },
        ]
        approved, rejected = eng.evaluate_and_size_slate(proposals, ledger, rules_doc, pass_mode="early")
        rej_map = {r["fixture_id"]: r["reasons"] for r in rejected}
        self.assertTrue(any("THIN_NEWS_LOW_LIQUIDITY_BLOCKED" in x for x in rej_map["v21_thin_low"]))

        app_map = {b["fixture_id"]: b for b in approved}
        self.assertEqual(app_map["v21_thin_sharp"]["risk_tier"], "OPTIONAL")
        self.assertIn("THIN_NEWS_NO_STEAM", app_map["v21_thin_sharp"]["optional_reasons"])
        self.assertLessEqual(app_map["v21_thin_sharp"]["stake_units"], 0.75)

        self.assertEqual(app_map["v21_rich_cap"]["risk_tier"], "STANDARD")
        self.assertLess(app_map["v21_rich_cap"]["stake_units"], 2.20)
        self.assertIn("prob-edge capped +6pp", app_map["v21_rich_cap"]["agent_notes"]["agent3_risk"]["kelly_math"])
        self.assertEqual(app_map["v21_rich_cap"]["agent_notes"]["agent3_risk"]["audit_summary"], "Verified derby absence edge.")


if __name__ == "__main__":
    unittest.main(verbosity=2)
