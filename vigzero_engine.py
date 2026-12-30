#!/usr/bin/env python3
"""
VIGZERO // SYNDICATE TERMINAL — Deterministic Quant Risk & Audit Engine
=======================================================================
Provides deterministic mathematical enforcement for:
  - Agent 3 (Syndicate Risk Manager & Devil's Advocate):
      * Singles-only enforcement (1X2, Asian Handicap, Over/Under)
      * Decimal odds >= 1.80
      * EV% floor (+2.0% sharp, +3.0% low-liquidity, +3.5%+ restricted)
      * Max 1 bet per fixture (correlation firewall)
      * Contrarian hype veto & Pinnacle reverse-steam veto/half-stake
      * Quarter Kelly (0.25x) with 3.5% single cap, 0.5% min bet floor
      * Simultaneous 15.0% daily exposure cap with proportional scaling
      * 15.0% Drawdown Circuit Breaker (cuts Kelly to 0.125x until 50%
        of peak-to-trough drawdown is recovered)
  - Agent 4 (Quant Auditor & Self-Improver):
      * Exact 90-minute grading for 1X2, Asian Handicap (full, half, quarter
        lines), and Over/Under (full, half, quarter lines) + Void handling
      * No-Vig CLV% = ((taken_odds / closing_novig_odds) - 1) * 100
      * Brier Score = (fair_prob - outcome)^2
      * Segment Performance Matrix by League & by Market Type
      * Strict Anti-Overfitting Self-Improvement Protocol (>= 20 settled
        bets minimum; CLV & Brier driven; versioned changelog updates)
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

SOFIA_TZ = ZoneInfo("Europe/Sofia")
REPO_ROOT = Path(__file__).resolve().parent
LEDGER_PATH = REPO_ROOT / "betting_ledger.json"
CHANGELOG_PATH = REPO_ROOT / "rules_changelog.json"

ALLOWED_MARKETS = {"1X2", "Asian Handicap", "Over/Under"}


def now_sofia_iso() -> str:
    return datetime.now(SOFIA_TZ).isoformat(timespec="seconds")


def load_json(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    tmp.replace(path)


# =====================================================================
# BANKROLL & DRAWDOWN CIRCUIT BREAKER
# =====================================================================

def refresh_bankroll_state(ledger: Dict[str, Any], rules: Dict[str, Any]) -> Dict[str, Any]:
    """
    Update peak_bankroll, trough_since_peak, drawdown_pct, and the
    15% Drawdown Circuit Breaker state (0.125x Kelly until 50% recovered).
    """
    bk = ledger["bankroll"]
    current = round(float(bk["current"]), 4)
    peak = round(float(bk.get("peak", current)), 4)
    trough = round(float(bk.get("trough_since_peak", current)), 4)

    base_kelly = float(rules.get("base_kelly_multiplier", bk.get("base_kelly_multiplier", 0.25)))
    breaker_trigger = float(rules.get("circuit_breaker_drawdown_pct", 15.0))
    breaker_kelly = float(rules.get("circuit_breaker_kelly_multiplier", 0.125))
    recovery_ratio = float(rules.get("circuit_breaker_recovery_ratio", 0.5))

    if current >= peak:
        peak = current
        trough = current
    elif current < trough:
        trough = current

    drawdown_pct = round(((peak - current) / peak) * 100.0, 3) if peak > 0 else 0.0
    breaker_active = bool(bk.get("circuit_breaker_active", False))
    recovery_target = bk.get("circuit_breaker_recovery_target")

    if drawdown_pct >= breaker_trigger:
        breaker_active = True
        # Require recovering 50% of peak-to-trough drawdown
        recovery_target = round(peak - (1.0 - recovery_ratio) * (peak - trough), 4)
    elif breaker_active:
        # Keep deepening target if trough deepened previously; clear once recovered
        if recovery_target is None:
            recovery_target = round(peak - (1.0 - recovery_ratio) * (peak - trough), 4)
        if current >= float(recovery_target):
            breaker_active = False
            recovery_target = None

    active_kelly = breaker_kelly if breaker_active else base_kelly

    bk["current"] = round(current, 4)
    bk["peak"] = round(peak, 4)
    bk["trough_since_peak"] = round(trough, 4)
    bk["drawdown_pct"] = drawdown_pct
    bk["circuit_breaker_active"] = breaker_active
    bk["circuit_breaker_recovery_target"] = recovery_target
    bk["base_kelly_multiplier"] = round(base_kelly, 4)
    bk["active_kelly_multiplier"] = round(active_kelly, 4)
    return bk


# =====================================================================
# KELLY & EV FORMULAS
# =====================================================================

def compute_ev_pct(decimal_odds: float, fair_prob: float) -> float:
    return round(((decimal_odds * fair_prob) - 1.0) * 100.0, 3)


def compute_full_kelly_fraction(decimal_odds: float, fair_prob: float) -> float:
    if decimal_odds <= 1.0:
        return 0.0
    return ((decimal_odds * fair_prob) - 1.0) / (decimal_odds - 1.0)


def compute_clv_pct(taken_odds: float, closing_novig_odds: Optional[float]) -> Optional[float]:
    if not closing_novig_odds or closing_novig_odds <= 1.0:
        return None
    return round(((taken_odds / closing_novig_odds) - 1.0) * 100.0, 3)


def compute_brier_score(fair_prob: float, outcome_numeric: Optional[float]) -> Optional[float]:
    if outcome_numeric is None:
        return None
    return round((fair_prob - outcome_numeric) ** 2, 6)


# =====================================================================
# AGENT 3: DETERMINISTIC RISK AUDIT & PORTFOLIO SIZING
# =====================================================================

def _get_min_ev_floor(
    league: str,
    country: str,
    market_type: str,
    liquidity_tier: str,
    rules: Dict[str, Any],
) -> Tuple[Optional[float], Optional[str]]:
    """Return (min_ev_pct, block_reason). If block_reason is set, bet is forbidden."""
    bl_leagues = {x.lower() for x in rules.get("blacklisted_leagues", [])}
    bl_markets = {x.lower() for x in rules.get("blacklisted_markets", [])}
    rs_leagues = {x.lower() for x in rules.get("restricted_leagues", [])}
    rs_markets = {x.lower() for x in rules.get("restricted_markets", [])}

    league_full = f"{country}: {league}".strip(": ").lower()
    league_low = (league or "").lower()
    market_low = (market_type or "").lower()

    if league_low in bl_leagues or league_full in bl_leagues:
        return None, f"BLACKLISTED_LEAGUE ({league})"
    if market_low in bl_markets:
        return None, f"BLACKLISTED_MARKET ({market_type})"

    base_ev = (
        float(rules.get("min_ev_pct_sharp", 2.0))
        if liquidity_tier == "sharp"
        else float(rules.get("min_ev_pct_low_liquidity", 3.0))
    )
    restricted_ev = float(rules.get("restricted_min_ev_pct", 3.5))

    floor = base_ev
    if league_low in rs_leagues or league_full in rs_leagues:
        floor = max(floor, restricted_ev)
    if market_low in rs_markets:
        floor = max(floor, restricted_ev)

    lg_override = (rules.get("league_overrides") or {}).get(league) or {}
    if lg_override.get("status") == "BLACKLISTED":
        return None, f"BLACKLISTED_LEAGUE ({league})"
    if lg_override.get("min_ev_pct") is not None:
        floor = max(floor, float(lg_override["min_ev_pct"]))

    mk_override = (rules.get("market_overrides") or {}).get(market_type) or {}
    if mk_override.get("status") == "BLACKLISTED":
        return None, f"BLACKLISTED_MARKET ({market_type})"
    if mk_override.get("min_ev_pct") is not None:
        floor = max(floor, float(mk_override["min_ev_pct"]))

    return floor, None


def is_optional_bet(bet: Dict[str, Any]) -> bool:
    """Return True if a bet is classified as OPTIONAL (excluded from official core statistics)."""
    return bool(bet.get("is_optional") is True or str(bet.get("risk_tier") or "").upper() == "OPTIONAL")


def _is_thin_news(agent1_context: Optional[Dict[str, Any]]) -> bool:
    """Detect fixtures where Agent 1 found no verifiable matchday team news/context."""
    if not isinstance(agent1_context, dict) or not agent1_context:
        return False
    news = str(agent1_context.get("team_news") or "").strip().lower()
    if not news:
        return True
    thin_markers = (
        "thin public reporting",
        "no relevant team news",
        "no confirmed injury",
        "no specific injury",
        "no injury or lineup news",
        "headlines contain no",
        "minimal media coverage",
        "unavailable",
    )
    if any(m in news for m in thin_markers):
        concrete_tokens = ("missing", "suspended", "ruled out", "injured", "out for", "fines", "bans", "sacked", "winning streak", "unbeaten")
        if len(news) >= 95 and any(tok in news for tok in concrete_tokens):
            return False
        return True
    return len(news) < 22


def evaluate_and_size_slate(
    proposals: List[Dict[str, Any]],
    ledger: Dict[str, Any],
    rules_doc: Dict[str, Any],
    pass_mode: str = "final",
    allow_optional_fallback: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Apply Agent 3's deterministic risk guardrails to Agent 2's +EV proposals.
    Returns (approved_bets, rejected_proposals).

    Does NOT mutate `ledger` until caller commits approved bets (though bankroll
    metrics are read cleanly via refresh_bankroll_state).
    """
    rules = rules_doc.get("active_rules", {})
    opt_rules = rules.get("optional_rules") or {}
    hc_rules = rules.get("handicap_guardrails") or {}
    ctx_rules = rules.get("context_and_calibration") or {}
    opt_fallback_min_ev = float(opt_rules.get("min_ev_pct_fair_price", opt_rules.get("min_ev_pct_fallback", 0.5)))
    opt_fallback_max_u = float(opt_rules.get("fair_price_max_stake_units", opt_rules.get("fallback_max_stake_units", 0.75)))
    opt_max_u = float(opt_rules.get("max_stake_units", 0.95))
    opt_require_sharp_fallback = bool(opt_rules.get("require_sharp_liquidity_for_fallback", False))
    opt_blacklisted_leagues = {str(x).lower() for x in (opt_rules.get("blacklisted_optional_leagues") or [])}
    ban_minus_half_ah = bool(hc_rules.get("ban_minus_half_ah", False))
    steep_ah_thresh = hc_rules.get("ban_steep_favorite_ah_at_or_below")
    steep_ah_override_steam = float(hc_rules.get("steep_ah_override_min_steam_pct", 1.5))
    require_rich_news_std = bool(ctx_rules.get("require_rich_news_for_standard", False))
    thin_news_steam_override = float(ctx_rules.get("thin_news_steam_override_pct", 2.0))
    block_thin_low_liq = bool(ctx_rules.get("block_thin_news_low_liquidity", False))
    max_kelly_prob_edge_pp = ctx_rules.get("max_kelly_prob_edge_pp")

    bk = refresh_bankroll_state(ledger, rules)
    bankroll = bk["current"]
    active_kelly = bk["active_kelly_multiplier"]
    single_cap_pct = float(rules.get("single_bet_cap_pct", 3.5))
    min_bet_pct = float(rules.get("min_bet_pct", 0.5))
    daily_cap_pct = float(rules.get("daily_exposure_cap_pct", 15.0))
    min_odds = float(rules.get("min_decimal_odds", 1.80))
    model_version = rules_doc.get("current_version", ledger.get("model_version", "vigzero_v1.0"))

    # Existing open fixtures (cannot place 2 bets on same fixture_id unless upgrading PROVISIONAL -> PENDING on final pass)
    existing_open_by_fixture: Dict[str, Dict[str, Any]] = {}
    existing_open_by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for b in ledger.get("bets", []):
        if b.get("status") in ("PENDING", "PROVISIONAL"):
            fid = str(b.get("fixture_id") or b.get("match_id") or "").strip()
            if fid:
                existing_open_by_fixture[fid] = b
            existing_open_by_date[b.get("date_eet", "")].append(b)

    # Sort proposals by EV% descending so correlation rule keeps the highest-EV single per fixture
    sorted_proposals = sorted(
        proposals,
        key=lambda p: compute_ev_pct(float(p.get("odds", 0) or 0), float(p.get("fair_prob", 0) or 0)),
        reverse=True,
    )

    seen_fixtures: set[str] = set()
    candidates: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []

    for prop in sorted_proposals:
        reasons: List[str] = []
        bet_type = str(prop.get("bet_type", "SINGLE")).upper()
        market_type = str(prop.get("market_type", ""))
        fixture_id = str(prop.get("fixture_id") or prop.get("match_id") or "").strip()
        odds = float(prop.get("odds", 0.0) or 0.0)
        fair_prob = float(prop.get("fair_prob", 0.0) or 0.0)
        pinnacle_prob = float(prop.get("pinnacle_novig_prob", 0.0) or 0.0)
        liquidity_tier = prop.get("liquidity_tier", "sharp")
        league = prop.get("league", "")
        country = prop.get("country", "")
        is_fallback_opt = bool(allow_optional_fallback and prop.get("is_optional_fallback"))
        is_fair_price_opt = bool(is_fallback_opt and prop.get("optional_tier_tag") == "HIGH_CONFIDENCE_FAIR_PRICE")
        lm = prop.get("line_movement") or {}
        shift_pct = lm.get("implied_prob_shift_pct")
        line_val = prop.get("line")
        agent1 = prop.get("agent1_context") or {}
        thin_news = _is_thin_news(agent1)
        has_strong_steam_for = shift_pct is not None and float(shift_pct) >= thin_news_steam_override

        if bet_type != "SINGLE":
            reasons.append("PARLAY_FORBIDDEN_SINGLES_ONLY")
        if market_type not in ALLOWED_MARKETS:
            reasons.append(f"DISALLOWED_MARKET ({market_type})")
        if odds < min_odds:
            reasons.append(f"ODDS_BELOW_FLOOR ({odds:.2f} < {min_odds:.2f})")
        if not (0.01 < fair_prob < 0.99):
            reasons.append(f"INVALID_FAIR_PROB ({fair_prob})")

        # Quant Pitch v4.3 x VIGZERO v2.0 Draw-Protection & Handicap Bans
        if market_type == "Asian Handicap" and line_val is not None:
            try:
                ah_line = float(line_val)
            except (TypeError, ValueError):
                ah_line = None
            if ah_line is not None:
                if ban_minus_half_ah and abs(ah_line - (-0.5)) < 1e-6:
                    reasons.append("BANNED_MINUS_HALF_AH (use draw-protected 0.0 / -0.25 / -0.75 / -1.0 AH)")
                if steep_ah_thresh is not None and ah_line <= float(steep_ah_thresh):
                    has_strong_steam = shift_pct is not None and float(shift_pct) >= steep_ah_override_steam
                    if is_fallback_opt or not has_strong_steam:
                        reasons.append(
                            f"BANNED_STEEP_FAVORITE_AH ({ah_line:g} <= {float(steep_ah_thresh):g}; requires supportive steam >= +{steep_ah_override_steam:.1f}%)"
                        )

        # VIGZERO v2.1 Rich-News Gate: block blind thin-news bets in low-liquidity leagues without strong steam
        if block_thin_low_liq and thin_news and liquidity_tier != "sharp" and not has_strong_steam_for:
            reasons.append(f"THIN_NEWS_LOW_LIQUIDITY_BLOCKED ({league})")

        ev_pct = compute_ev_pct(odds, fair_prob) if odds > 1.0 else -100.0
        min_ev_floor, block_reason = _get_min_ev_floor(league, country, market_type, liquidity_tier, rules)
        effective_ev_floor = opt_fallback_min_ev if (is_fallback_opt and block_reason is None) else min_ev_floor
        if block_reason:
            reasons.append(block_reason)
        elif is_fallback_opt and opt_require_sharp_fallback and liquidity_tier != "sharp":
            reasons.append(f"OPTIONAL_FAIR_PRICE_REQUIRES_SHARP_LIQUIDITY ({league})")
        elif is_fallback_opt and league.lower() in opt_blacklisted_leagues:
            reasons.append(f"OPTIONAL_BLACKLISTED_LEAGUE ({league})")
        elif effective_ev_floor is not None and ev_pct < effective_ev_floor:
            reasons.append(f"EV_BELOW_FLOOR ({ev_pct:+.2f}% < +{effective_ev_floor:.1f}%)")

        # Correlation rule: max 1 bet per fixture
        if fixture_id in seen_fixtures:
            reasons.append("CORRELATION_LIMIT_1_PER_FIXTURE")
        elif fixture_id in existing_open_by_fixture:
            existing = existing_open_by_fixture[fixture_id]
            # On mid/final pass, allow confirming/updating an earlier PROVISIONAL bet on the same fixture
            if not (pass_mode in ("mid", "final") and existing.get("status") == "PROVISIONAL"):
                reasons.append("FIXTURE_ALREADY_ACTIVE_IN_LEDGER")

        # Agent 3 qualitative vetoes
        risk_input = prop.get("agent3_review") or {}
        if str(risk_input.get("verdict", "")).upper() == "NO BET":
            reasons.append(f"AGENT3_VETO ({risk_input.get('veto_reason', 'Devil advocate rejection')})")
        if risk_input.get("contrarian_veto") is True:
            reasons.append("CONTRARIAN_PUBLIC_HYPE_VETO")

        # Pinnacle reverse-steam check (11:30 -> 17:15 -> 20:45)
        steam_modifier = 1.0
        steam_note = risk_input.get("steam_check") or "PASS — Stable Pinnacle pricing"
        if is_fallback_opt and opt_require_sharp_fallback and shift_pct is not None and float(shift_pct) <= -1.2:
            reasons.append(f"OPTIONAL_FAIR_PRICE_REVERSE_STEAM ({float(shift_pct):+.2f}%)")
        elif shift_pct is not None and float(shift_pct) <= -2.5:
            explained = bool(risk_input.get("steam_explained_by_public_news", False))
            if not explained:
                if float(shift_pct) <= -3.5 or risk_input.get("steam_action") == "VETO":
                    reasons.append(f"PINNACLE_HEAVY_STEAM_AGAINST ({shift_pct:+.2f}% shift without public news)")
                else:
                    steam_modifier = 0.5
                    steam_note = f"CAUTION (0.5x STAKE) — Sharp steam against ({shift_pct:+.2f}% shift) without public news"

        # VIGZERO v2.1 Calibrated Fractional Kelly sizing
        kelly_prob = fair_prob
        kelly_prob_capped = False
        if (
            max_kelly_prob_edge_pp is not None
            and pinnacle_prob > 0.0
            and not (shift_pct is not None and float(shift_pct) >= 1.5 and not thin_news)
        ):
            max_prob = min(0.95, pinnacle_prob + (float(max_kelly_prob_edge_pp) / 100.0))
            if kelly_prob > max_prob:
                kelly_prob = max_prob
                kelly_prob_capped = True

        full_kelly_frac = compute_full_kelly_fraction(odds, kelly_prob)
        raw_stake_pct = full_kelly_frac * active_kelly * steam_modifier * 100.0
        if not reasons and not is_fallback_opt and raw_stake_pct < min_bet_pct:
            reasons.append(f"STAKE_BELOW_MIN_FLOOR ({raw_stake_pct:.2f}% < {min_bet_pct:.1f}%)")

        if reasons:
            rejected.append(
                {
                    "fixture_id": fixture_id,
                    "match": f"{prop.get('home_team', '')} vs {prop.get('away_team', '')}",
                    "selection": prop.get("selection", ""),
                    "odds": odds,
                    "ev_pct": ev_pct,
                    "verdict": "NO BET",
                    "reasons": reasons,
                }
            )
            continue

        seen_fixtures.add(fixture_id)

        # Classify STANDARD (core normal bets >= 1.00 u) vs OPTIONAL (riskier bets < 1.00 u, flagged)
        data_tier = str(prop.get("data_tier") or ("NON_XG" if prop.get("xg_available") is False else "XG")).upper()
        xg_available_flag = (data_tier != "NON_XG") and (prop.get("xg_available", True) is not False)
        sample_info = prop.get("xg_sample_matches") or {}
        min_sample_m = sample_info.get("min_matches")
        shortlist_wave = int(prop.get("shortlist_wave") or 1)
        is_restricted_seg = bool(min_ev_floor is not None and min_ev_floor >= float(rules.get("restricted_min_ev_pct", 3.5)))

        optional_reasons: List[str] = []
        if is_fair_price_opt:
            optional_reasons.append("HIGH_CONFIDENCE_FAIR_PRICE")
        elif is_fallback_opt:
            optional_reasons.append("OPTIONAL_FALLBACK_SLATE")
        if require_rich_news_std and thin_news and not has_strong_steam_for:
            optional_reasons.append("THIN_NEWS_NO_STEAM")
        if not xg_available_flag or data_tier == "NON_XG":
            optional_reasons.append("NO_XG_DATA")
        if min_sample_m is not None and int(min_sample_m) > 0 and int(min_sample_m) < 10:
            optional_reasons.append(f"SMALL_SAMPLE ({int(min_sample_m)}m<10)")
        if odds > 3.50:
            optional_reasons.append(f"LONGSHOT_ODDS ({odds:.2f}>3.50)")
        if liquidity_tier != "sharp":
            optional_reasons.append("LOW_LIQUIDITY")
        if is_restricted_seg:
            optional_reasons.append("RESTRICTED_SEGMENT")
        if steam_modifier < 1.0:
            optional_reasons.append("STEAM_HALF_STAKE")
        if shortlist_wave >= 2:
            optional_reasons.append(f"EXPANDED_SHORTLIST_WAVE{shortlist_wave}")
        if bk.get("circuit_breaker_active"):
            optional_reasons.append("CIRCUIT_BREAKER_ACTIVE")

        is_optional = len(optional_reasons) > 0
        risk_tier = "OPTIONAL" if is_optional else "STANDARD"
        max_single_units = round(bankroll * (single_cap_pct / 100.0), 2)

        if is_optional:
            opt_damp = 0.75 if (steam_modifier == 1.0 and not bk.get("circuit_breaker_active")) else 1.0
            opt_pct = min(raw_stake_pct * opt_damp, single_cap_pct)
            opt_units = round(bankroll * (opt_pct / 100.0), 2)
            # Thin-news optional picks cap at <= 0.75u; Fair-Price / Fallback cap <= 0.85u; others <= 0.95u
            if "THIN_NEWS_NO_STEAM" in optional_reasons:
                opt_ceiling = min(opt_max_u, 0.75)
            else:
                opt_ceiling = opt_fallback_max_u if is_fallback_opt else opt_max_u
            if is_fair_price_opt and opt_units < 0.65:
                # Fair-Price (~0%-1.5% EV) has tiny raw Kelly; assign disciplined 0.65u-0.85u flat-band optional stake
                opt_units = round(min(opt_ceiling, 0.75 if ev_pct >= 0.8 else 0.65), 2)
            stake_units = round(min(max_single_units, max(0.50, min(opt_units, opt_ceiling))), 2)
            capped_stake_pct = round((stake_units / bankroll) * 100.0, 3) if bankroll > 0 else 0.0
            tier_math_note = f" → OPTIONAL tier ({', '.join(optional_reasons)}): {stake_units:.2f} u"
        else:
            capped_stake_pct = min(raw_stake_pct, single_cap_pct)
            kelly_units = round(bankroll * (capped_stake_pct / 100.0), 2)
            # Core Standard bets are always >= 1.00 u (subject to single & daily exposure caps)
            if kelly_units < 1.00 and max_single_units >= 1.00:
                stake_units = 1.00
                capped_stake_pct = round((stake_units / bankroll) * 100.0, 3) if bankroll > 0 else capped_stake_pct
                tier_math_note = f" → STANDARD floor 1.00 u ({capped_stake_pct:.2f}%)"
            else:
                stake_units = kelly_units
                tier_math_note = f" → capped {capped_stake_pct:.2f}%" if raw_stake_pct > single_cap_pct else ""

        now_iso = now_sofia_iso()
        date_eet = prop.get("date_eet") or (prop.get("kickoff_eet", "")[:10])
        status = "PROVISIONAL" if pass_mode == "early" else "PENDING"

        bet_id = prop.get("id") or f"VZ-{date_eet.replace('-', '')}-{fixture_id}"
        if fixture_id in existing_open_by_fixture and pass_mode in ("mid", "final"):
            bet_id = existing_open_by_fixture[fixture_id]["id"]

        agent2 = prop.get("agent2_pricing") or {}

        kelly_math_str = (
            f"f*={full_kelly_frac*100:.2f}% × {active_kelly:.3g}x"
            + (" [prob-edge capped +6pp]" if kelly_prob_capped else "")
            + (f" × {steam_modifier:.2g}x steam" if steam_modifier < 1.0 else "")
            + f" = {raw_stake_pct:.2f}%"
            + tier_math_note
            + (f" ({stake_units:.2f} u)" if not tier_math_note.endswith(" u)") and not tier_math_note.endswith(" u") else "")
        )

        bet_record = {
            "id": bet_id,
            "fixture_id": fixture_id,
            "kickoff_eet": prop.get("kickoff_eet", ""),
            "date_eet": date_eet,
            "home_team": prop.get("home_team", ""),
            "away_team": prop.get("away_team", ""),
            "league": league,
            "country": country,
            "league_id": prop.get("league_id"),
            "liquidity_tier": liquidity_tier,
            "bookmaker": prop.get("bookmaker", "Pinnacle"),
            "data_tier": data_tier,
            "xg_available": xg_available_flag,
            "risk_tier": risk_tier,
            "is_optional": is_optional,
            "optional_reasons": optional_reasons,
            "shortlist_wave": shortlist_wave,
            "market_key": prop.get("market_key", ""),
            "market_type": market_type,
            "side": prop.get("side", ""),
            "line": prop.get("line"),
            "selection": prop.get("selection", ""),
            "odds": round(odds, 4),
            "pinnacle_novig_prob": round(pinnacle_prob, 6),
            "pinnacle_novig_odds": round(1.0 / pinnacle_prob, 4) if pinnacle_prob > 0 else None,
            "fair_prob": round(fair_prob, 6),
            "ev_pct": ev_pct,
            "line_movement": lm,
            "kelly_full_pct": round(full_kelly_frac * 100.0, 3),
            "kelly_multiplier_used": round(active_kelly * steam_modifier, 4),
            "stake_pct": round(capped_stake_pct, 3),
            "stake_units": stake_units,
            "scaled_by_daily_cap": False,
            "status": status,
            "model_version": model_version,
            "created_eet": now_iso,
            "updated_eet": now_iso,
            "settlement": {
                "settled_eet": None,
                "final_score": None,
                "home_goals_90": None,
                "away_goals_90": None,
                "outcome_numeric": None,
                "pnl_units": None,
                "closing_novig_odds": None,
                "closing_novig_prob": None,
                "clv_pct": None,
                "brier_score": None,
            },
            "agent_notes": {
                "agent1_context": {
                    "team_news": agent1.get("team_news", "Verified pre-match team news."),
                    "tactics": agent1.get("tactics", "Tactical matchup analyzed."),
                    "motivation": agent1.get("motivation", "Schedule & table motivation checked."),
                    "weather": agent1.get("weather", "Pitch & weather conditions checked."),
                    "sentiment": agent1.get("sentiment", "Market sentiment reviewed."),
                },
                "agent2_pricing": {
                    "fair_prob_pct": round(fair_prob * 100.0, 2),
                    "pinnacle_novig_prob_pct": round(pinnacle_prob * 100.0, 2),
                    "ev_pct": ev_pct,
                    "data_tier": data_tier,
                    "thesis": agent2.get("thesis") or prop.get("thesis") or prop.get("agent2_thesis") or "",
                },
                "agent3_risk": {
                    "verdict": "APPROVE",
                    "risk_tier": risk_tier,
                    "optional_reasons": optional_reasons,
                    "contrarian_check": risk_input.get("contrarian_check", "PASS — No public hype trap detected."),
                    "steam_check": steam_note,
                    "kelly_math": kelly_math_str,
                    "audit_summary": risk_input.get("audit_summary") or None,
                },
                "agent4_audit": {
                    "closing_novig_odds": None,
                    "clv_pct": None,
                    "brier_score": None,
                    "lesson": None,
                },
            },
        }
        candidates.append(bet_record)

    # Enforce 15.0% simultaneous daily exposure cap per date_eet
    by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in candidates:
        by_date[c["date_eet"]].append(c)

    for d_str, day_cands in by_date.items():
        # Existing locked (PENDING) bets on the same day that aren't being replaced
        replacing_fids = {str(c["fixture_id"]) for c in day_cands}
        locked_pct = sum(
            float(b.get("stake_pct", 0.0))
            for b in existing_open_by_date.get(d_str, [])
            if str(b.get("fixture_id") or b.get("match_id") or "") not in replacing_fids
        )
        new_pct = sum(c["stake_pct"] for c in day_cands)
        total_pct = locked_pct + new_pct

        if total_pct > daily_cap_pct and new_pct > 0:
            available_pct = max(0.0, daily_cap_pct - locked_pct)
            scale_factor = available_pct / new_pct
            for c in day_cands:
                orig_pct = c["stake_pct"]
                scaled_pct = round(orig_pct * scale_factor, 3)
                c["stake_pct"] = scaled_pct
                c["stake_units"] = round(bankroll * (scaled_pct / 100.0), 2)
                c["scaled_by_daily_cap"] = True
                c["agent_notes"]["agent3_risk"]["kelly_math"] += (
                    f" | Daily Cap Scale ×{scale_factor:.3f} → {scaled_pct:.2f}% ({c['stake_units']:.2f} u)"
                )

    return candidates, rejected


def _merge_provisional_preserving_earliest_odds(
    existing: Dict[str, Any],
    incoming: Dict[str, Any],
) -> Dict[str, Any]:
    """
    When a 12:00 PROVISIONAL pick is re-confirmed on the 18:00 pass for the same market/side,
    keep the earliest identified 12:00 odds, EV, and stake for stats while logging 18:00
    odds, EV, and interim CLV deltas in latest_market_update and Agent 3 notes.
    """
    same_market = (
        existing.get("market_key") == incoming.get("market_key")
        or (
            existing.get("market_type") == incoming.get("market_type")
            and existing.get("side") == incoming.get("side")
            and existing.get("line") == incoming.get("line")
        )
    )
    if existing.get("status") != "PROVISIONAL" or not same_market:
        incoming["created_eet"] = existing.get("created_eet", incoming.get("created_eet"))
        return incoming

    earliest_odds = float(existing.get("earliest_odds") or existing.get("odds") or incoming["odds"])
    latest_odds = float(incoming["odds"])
    latest_novig_odds = incoming.get("pinnacle_novig_odds")
    latest_novig_prob = incoming.get("pinnacle_novig_prob")
    fair_prob = float(incoming.get("fair_prob") or existing.get("fair_prob") or 0.0)
    interim_clv = compute_clv_pct(earliest_odds, latest_novig_odds)
    latest_ev = compute_ev_pct(latest_odds, fair_prob) if latest_odds > 1.0 and fair_prob > 0 else None

    merged = copy.deepcopy(incoming)
    merged["id"] = existing.get("id", incoming["id"])
    merged["created_eet"] = existing.get("created_eet", incoming.get("created_eet"))
    merged["earliest_odds"] = round(earliest_odds, 4)
    merged["earliest_captured_eet"] = existing.get("earliest_captured_eet") or existing.get("created_eet")
    # Keep earliest identified odds/EV/stake for all bankroll, P&L, EV, and CLV statistics
    merged["odds"] = round(earliest_odds, 4)
    merged["pinnacle_novig_prob"] = existing.get("pinnacle_novig_prob", incoming.get("pinnacle_novig_prob"))
    merged["pinnacle_novig_odds"] = existing.get("pinnacle_novig_odds", incoming.get("pinnacle_novig_odds"))
    merged["ev_pct"] = existing.get("ev_pct", incoming.get("ev_pct"))
    merged["stake_units"] = existing.get("stake_units", incoming.get("stake_units"))
    merged["stake_pct"] = existing.get("stake_pct", incoming.get("stake_pct"))
    merged["latest_market_update"] = {
        "updated_eet": now_sofia_iso(),
        "earliest_odds": round(earliest_odds, 4),
        "final_1800_odds": round(latest_odds, 4),
        "final_1800_novig_odds": latest_novig_odds,
        "final_1800_novig_prob": latest_novig_prob,
        "final_1800_ev_pct": latest_ev,
        "interim_clv_pct": interim_clv,
        "status_note": "RE-CONFIRMED_1800",
    }

    clv_txt = f"{interim_clv:+.2f}%" if interim_clv is not None else "N/A"
    ev_txt = f"{latest_ev:+.2f}%" if latest_ev is not None else "N/A"
    delta_note = (
        f" | 18:00 Update: {earliest_odds:.2f} → {latest_odds:.2f} "
        f"(Interim CLV {clv_txt}, 18:00 EV {ev_txt}; earliest @ {earliest_odds:.2f} locked for stats)"
    )
    a3_notes = merged.setdefault("agent_notes", {}).setdefault("agent3_risk", {})
    a3_notes["steam_check"] = str(a3_notes.get("steam_check") or "PASS") + delta_note
    return merged


def commit_approved_bets(
    ledger: Dict[str, Any],
    approved_bets: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Merge approved bets into ledger (preserving earliest 12:00 odds on PROVISIONAL -> PENDING upgrades)."""
    by_id = {b["id"]: i for i, b in enumerate(ledger["bets"])}
    by_fid_open = {
        str(b.get("fixture_id") or b.get("match_id")): i
        for i, b in enumerate(ledger["bets"])
        if b.get("status") in ("PENDING", "PROVISIONAL") and (b.get("fixture_id") or b.get("match_id"))
    }

    for bet in approved_bets:
        fid = str(bet.get("fixture_id") or bet.get("match_id") or "").strip()
        if bet["id"] in by_id:
            idx = by_id[bet["id"]]
            ledger["bets"][idx] = _merge_provisional_preserving_earliest_odds(ledger["bets"][idx], bet)
        elif fid and fid in by_fid_open:
            idx = by_fid_open[fid]
            ledger["bets"][idx] = _merge_provisional_preserving_earliest_odds(ledger["bets"][idx], bet)
        else:
            bet.setdefault("earliest_odds", bet.get("odds"))
            bet.setdefault("earliest_captured_eet", bet.get("created_eet"))
            ledger["bets"].append(bet)

    ledger["last_sync_eet"] = now_sofia_iso()
    return ledger


# =====================================================================
# AGENT 4: BET GRADING, CLV, BRIER & ANTI-OVERFITTING SELF-IMPROVEMENT
# =====================================================================

def _grade_single_half_or_whole_line(diff: float, odds: float) -> Tuple[str, float, Optional[float]]:
    """
    Grade a single (non-split) handicap or total diff = (actual - threshold).
    Returns (label, profit_multiplier_per_unit, brier_outcome_numeric).
    """
    if diff > 1e-9:
        return "WON", odds - 1.0, 1.0
    if diff < -1e-9:
        return "LOST", -1.0, 0.0
    return "VOID", 0.0, None


def grade_bet_outcome(
    bet: Dict[str, Any],
    home_goals_90: Optional[int],
    away_goals_90: Optional[int],
    match_status: str = "FT",
) -> Tuple[str, float, Optional[float]]:
    """
    Grade a single soccer bet on 90-minute regular time score.
    Supports:
      - 1X2 (Home / Draw / Away)
      - Asian Handicap (whole, half, and quarter lines like -0.25, +0.75)
      - Over/Under Totals (whole, half, and quarter lines like 2.25, 2.75)
      - Postponed/Cancelled/Abandoned -> VOID

    Returns:
      (status_str, pnl_units, outcome_numeric_for_brier)
    """
    if match_status in ("PST", "CANC", "ABD", "AWD", "WO") or home_goals_90 is None or away_goals_90 is None:
        return "VOID", 0.0, None

    market_type = bet.get("market_type", "")
    side = str(bet.get("side", "")).strip()
    line = bet.get("line")
    odds = float(bet["odds"])
    stake = float(bet["stake_units"])

    if market_type == "1X2":
        if side == "Home":
            won = home_goals_90 > away_goals_90
        elif side == "Away":
            won = away_goals_90 > home_goals_90
        elif side == "Draw":
            won = home_goals_90 == away_goals_90
        else:
            raise ValueError(f"Unknown 1X2 side: {side}")
        if won:
            return "WON", round(stake * (odds - 1.0), 4), 1.0
        return "LOST", round(-stake, 4), 0.0

    if market_type == "Asian Handicap":
        if line is None:
            raise ValueError("Asian Handicap bet missing numeric line")
        line_f = float(line)
        team_diff = (home_goals_90 - away_goals_90) if side == "Home" else (away_goals_90 - home_goals_90)
        frac = round(abs(line_f) % 0.5, 4)

        if abs(frac - 0.25) < 1e-6:
            # Split-stake quarter line: 50% on (line - 0.25) and 50% on (line + 0.25)
            l1 = line_f - 0.25
            l2 = line_f + 0.25
            _, m1, o1 = _grade_single_half_or_whole_line(team_diff + l1, odds)
            _, m2, o2 = _grade_single_half_or_whole_line(team_diff + l2, odds)
            avg_mult = 0.5 * (m1 + m2)
            pnl = round(stake * avg_mult, 4)
            if avg_mult > 1e-9:
                status = "WON"
            elif avg_mult < -1e-9:
                status = "LOST"
            else:
                status = "VOID"
            # Brier outcome: 1.0 full win, 0.75 half-win, 0.25 half-loss, 0.0 full loss
            if o1 is not None and o2 is not None:
                brier_out = 0.5 * (o1 + o2)
            elif o1 is not None:
                brier_out = 0.5 * (o1 + 0.5)
            elif o2 is not None:
                brier_out = 0.5 * (o2 + 0.5)
            else:
                brier_out = None
            return status, pnl, brier_out

        status, mult, brier_out = _grade_single_half_or_whole_line(team_diff + line_f, odds)
        return status, round(stake * mult, 4), brier_out

    if market_type == "Over/Under":
        if line is None:
            raise ValueError("Over/Under bet missing numeric line")
        line_f = float(line)
        total_goals = home_goals_90 + away_goals_90
        sign = 1.0 if side == "Over" else -1.0
        frac = round(abs(line_f) % 0.5, 4)

        if abs(frac - 0.25) < 1e-6:
            l1 = line_f - 0.25
            l2 = line_f + 0.25
            _, m1, o1 = _grade_single_half_or_whole_line(sign * (total_goals - l1), odds)
            _, m2, o2 = _grade_single_half_or_whole_line(sign * (total_goals - l2), odds)
            avg_mult = 0.5 * (m1 + m2)
            pnl = round(stake * avg_mult, 4)
            status = "WON" if avg_mult > 1e-9 else ("LOST" if avg_mult < -1e-9 else "VOID")
            if o1 is not None and o2 is not None:
                brier_out = 0.5 * (o1 + o2)
            elif o1 is not None:
                brier_out = 0.5 * (o1 + 0.5)
            elif o2 is not None:
                brier_out = 0.5 * (o2 + 0.5)
            else:
                brier_out = None
            return status, pnl, brier_out

        status, mult, brier_out = _grade_single_half_or_whole_line(sign * (total_goals - line_f), odds)
        return status, round(stake * mult, 4), brier_out

    raise ValueError(f"Unsupported market type: {market_type}")


def compute_segment_metrics(bets: List[Dict[str, Any]]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Compute segment performance grouped by League and by Market Type."""
    settled = [b for b in bets if b.get("status") in ("WON", "LOST", "VOID")]

    def _agg(group_bets: List[Dict[str, Any]]) -> Dict[str, Any]:
        non_void = [b for b in group_bets if b.get("status") in ("WON", "LOST")]
        wins = sum(1 for b in non_void if b["status"] == "WON")
        losses = sum(1 for b in non_void if b["status"] == "LOST")
        voids = sum(1 for b in group_bets if b["status"] == "VOID")
        staked = sum(float(b["stake_units"]) for b in non_void)
        pnl = sum(float((b.get("settlement") or {}).get("pnl_units") or 0.0) for b in group_bets)
        clvs = [
            float(b["settlement"]["clv_pct"])
            for b in non_void
            if (b.get("settlement") or {}).get("clv_pct") is not None
        ]
        briers = [
            float(b["settlement"]["brier_score"])
            for b in non_void
            if (b.get("settlement") or {}).get("brier_score") is not None
        ]
        evs = [float(b.get("ev_pct", 0.0)) for b in non_void]
        return {
            "total": len(group_bets),
            "settled_non_void": len(non_void),
            "wins": wins,
            "losses": losses,
            "voids": voids,
            "win_rate_pct": round((wins / len(non_void)) * 100.0, 2) if non_void else 0.0,
            "staked_units": round(staked, 2),
            "pnl_units": round(pnl, 2),
            "roi_pct": round((pnl / staked) * 100.0, 2) if staked > 0 else 0.0,
            "avg_clv_pct": round(sum(clvs) / len(clvs), 3) if clvs else None,
            "avg_brier": round(sum(briers) / len(briers), 4) if briers else None,
            "avg_ev_pct": round(sum(evs) / len(evs), 3) if evs else None,
        }

    by_league_raw: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_market_raw: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for b in settled:
        by_league_raw[b.get("league") or "Unknown"].append(b)
        by_market_raw[b.get("market_type") or "Unknown"].append(b)

    return {
        "by_league": {k: _agg(v) for k, v in sorted(by_league_raw.items())},
        "by_market": {k: _agg(v) for k, v in sorted(by_market_raw.items())},
    }


def _bump_version(version_str: str) -> str:
    """Increment vigzero_v1.0 -> vigzero_v1.1."""
    if "_v" in version_str:
        prefix, num = version_str.rsplit("_v", 1)
        parts = num.split(".")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            return f"{prefix}_v{parts[0]}.{int(parts[1]) + 1}"
    return version_str + ".1"


def compute_optional_stats(bets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Compute completely separate performance statistics for OPTIONAL picks
    (excluded from official core bankroll, ROI, win rate, CLV%, and Brier stats).
    """
    opt_bets = [b for b in bets if is_optional_bet(b)]
    open_opt = [b for b in opt_bets if b.get("status") in ("PENDING", "PROVISIONAL")]
    settled_opt = [b for b in opt_bets if b.get("status") in ("WON", "LOST", "VOID")]

    def _agg_opt(group_bets: List[Dict[str, Any]]) -> Dict[str, Any]:
        nv = [b for b in group_bets if b.get("status") in ("WON", "LOST")]
        w = sum(1 for b in nv if b["status"] == "WON")
        l = sum(1 for b in nv if b["status"] == "LOST")
        v = sum(1 for b in group_bets if b["status"] == "VOID")
        staked = sum(float(b.get("stake_units") or 0.0) for b in nv)
        pnl = sum(float((b.get("settlement") or {}).get("pnl_units") or 0.0) for b in group_bets)
        clvs = [
            float(b["settlement"]["clv_pct"])
            for b in nv
            if (b.get("settlement") or {}).get("clv_pct") is not None
        ]
        briers = [
            float(b["settlement"]["brier_score"])
            for b in nv
            if (b.get("settlement") or {}).get("brier_score") is not None
        ]
        evs = [float(b.get("ev_pct") or 0.0) for b in nv]
        return {
            "total": len(group_bets),
            "settled_non_void": len(nv),
            "wins": w,
            "losses": l,
            "voids": v,
            "win_rate_pct": round((w / len(nv)) * 100.0, 2) if nv else 0.0,
            "staked_units": round(staked, 2),
            "pnl_units": round(pnl, 2),
            "roi_pct": round((pnl / staked) * 100.0, 2) if staked > 0 else 0.0,
            "avg_clv_pct": round(sum(clvs) / len(clvs), 3) if clvs else None,
            "avg_brier": round(sum(briers) / len(briers), 4) if briers else None,
            "avg_ev_pct": round(sum(evs) / len(evs), 3) if evs else None,
        }

    by_reason_raw: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_league_raw: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for b in settled_opt:
        by_league_raw[b.get("league") or "Unknown"].append(b)
        reasons = b.get("optional_reasons") or ["OPTIONAL_GENERAL"]
        for r in reasons:
            tag = str(r).split(" (", 1)[0].strip()
            by_reason_raw[tag].append(b)

    summary = _agg_opt(settled_opt)
    summary["open_count"] = len(open_opt)
    summary["open_units"] = round(sum(float(b.get("stake_units") or 0.0) for b in open_opt), 2)
    summary["by_reason"] = {k: _agg_opt(v) for k, v in sorted(by_reason_raw.items())}
    summary["by_league"] = {k: _agg_opt(v) for k, v in sorted(by_league_raw.items())}
    return summary


def run_agent4_audit(
    ledger: Dict[str, Any],
    rules_doc: Dict[str, Any],
    settlement_items: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Execute Agent 4 (Quant Auditor & Self-Improver):
      1. Grade ALL newly finished singles (W/L/V) with No-Vig CLV% & Brier Score.
      2. Official core stats, bankroll, peak_bankroll, and core self-improvement ONLY include
         STANDARD bets (OPTIONAL picks are excluded from official statistics).
      3. OPTIONAL picks are tracked separately in ledger["optional_stats"] with their own
         anti-overfitting (>= 20 optional bets) self-improvement loop under optional_rules.
    """
    rules = rules_doc["active_rules"]
    bets_by_id = {b["id"]: b for b in ledger.get("bets", [])}
    now_iso = now_sofia_iso()

    newly_settled: List[Dict[str, Any]] = []
    newly_settled_official: List[Dict[str, Any]] = []
    newly_settled_optional: List[Dict[str, Any]] = []

    for item in settlement_items:
        bet_id = item.get("bet_id")
        bet = bets_by_id.get(bet_id)
        if not bet or bet.get("status") not in ("PENDING", "PROVISIONAL"):
            continue

        status, pnl_units, outcome_num = grade_bet_outcome(
            bet,
            item.get("home_goals_90"),
            item.get("away_goals_90"),
            item.get("match_status", "FT"),
        )
        closing_odds = item.get("closing_novig_odds")
        closing_prob = item.get("closing_novig_prob")
        clv_pct = compute_clv_pct(float(bet["odds"]), closing_odds)
        brier = compute_brier_score(float(bet["fair_prob"]), outcome_num)

        bet["status"] = status
        bet["updated_eet"] = now_iso
        post_xg = item.get("post_match_xg")
        bet["settlement"] = {
            "settled_eet": now_iso,
            "final_score": item.get("final_score"),
            "home_goals_90": item.get("home_goals_90"),
            "away_goals_90": item.get("away_goals_90"),
            "outcome_numeric": outcome_num,
            "pnl_units": round(pnl_units, 4),
            "closing_novig_odds": closing_odds,
            "closing_novig_prob": closing_prob,
            "clv_pct": clv_pct,
            "brier_score": brier,
            "post_match_xg": post_xg,
        }

        xg_suffix = ""
        if isinstance(post_xg, dict) and post_xg.get("xg_home") is not None and post_xg.get("xg_away") is not None:
            xg_suffix = f" [Match xG: {post_xg['xg_home']:.2f} - {post_xg['xg_away']:.2f}]"

        opt_flag = is_optional_bet(bet)
        tier_prefix = "[OPTIONAL TRACK] " if opt_flag else ""
        lesson = item.get("lesson")
        if not lesson:
            if status == "VOID":
                lesson = f"{tier_prefix}Match voided/pushed; stake refunded, excluded from Brier calibration."
            elif clv_pct is not None and clv_pct > 0:
                lesson = (
                    f"{tier_prefix}Positive process (+{clv_pct:.2f}% No-Vig CLV vs closing {closing_odds:.2f}); "
                    + ("variance aligned with edge." if status == "WON" else "short-term variance against positive CLV process.")
                    + xg_suffix
                )
            elif clv_pct is not None:
                lesson = (
                    f"{tier_prefix}Negative closing line value ({clv_pct:.2f}% CLV vs closing {closing_odds:.2f}); "
                    + "review pre-match pricing assumptions."
                    + xg_suffix
                )
            else:
                lesson = f"{tier_prefix}Settled without Pinnacle closing quote; track liquidity coverage." + xg_suffix

        bet.setdefault("agent_notes", {})["agent4_audit"] = {
            "closing_novig_odds": closing_odds,
            "clv_pct": clv_pct,
            "brier_score": brier,
            "post_match_xg": post_xg,
            "lesson": lesson,
        }

        newly_settled.append(bet)
        if opt_flag:
            newly_settled_optional.append(bet)
        else:
            # Update official bankroll ONLY for STANDARD (official) picks
            ledger["bankroll"]["current"] = round(float(ledger["bankroll"]["current"]) + pnl_units, 4)
            refresh_bankroll_state(ledger, rules)
            newly_settled_official.append(bet)

    # Refresh OFFICIAL metrics (STANDARD bets only — OPTIONAL picks excluded)
    official_bets = [b for b in ledger["bets"] if not is_optional_bet(b)]
    non_void_all = [b for b in official_bets if b.get("status") in ("WON", "LOST")]
    clvs_all = [
        float(b["settlement"]["clv_pct"])
        for b in non_void_all
        if (b.get("settlement") or {}).get("clv_pct") is not None
    ]
    briers_all = [
        float(b["settlement"]["brier_score"])
        for b in non_void_all
        if (b.get("settlement") or {}).get("brier_score") is not None
    ]
    avg_clv_all = round(sum(clvs_all) / len(clvs_all), 3) if clvs_all else None
    avg_brier_all = round(sum(briers_all) / len(briers_all), 4) if briers_all else None

    if newly_settled_official:
        ledger.setdefault("bankroll_history", []).append(
            {
                "timestamp_eet": now_iso,
                "date": now_iso[:10],
                "bankroll": round(ledger["bankroll"]["current"], 2),
                "peak": round(ledger["bankroll"]["peak"], 2),
                "cumulative_pnl": round(ledger["bankroll"]["current"] - ledger["bankroll"]["starting"], 2),
                "cumulative_clv_pct": avg_clv_all if avg_clv_all is not None else 0.0,
                "settled_count": len(non_void_all),
                "label": f"Audit ({len(newly_settled_official)} settled)",
            }
        )

    # Refresh SEPARATE OPTIONAL statistics
    optional_stats = compute_optional_stats(ledger["bets"])
    ledger["optional_stats"] = optional_stats

    # Anti-Overfitting Self-Improvement Protocol (OFFICIAL CORE)
    ao = rules.get("anti_overfitting", {})
    min_any_change = int(ao.get("min_settled_bets_before_any_change", 20))
    min_seg_bets = int(ao.get("min_segment_bets_for_restriction", 20))
    neg_clv_restrict = float(ao.get("negative_clv_restrict_threshold_pct", -0.5))
    neg_clv_blacklist = float(ao.get("negative_clv_blacklist_threshold_pct", -1.5))
    min_upscale_bets = int(ao.get("min_total_bets_for_kelly_upscale", 50))
    pos_clv_upscale = float(ao.get("positive_clv_upscale_threshold_pct", 1.5))
    max_brier_upscale = float(ao.get("max_brier_for_kelly_upscale", 0.23))
    kelly_step = float(ao.get("kelly_upscale_step", 0.025))
    max_kelly = float(rules.get("max_kelly_multiplier", 0.35))
    restricted_ev = float(rules.get("restricted_min_ev_pct", 3.5))

    segments = compute_segment_metrics(official_bets)
    diffs: List[Dict[str, Any]] = []

    if len(non_void_all) >= min_any_change:
        # 1. League-level CLV audit (Official only)
        for league_name, stats in segments["by_league"].items():
            n_seg = stats["settled_non_void"]
            seg_clv = stats["avg_clv_pct"]
            if n_seg < min_seg_bets or seg_clv is None:
                continue

            bl_list = rules.setdefault("blacklisted_leagues", [])
            rs_list = rules.setdefault("restricted_leagues", [])
            lg_ov = rules.setdefault("league_overrides", {})

            if seg_clv < neg_clv_blacklist and league_name not in bl_list:
                bl_list.append(league_name)
                if league_name in rs_list:
                    rs_list.remove(league_name)
                lg_ov[league_name] = {"status": "BLACKLISTED", "min_ev_pct": None}
                diffs.append(
                    {
                        "scope": "league",
                        "target": league_name,
                        "action": "BLACKLISTED",
                        "reason": f"Avg No-Vig CLV {seg_clv:+.2f}% < {neg_clv_blacklist:+.1f}% over {n_seg} official settled bets.",
                    }
                )
            elif seg_clv < neg_clv_restrict and league_name not in rs_list and league_name not in bl_list:
                rs_list.append(league_name)
                lg_ov[league_name] = {"status": "RESTRICTED", "min_ev_pct": restricted_ev}
                diffs.append(
                    {
                        "scope": "league",
                        "target": league_name,
                        "action": "RESTRICTED",
                        "new_min_ev_pct": restricted_ev,
                        "reason": f"Avg No-Vig CLV {seg_clv:+.2f}% < {neg_clv_restrict:+.1f}% over {n_seg} official settled bets; min EV raised to +{restricted_ev:.1f}%.",
                    }
                )

        # 2. Market-level CLV audit (Official only)
        for market_name, stats in segments["by_market"].items():
            n_seg = stats["settled_non_void"]
            seg_clv = stats["avg_clv_pct"]
            if n_seg < min_seg_bets or seg_clv is None:
                continue

            bl_m = rules.setdefault("blacklisted_markets", [])
            rs_m = rules.setdefault("restricted_markets", [])
            mk_ov = rules.setdefault("market_overrides", {})

            if seg_clv < neg_clv_blacklist and market_name not in bl_m:
                bl_m.append(market_name)
                if market_name in rs_m:
                    rs_m.remove(market_name)
                mk_ov[market_name] = {"status": "BLACKLISTED", "min_ev_pct": None}
                diffs.append(
                    {
                        "scope": "market",
                        "target": market_name,
                        "action": "BLACKLISTED",
                        "reason": f"Avg No-Vig CLV {seg_clv:+.2f}% < {neg_clv_blacklist:+.1f}% over {n_seg} official settled bets.",
                    }
                )
            elif seg_clv < neg_clv_restrict and market_name not in rs_m and market_name not in bl_m:
                rs_m.append(market_name)
                mk_ov[market_name] = {"status": "RESTRICTED", "min_ev_pct": restricted_ev}
                diffs.append(
                    {
                        "scope": "market",
                        "target": market_name,
                        "action": "RESTRICTED",
                        "new_min_ev_pct": restricted_ev,
                        "reason": f"Avg No-Vig CLV {seg_clv:+.2f}% < {neg_clv_restrict:+.1f}% over {n_seg} official settled bets; min EV raised to +{restricted_ev:.1f}%.",
                    }
                )

        # 3. Global Kelly scaling on 50+ official bets with proven positive CLV & Brier calibration
        if (
            len(non_void_all) >= min_upscale_bets
            and avg_clv_all is not None
            and avg_brier_all is not None
            and avg_clv_all > pos_clv_upscale
            and avg_brier_all <= max_brier_upscale
            and not ledger["bankroll"]["circuit_breaker_active"]
        ):
            mean_pred = sum(float(b["fair_prob"]) for b in non_void_all) / len(non_void_all)
            mean_out = sum(float(b["settlement"]["outcome_numeric"]) for b in non_void_all) / len(non_void_all)
            calib_err = abs(mean_pred - mean_out)
            cur_base_kelly = float(rules.get("base_kelly_multiplier", 0.25))
            if calib_err <= 0.04 and cur_base_kelly < max_kelly:
                new_kelly = round(min(max_kelly, cur_base_kelly + kelly_step), 4)
                rules["base_kelly_multiplier"] = new_kelly
                refresh_bankroll_state(ledger, rules)
                diffs.append(
                    {
                        "scope": "portfolio",
                        "target": "base_kelly_multiplier",
                        "action": "UPSCALE",
                        "old_value": cur_base_kelly,
                        "new_value": new_kelly,
                        "reason": (
                            f"Proven edge over {len(non_void_all)} official bets: Avg CLV +{avg_clv_all:.2f}% > +{pos_clv_upscale:.1f}%, "
                            f"Brier {avg_brier_all:.4f} <= {max_brier_upscale:.2f}, calibration drift {calib_err:.3f} <= 0.04."
                        ),
                    }
                )

    # Separate Optional-Tier Self-Improvement Protocol (>= 20 settled optional bets; never mutates official rules)
    opt_diffs: List[Dict[str, Any]] = []
    opt_rules = rules.setdefault(
        "optional_rules",
        {
            "min_ev_pct_fallback": 0.5,
            "max_stake_units": 0.95,
            "fallback_max_stake_units": 0.75,
            "blacklisted_optional_leagues": [],
        },
    )
    if optional_stats["settled_non_void"] >= min_any_change:
        opt_clv = optional_stats.get("avg_clv_pct")
        cur_fb_ev = float(opt_rules.get("min_ev_pct_fallback", 0.5))
        if opt_clv is not None and opt_clv < neg_clv_restrict and cur_fb_ev < 1.5:
            new_fb_ev = round(min(1.5, cur_fb_ev + 0.25), 2)
            opt_rules["min_ev_pct_fallback"] = new_fb_ev
            opt_diffs.append(
                {
                    "scope": "optional_portfolio",
                    "target": "optional_rules.min_ev_pct_fallback",
                    "action": "TIGHTEN_EV",
                    "old_value": cur_fb_ev,
                    "new_value": new_fb_ev,
                    "reason": (
                        f"Optional track Avg CLV {opt_clv:+.2f}% < {neg_clv_restrict:+.1f}% over "
                        f"{optional_stats['settled_non_void']} optional bets; raising optional fallback EV floor to +{new_fb_ev:.2f}%."
                    ),
                }
            )
        opt_bl = opt_rules.setdefault("blacklisted_optional_leagues", [])
        for lg_name, lg_st in (optional_stats.get("by_league") or {}).items():
            if lg_st["settled_non_void"] >= min_seg_bets and lg_st["avg_clv_pct"] is not None:
                if lg_st["avg_clv_pct"] < neg_clv_blacklist and lg_name not in opt_bl:
                    opt_bl.append(lg_name)
                    opt_diffs.append(
                        {
                            "scope": "optional_league",
                            "target": lg_name,
                            "action": "OPTIONAL_BLACKLISTED",
                            "reason": (
                                f"Optional track Avg CLV {lg_st['avg_clv_pct']:+.2f}% < {neg_clv_blacklist:+.1f}% "
                                f"over {lg_st['settled_non_void']} optional bets."
                            ),
                        }
                    )

    if diffs:
        old_ver = rules_doc.get("current_version", "vigzero_v1.0")
        new_ver = _bump_version(old_ver)
        rules_doc["current_version"] = new_ver
        rules_doc["last_audit_eet"] = now_iso
        ledger["model_version"] = new_ver
        summary_parts = [f"{d['target']} -> {d['action']}" for d in diffs]
        rules_doc.setdefault("changelog", []).append(
            {
                "version": new_ver,
                "timestamp_eet": now_iso,
                "author": "Agent 4 (Quant Auditor)",
                "change_type": "SELF_IMPROVEMENT",
                "summary": f"Automated CLV/Brier rule update ({old_ver} → {new_ver}): " + "; ".join(summary_parts),
                "metrics_snapshot": {
                    "total_settled": len(non_void_all),
                    "avg_clv_pct": avg_clv_all,
                    "avg_brier": avg_brier_all,
                    "bankroll": round(ledger["bankroll"]["current"], 2),
                },
                "diffs": diffs,
            }
        )

    if opt_diffs:
        cur_ver = rules_doc.get("current_version", "vigzero_v1.0")
        rules_doc["last_audit_eet"] = now_iso
        opt_summary = [f"{d['target']} -> {d['action']}" for d in opt_diffs]
        rules_doc.setdefault("changelog", []).append(
            {
                "version": f"{cur_ver}-opt",
                "timestamp_eet": now_iso,
                "author": "Agent 4 (Optional Track Auditor)",
                "change_type": "OPTIONAL_SELF_IMPROVEMENT",
                "summary": "Separate Optional-Track calibration update: " + "; ".join(opt_summary),
                "metrics_snapshot": {
                    "optional_settled": optional_stats["settled_non_void"],
                    "optional_avg_clv_pct": optional_stats["avg_clv_pct"],
                    "optional_avg_brier": optional_stats["avg_brier"],
                    "optional_pnl_units": optional_stats["pnl_units"],
                },
                "diffs": opt_diffs,
            }
        )

    if not diffs and not opt_diffs:
        rules_doc["last_audit_eet"] = now_iso

    ledger["last_sync_eet"] = now_iso

    return {
        "newly_settled_count": len(newly_settled),
        "newly_settled_official_count": len(newly_settled_official),
        "newly_settled_optional_count": len(newly_settled_optional),
        "total_settled_non_void": len(non_void_all),
        "avg_clv_pct": avg_clv_all,
        "avg_brier": avg_brier_all,
        "bankroll": copy.deepcopy(ledger["bankroll"]),
        "optional_stats": copy.deepcopy(optional_stats),
        "rule_changes": diffs,
        "optional_rule_changes": opt_diffs,
        "model_version": rules_doc["current_version"],
        "segments": segments,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="VIGZERO Quant Risk & Agent 4 Audit Engine")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_risk = sub.add_parser("apply-risk", help="Apply Agent 3 guardrails to proposals JSON and commit to ledger")
    p_risk.add_argument("--proposals", required=True, help="Path to JSON file containing list of proposals")
    p_risk.add_argument("--pass-mode", choices=["early", "final"], default="final")
    p_risk.add_argument("--commit", action="store_true", help="Write approved bets to betting_ledger.json")

    p_audit = sub.add_parser("audit", help="Run Agent 4 grading & anti-overfitting self-improvement")
    p_audit.add_argument("--settlements", required=True, help="Path to settlement_input.json")
    p_audit.add_argument("--commit", action="store_true", help="Persist updated ledger and rules_changelog.json")

    args = parser.parse_args()
    ledger = load_json(LEDGER_PATH)
    rules_doc = load_json(CHANGELOG_PATH)

    if args.cmd == "apply-risk":
        raw = load_json(Path(args.proposals))
        proposals = raw.get("proposals", raw) if isinstance(raw, dict) else raw
        approved, rejected = evaluate_and_size_slate(proposals, ledger, rules_doc, pass_mode=args.pass_mode)
        if args.commit and approved:
            commit_approved_bets(ledger, approved)
            save_json(LEDGER_PATH, ledger)
        print(
            json.dumps(
                {
                    "approved_count": len(approved),
                    "rejected_count": len(rejected),
                    "approved": [
                        {
                            "id": b["id"],
                            "match": f"{b['home_team']} vs {b['away_team']}",
                            "selection": b["selection"],
                            "odds": b["odds"],
                            "ev_pct": b["ev_pct"],
                            "stake_units": b["stake_units"],
                            "stake_pct": b["stake_pct"],
                            "status": b["status"],
                        }
                        for b in approved
                    ],
                    "rejected": rejected,
                },
                indent=2,
            )
        )
        return 0

    if args.cmd == "audit":
        raw = load_json(Path(args.settlements))
        items = raw.get("ready_to_settle", raw) if isinstance(raw, dict) else raw
        report = run_agent4_audit(ledger, rules_doc, items)
        if args.commit:
            save_json(LEDGER_PATH, ledger)
            save_json(CHANGELOG_PATH, rules_doc)
        print(json.dumps(report, indent=2))
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
