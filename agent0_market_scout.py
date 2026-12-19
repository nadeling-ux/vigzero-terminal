#!/usr/bin/env python3
"""
VIGZERO // SYNDICATE TERMINAL — Agent 0: Market & Line-Movement Scout
=====================================================================
Pulls 100% of daily senior soccer fixtures and sharp bookmaker odds
(Pinnacle priority with sharp fallback) from API-Football v3, enforces
exclusion filters (youth, reserves, amateur, women's, friendlies),
computes power No-Vig probabilities, snapshots 12:30 EET lines in
odds_snapshots.json, calculates 17:30 EET steam/drift, and fetches
final 90-minute scores + closing Pinnacle No-Vig odds for settlement.

Usage:
  python3 agent0_market_scout.py --mode early [--date YYYY-MM-DD]
  python3 agent0_market_scout.py --mode final [--date YYYY-MM-DD]
  python3 agent0_market_scout.py --mode settle
  python3 agent0_market_scout.py --mode healthcheck
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

SOFIA_TZ = ZoneInfo("Europe/Sofia")
REPO_ROOT = Path(__file__).resolve().parent
LEDGER_PATH = REPO_ROOT / "betting_ledger.json"
SNAPSHOTS_PATH = REPO_ROOT / "odds_snapshots.json"
CHANGELOG_PATH = REPO_ROOT / "rules_changelog.json"
RUNTIME_DIR = REPO_ROOT / "runtime"

# API-Football v3 endpoints & bookmaker IDs
DEFAULT_API_BASE = "https://v3.football.api-sports.io"
PINNACLE_BOOKMAKER_ID = 4

# Ordered bookmaker preference (Pinnacle strictly first; sharp fallbacks next)
BOOKMAKER_PRIORITY = [
    ("pinnacle", True),
    ("sbobet", False),
    ("marathonbet", False),
    ("bet365", False),
    ("1xbet", False),
    ("betfair", False),
    ("william hill", False),
    ("unibet", False),
    ("bwin", False),
    ("888sport", False),
    ("nordicbet", False),
]

# Allowed single markets only (parlays/props strictly forbidden)
TARGET_MARKET_MAP = {
    1: "1X2",
    "match winner": "1X2",
    4: "Asian Handicap",
    "asian handicap": "Asian Handicap",
    5: "Over/Under",
    "goals over/under": "Over/Under",
}

MIN_DECIMAL_ODDS = 1.80

# Exclusion patterns (case-insensitive)
LEAGUE_EXCLUSION_PATTERNS = [
    # Youth (U15-U23, academies, juniors)
    r"\bu[- ]?(?:1[4-9]|2[0-3])\b",
    r"\bunder[- ]?(?:1[4-9]|2[0-3])\b",
    r"\bsub[- ]?(?:1[4-9]|2[0-3])\b",
    r"\byouth\b",
    r"\bprimavera\b",
    r"\bjunior(?:es|s)?\b",
    r"\bjuvenil\b",
    r"\bespoirs\b",
    r"\bacademy\b",
    r"\bnextgen\b",
    # Reserves & development
    r"\breserves?\b",
    r"\bdevelopment\b",
    r"\b2nd\s+team\b",
    # Amateur / non-pro / university
    r"\bamateur\b",
    r"\bnon[- ]?league\b",
    r"\bregional\b",
    r"\buniversity\b",
    r"\bcollege\b",
    r"\bstudent\b",
    r"\boberliga\b",
    r"\blandesliga\b",
    r"\bverbandsliga\b",
    # Women's soccer
    r"\bwomen(?:'s)?\b",
    r"\bwoman\b",
    r"\bw-?league\b",
    r"\bnwsl\b",
    r"\bwsl\b",
    r"\bf[eé]minin[ea]?\b",
    r"\bfemenin[ao]\b",
    r"\bfrauen\b",
    r"\bdamen\b",
    r"\bkvinner\b",
    r"\bdamallsvenskan\b",
    r"\bkvindeliga\b",
    r"\bwe league\b",
    r"\bgirls\b",
    r"\(w\)",
    # Friendlies & exhibitions
    r"\bfriendl(?:y|ies)\b",
    r"\bexhibition\b",
    r"\btest\s+match\b",
    r"\bclub\s+friendl(?:y|ies)\b",
]

TEAM_EXCLUSION_PATTERNS = [
    r"\bu[- ]?(?:1[4-9]|2[0-3])\b",
    r"\bunder[- ]?(?:1[4-9]|2[0-3])\b",
    r"\bsub[- ]?(?:1[4-9]|2[0-3])\b",
    r"\breserves?\b",
    r"\(r\)\b",
    r"\(w\)\b",
    r"\bwomen\b",
    r"\bf[eé]minin[ea]?\b",
    r"\bfemenin[ao]\b",
    r"\bfrauen\b",
    r"\bjong\s+",
    r"\s+ii$",
    r"\s+iii$",
    r"\s+b$",
    r"\s+w$",
]

_LEAGUE_RE = [re.compile(p, re.IGNORECASE) for p in LEAGUE_EXCLUSION_PATTERNS]
_TEAM_RE = [re.compile(p, re.IGNORECASE) for p in TEAM_EXCLUSION_PATTERNS]

# High-liquidity senior competitions (when paired with Pinnacle pricing)
SHARP_LEAGUE_IDS = {
    2, 3, 848,  # UCL, UEL, UECL
    39, 40, 41, 42, 45, 48,  # England Premier, Championship, L1, L2, FA Cup, EFL Cup
    140, 141, 143,  # Spain La Liga, Segunda, Copa del Rey
    135, 136, 137,  # Italy Serie A, Serie B, Coppa Italia
    78, 79, 81,  # Germany Bundesliga, 2. Bundesliga, DFB Pokal
    61, 62, 66,  # France Ligue 1, Ligue 2, Coupe de France
    88, 89,  # Netherlands Eredivisie, Eerste Divisie
    94,  # Portugal Primeira Liga
    144,  # Belgium Pro League
    203,  # Turkey Super Lig
    179,  # Scotland Premiership
    253,  # USA MLS
    71, 72,  # Brazil Serie A/B
    128,  # Argentina Liga Profesional
    262,  # Mexico Liga MX
    98,  # Japan J1 League
    292,  # South Korea K League 1
    188,  # Australia A-League
    207,  # Switzerland Super League
    218,  # Austria Bundesliga
    119,  # Denmark Superliga
    103,  # Norway Eliteserien
    113,  # Sweden Allsvenskan
    197,  # Greece Super League
    106,  # Poland Ekstraklasa
    345,  # Czech First League
    172,  # Bulgaria First League
    283,  # Romania Liga I
    210,  # Croatia HNL
    1, 4, 5, 9, 32, 34,  # Major Senior Internationals (WC, Euro, Nations League, Copa America, Qualifiers)
}


def now_sofia() -> datetime:
    return datetime.now(SOFIA_TZ)


def iso_sofia(dt: Optional[datetime] = None) -> str:
    return (dt or now_sofia()).isoformat(timespec="seconds")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    tmp.replace(path)


def is_excluded_fixture(
    league_name: str,
    home_team: str,
    away_team: str,
    league_type: str = "",
) -> Tuple[bool, Optional[str]]:
    """Return (excluded, reason) for youth, reserves, amateur, women's, or friendly fixtures."""
    league_text = f"{league_name or ''} {league_type or ''}".strip()
    for pattern in _LEAGUE_RE:
        if pattern.search(league_text):
            return True, f"Excluded league pattern ({pattern.pattern}): {league_name}"

    for team in (home_team or "", away_team or ""):
        for pattern in _TEAM_RE:
            if pattern.search(team.strip()):
                return True, f"Excluded team pattern ({pattern.pattern}): {team}"

    return False, None


def compute_novig_probabilities(odds_map: Dict[str, float]) -> Tuple[Dict[str, float], float]:
    """
    Compute exact No-Vig implied probabilities using the Power De-Vig method
    (solves sum((1 / o_i)^k) = 1 via bisection), which accurately accounts for
    favorite-longshot bias in soccer markets. Falls back to multiplicative
    normalization if raw implied sum <= 1.0 or degenerate.

    Returns:
      (novig_probs_dict, margin_pct)
    """
    valid = {k: float(v) for k, v in odds_map.items() if v and float(v) > 1.0}
    if len(valid) < 2:
        return {}, 0.0

    raw = {k: 1.0 / v for k, v in valid.items()}
    total_raw = sum(raw.values())
    margin_pct = round((total_raw - 1.0) * 100.0, 3)

    if total_raw <= 1.000001:
        # Zero-vig or arb book: simple normalization
        probs = {k: round(q / total_raw, 6) for k, q in raw.items()}
        return probs, margin_pct

    # Solve f(k) = sum(q_i ** k) - 1 = 0 on k in [1.0, 20.0]
    lo, hi = 1.0, 20.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        val = sum(q ** mid for q in raw.values())
        if val > 1.0:
            lo = mid
        else:
            hi = mid
    k_exp = 0.5 * (lo + hi)
    powered = {k: (q ** k_exp) for k, q in raw.items()}
    norm = sum(powered.values())
    if norm <= 0:
        probs = {k: round(q / total_raw, 6) for k, q in raw.items()}
    else:
        probs = {k: round(p / norm, 6) for k, p in powered.items()}
    return probs, margin_pct


def classify_line_movement(
    early_odds: Optional[float],
    final_odds: Optional[float],
    early_prob: Optional[float],
    final_prob: Optional[float],
) -> Dict[str, Any]:
    """Compute exact steam/drift metrics between 12:30 EET and 17:30 EET snapshots."""
    if not early_odds or not final_odds:
        return {
            "early_odds_1230": early_odds,
            "final_odds_1730": final_odds,
            "delta_odds": None,
            "implied_prob_shift_pct": None,
            "direction": "NO_EARLY_SNAPSHOT",
        }

    delta_odds = round(final_odds - early_odds, 4)
    if early_prob is not None and final_prob is not None:
        shift_pct = round((final_prob - early_prob) * 100.0, 3)
    else:
        shift_pct = round(((1.0 / final_odds) - (1.0 / early_odds)) * 100.0, 3)

    if shift_pct <= -2.5:
        direction = "HEAVY_STEAM_AGAINST"
    elif shift_pct <= -1.2 or delta_odds >= 0.06:
        direction = "STEAM_AGAINST"
    elif shift_pct >= 2.5:
        direction = "HEAVY_STEAM_FOR"
    elif shift_pct >= 1.2 or delta_odds <= -0.06:
        direction = "STEAM_FOR"
    else:
        direction = "STABLE"

    return {
        "early_odds_1230": round(early_odds, 4),
        "final_odds_1730": round(final_odds, 4),
        "delta_odds": delta_odds,
        "implied_prob_shift_pct": shift_pct,
        "direction": direction,
    }


class ApiFootballFatalError(RuntimeError):
    """Non-retryable API-Football error (invalid token, suspended account, daily quota reached)."""


class ApiFootballClient:
    """Thin resilient client for API-Football v3 (API-Sports direct or RapidAPI)."""

    def __init__(self, api_key: Optional[str] = None) -> None:
        self.api_key = (api_key or os.environ.get("API_FOOTBALL_KEY", "")).strip()
        self.rapidapi_host = os.environ.get("API_FOOTBALL_HOST", "").strip()
        if self.rapidapi_host:
            self.base_url = f"https://{self.rapidapi_host}/v3"
            self.headers = {
                "x-rapidapi-key": self.api_key,
                "x-rapidapi-host": self.rapidapi_host,
            }
        else:
            self.base_url = os.environ.get("API_FOOTBALL_BASE_URL", DEFAULT_API_BASE).rstrip("/")
            self.headers = {"x-apisports-key": self.api_key}
        self.session = requests.Session()
        self.session.headers.update(self.headers)
        self.min_interval_sec: float = 0.25
        self._last_request_ts: float = 0.0

    def ensure_key(self) -> None:
        if not self.api_key:
            raise ApiFootballFatalError(
                "API_FOOTBALL_KEY environment variable is not set. "
                "Configure API_FOOTBALL_KEY before running live API-Football queries."
            )

    def _pace(self) -> None:
        elapsed = time.monotonic() - self._last_request_ts
        if self._last_request_ts > 0 and elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)

    def get(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.ensure_key()
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        last_err: Optional[Exception] = None
        for attempt in range(3):
            self._pace()
            self._last_request_ts = time.monotonic()
            try:
                resp = self.session.get(url, params=params or {}, timeout=25)
                # Respect per-minute rate-limit headers from API-Sports
                rem_min = resp.headers.get("x-ratelimit-remaining")
                if rem_min is not None and rem_min.isdigit() and int(rem_min) <= 1:
                    time.sleep(62.0)

                if resp.status_code == 429:
                    time.sleep(62.0)
                    continue
                if resp.status_code in (401, 403):
                    raise ApiFootballFatalError(f"HTTP {resp.status_code} on {endpoint}: {resp.text[:300]}")
                resp.raise_for_status()
                payload = resp.json()
                errors = payload.get("errors")
                if errors:
                    err_keys = set(errors.keys()) if isinstance(errors, dict) else set()
                    if "rateLimit" in err_keys:
                        time.sleep(62.0)
                        continue
                    fatal_keys = {"token", "access", "requests", "plan", "subscription"}
                    if err_keys & fatal_keys:
                        raise ApiFootballFatalError(f"API-Football fatal error on {endpoint}: {errors}")
                    raise RuntimeError(f"API-Football error on {endpoint}: {errors}")
                return payload
            except ApiFootballFatalError:
                raise
            except Exception as exc:
                last_err = exc
                if attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
        raise RuntimeError(f"API-Football request failed for {endpoint}: {last_err}")

    def get_paginated(self, endpoint: str, params: Dict[str, Any], max_pages: int = 25) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        page = 1
        while page <= max_pages:
            page_params = dict(params)
            page_params["page"] = page
            payload = self.get(endpoint, page_params)
            chunk = payload.get("response", []) or []
            results.extend(chunk)
            paging = payload.get("paging", {}) or {}
            total_pages = int(paging.get("total", 1) or 1)
            if page >= total_pages:
                break
            page += 1
        return results

    def status(self) -> Dict[str, Any]:
        return self.get("status")

    def get_daily_fixtures(self, date_str: str) -> List[Dict[str, Any]]:
        payload = self.get("fixtures", {"date": date_str, "timezone": "Europe/Sofia"})
        return payload.get("response", []) or []

    def get_fixtures_by_ids(self, fixture_ids: List[int]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        # API-Football supports up to 20 hyphen-separated fixture IDs per call
        for i in range(0, len(fixture_ids), 20):
            batch = fixture_ids[i : i + 20]
            ids_param = "-".join(str(x) for x in batch)
            payload = self.get("fixtures", {"ids": ids_param, "timezone": "Europe/Sofia"})
            out.extend(payload.get("response", []) or [])
        return out

    def get_daily_odds(self, date_str: str, bookmaker_id: Optional[int] = None, max_pages: int = 30) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"date": date_str, "timezone": "Europe/Sofia"}
        if bookmaker_id is not None:
            params["bookmaker"] = bookmaker_id
        return self.get_paginated("odds", params, max_pages=max_pages)

    def get_league_daily_odds(
        self,
        date_str: str,
        league_id: int,
        season: int,
        bookmaker_id: Optional[int] = PINNACLE_BOOKMAKER_ID,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "date": date_str,
            "timezone": "Europe/Sofia",
            "league": league_id,
            "season": season,
        }
        if bookmaker_id is not None:
            params["bookmaker"] = bookmaker_id
        payload = self.get("odds", params)
        return payload.get("response", []) or []

    def get_fixture_odds(self, fixture_id: int) -> List[Dict[str, Any]]:
        payload = self.get("odds", {"fixture": fixture_id})
        return payload.get("response", []) or []


def select_best_bookmaker(bookmakers: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Select Pinnacle if present, otherwise pick the sharpest available fallback."""
    if not bookmakers:
        return None, False

    by_name = {(b.get("name") or "").strip().lower(): b for b in bookmakers}
    # Check exact ID 4 first for Pinnacle
    for bm in bookmakers:
        if bm.get("id") == PINNACLE_BOOKMAKER_ID or (bm.get("name") or "").strip().lower() == "pinnacle":
            return bm, True

    for name_key, is_pin in BOOKMAKER_PRIORITY:
        if name_key in by_name:
            return by_name[name_key], is_pin

    # Fallback: first bookmaker with at least one target market
    for bm in bookmakers:
        for bet in bm.get("bets", []) or []:
            if bet.get("id") in TARGET_MARKET_MAP or (bet.get("name") or "").strip().lower() in TARGET_MARKET_MAP:
                return bm, False
    return None, False


def _parse_float(value: Any) -> Optional[float]:
    try:
        v = float(value)
        return v if math.isfinite(v) and v > 1.0 else None
    except (TypeError, ValueError):
        return None


def _parse_ah_value(label: str) -> Optional[Tuple[str, float]]:
    """Parse API-Football Asian Handicap labels like 'Home -0.5' or 'Away +0.25'."""
    m = re.match(r"^\s*(Home|Away)\s*([+-]?\d+(?:\.\d+)?)\s*$", str(label), re.IGNORECASE)
    if not m:
        return None
    side = m.group(1).capitalize()
    line = float(m.group(2))
    return side, line


def _parse_ou_value(label: str) -> Optional[Tuple[str, float]]:
    """Parse API-Football Over/Under labels like 'Over 2.5' or 'Under 2.25'."""
    m = re.match(r"^\s*(Over|Under)\s*(\d+(?:\.\d+)?)\s*$", str(label), re.IGNORECASE)
    if not m:
        return None
    side = m.group(1).capitalize()
    line = float(m.group(2))
    return side, line


def extract_markets_from_bookmaker(
    bookmaker: Dict[str, Any],
    home_team: str,
    away_team: str,
) -> Dict[str, Any]:
    """
    Parse 1X2, Asian Handicap, and Over/Under markets from a single bookmaker entry,
    compute exact Power No-Vig probabilities for every complete market/line, and
    return both full market tables and qualifying >= 1.80 single selections.
    """
    markets: Dict[str, Any] = {
        "1X2": {},
        "Asian Handicap": {},
        "Over/Under": {},
    }
    qualifying_selections: List[Dict[str, Any]] = []

    for bet in bookmaker.get("bets", []) or []:
        bet_id = bet.get("id")
        bet_name = (bet.get("name") or "").strip().lower()
        canonical = TARGET_MARKET_MAP.get(bet_id) or TARGET_MARKET_MAP.get(bet_name)
        if not canonical:
            continue

        values = bet.get("values", []) or []

        if canonical == "1X2":
            raw_1x2: Dict[str, float] = {}
            for item in values:
                val = str(item.get("value") or "").strip()
                odd = _parse_float(item.get("odd"))
                if val in ("Home", "Draw", "Away") and odd:
                    raw_1x2[val] = odd
            if len(raw_1x2) == 3:
                probs, margin_pct = compute_novig_probabilities(raw_1x2)
                markets["1X2"] = {
                    "odds": raw_1x2,
                    "novig_probs": probs,
                    "margin_pct": margin_pct,
                }
                for side in ("Home", "Draw", "Away"):
                    odd = raw_1x2[side]
                    prob = probs[side]
                    if odd >= MIN_DECIMAL_ODDS:
                        sel_label = (
                            f"{home_team} (1X2)"
                            if side == "Home"
                            else (f"{away_team} (1X2)" if side == "Away" else "Draw (1X2)")
                        )
                        qualifying_selections.append(
                            {
                                "market_key": f"1X2::{side}",
                                "market_type": "1X2",
                                "side": side,
                                "line": None,
                                "selection": sel_label,
                                "odds": round(odd, 4),
                                "novig_prob": prob,
                                "novig_odds": round(1.0 / prob, 4),
                                "margin_pct": margin_pct,
                            }
                        )

        elif canonical == "Asian Handicap":
            home_lines: Dict[float, float] = {}
            away_lines: Dict[float, float] = {}
            for item in values:
                parsed = _parse_ah_value(item.get("value", ""))
                odd = _parse_float(item.get("odd"))
                if not parsed or not odd:
                    continue
                side, line = parsed
                if side == "Home":
                    home_lines[line] = odd
                else:
                    away_lines[line] = odd

            for h_line, h_odd in sorted(home_lines.items()):
                a_line = round(-h_line, 2)
                a_odd = away_lines.get(a_line)
                if a_odd is None and a_line == -0.0:
                    a_odd = away_lines.get(0.0)
                if not a_odd:
                    continue
                # Keep core soccer handicap band (-2.5 to +2.5)
                if abs(h_line) > 2.5:
                    continue
                line_key = f"{h_line:+.2f}".rstrip("0").rstrip(".") if h_line != 0 else "0"
                probs, margin_pct = compute_novig_probabilities({"Home": h_odd, "Away": a_odd})
                markets["Asian Handicap"][line_key] = {
                    "home_line": h_line,
                    "away_line": a_line,
                    "odds": {"Home": h_odd, "Away": a_odd},
                    "novig_probs": probs,
                    "margin_pct": margin_pct,
                }
                for side, s_line, s_odd, team_name in (
                    ("Home", h_line, h_odd, home_team),
                    ("Away", a_line, a_odd, away_team),
                ):
                    if s_odd >= MIN_DECIMAL_ODDS:
                        prob = probs[side]
                        fmt_line = f"{s_line:+.2f}".rstrip("0").rstrip(".") if s_line != 0 else "0.0"
                        qualifying_selections.append(
                            {
                                "market_key": f"AH::{side}::{s_line}",
                                "market_type": "Asian Handicap",
                                "side": side,
                                "line": s_line,
                                "selection": f"{team_name} {fmt_line} AH",
                                "odds": round(s_odd, 4),
                                "novig_prob": prob,
                                "novig_odds": round(1.0 / prob, 4),
                                "margin_pct": margin_pct,
                            }
                        )

        elif canonical == "Over/Under":
            over_lines: Dict[float, float] = {}
            under_lines: Dict[float, float] = {}
            for item in values:
                parsed = _parse_ou_value(item.get("value", ""))
                odd = _parse_float(item.get("odd"))
                if not parsed or not odd:
                    continue
                side, line = parsed
                if side == "Over":
                    over_lines[line] = odd
                else:
                    under_lines[line] = odd

            for line in sorted(set(over_lines.keys()) & set(under_lines.keys())):
                if line < 1.5 or line > 4.0:
                    continue
                o_odd = over_lines[line]
                u_odd = under_lines[line]
                probs, margin_pct = compute_novig_probabilities({"Over": o_odd, "Under": u_odd})
                line_key = f"{line:.2f}".rstrip("0").rstrip(".")
                markets["Over/Under"][line_key] = {
                    "line": line,
                    "odds": {"Over": o_odd, "Under": u_odd},
                    "novig_probs": probs,
                    "margin_pct": margin_pct,
                }
                for side, s_odd in (("Over", o_odd), ("Under", u_odd)):
                    if s_odd >= MIN_DECIMAL_ODDS:
                        prob = probs[side]
                        qualifying_selections.append(
                            {
                                "market_key": f"OU::{side}::{line}",
                                "market_type": "Over/Under",
                                "side": side,
                                "line": line,
                                "selection": f"{side} {line_key} Goals",
                                "odds": round(s_odd, 4),
                                "novig_prob": prob,
                                "novig_odds": round(1.0 / prob, 4),
                                "margin_pct": margin_pct,
                            }
                        )

    return {
        "bookmaker": bookmaker.get("name", "Unknown"),
        "bookmaker_id": bookmaker.get("id"),
        "markets": markets,
        "qualifying_selections": qualifying_selections,
    }


def determine_liquidity_tier(
    league_id: Optional[int],
    is_pinnacle: bool,
    markets: Dict[str, Any],
) -> str:
    """Classify match liquidity tier (sharp vs low_liquidity)."""
    if not is_pinnacle:
        return "low_liquidity"
    m_1x2 = markets.get("1X2") or {}
    margin = m_1x2.get("margin_pct")
    if league_id in SHARP_LEAGUE_IDS and (margin is None or margin <= 5.5):
        return "sharp"
    if margin is not None and margin <= 4.2:
        return "sharp"
    return "low_liquidity"


def run_slate_scan(mode: str, date_str: str) -> Dict[str, Any]:
    """
    Execute either the 12:30 EET ('early') or 17:30 EET ('final') market scan.
    - Fetches 100% of daily fixtures (1 API call).
    - Excludes youth, reserves, amateur, women's, and friendly matches.
    - Automatically adapts odds fetching to API-Football daily quota:
        * High-quota plans (>= 500/day): full global Pinnacle + fallback pagination.
        * Free/low-quota plans (< 500/day): league-targeted Pinnacle fetch across
          all active sharp & top senior leagues so both 12:30 and 17:30 passes +
          settlement fit cleanly inside the 100 requests/day budget.
    - Computes Power No-Vig probabilities and saves/compares snapshots in odds_snapshots.json.
    """
    client = ApiFootballClient()
    rules_doc = load_json(CHANGELOG_PATH, {})
    active_rules = rules_doc.get("active_rules", {})
    blacklisted_leagues = {x.lower() for x in active_rules.get("blacklisted_leagues", [])}
    restricted_leagues = {x.lower() for x in active_rules.get("restricted_leagues", [])}

    snapshots_doc = load_json(
        SNAPSHOTS_PATH,
        {"schema_version": "1.0", "timezone": "Europe/Sofia", "last_updated_eet": None, "snapshots": {}},
    )
    day_snaps = snapshots_doc.setdefault("snapshots", {}).setdefault(date_str, {})

    # Check daily API quota (free endpoint)
    limit_day = 100
    remaining_quota = 100
    st_resp = (client.status().get("response") or {}).get("requests") or {}
    limit_day = int(st_resp.get("limit_day") or 100)
    used_day = int(st_resp.get("current") or 0)
    remaining_quota = max(0, limit_day - used_day)
    # Free tier enforces 10 requests/minute -> strictly pace at 6.5s between calls
    if limit_day <= 200:
        client.min_interval_sec = 6.5

    fixtures_raw = client.get_daily_fixtures(date_str)
    now_dt = now_sofia()
    now_iso = iso_sofia(now_dt)

    # Pre-filter fixtures BEFORE pulling odds so we never waste quota on excluded/started matches
    eligible_items: List[Dict[str, Any]] = []
    excluded_count = 0
    started_skipped = 0
    blacklisted_skipped = 0
    league_buckets: Dict[Tuple[int, int], List[Dict[str, Any]]] = {}

    for item in fixtures_raw:
        fx = item.get("fixture") or {}
        lg = item.get("league") or {}
        teams = item.get("teams") or {}

        status_short = (fx.get("status") or {}).get("short", "")
        if status_short not in ("NS", "TBD"):
            started_skipped += 1
            continue

        kickoff_iso = fx.get("date", "")
        try:
            ko_dt = datetime.fromisoformat(kickoff_iso)
            if ko_dt <= now_dt + timedelta(minutes=10):
                started_skipped += 1
                continue
        except ValueError:
            pass

        league_name = lg.get("name") or ""
        country = lg.get("country") or ""
        league_id = lg.get("id")
        season = lg.get("season")
        league_type = lg.get("type") or ""
        home_team = (teams.get("home") or {}).get("name") or ""
        away_team = (teams.get("away") or {}).get("name") or ""

        excluded, _reason = is_excluded_fixture(league_name, home_team, away_team, league_type)
        if excluded:
            excluded_count += 1
            continue

        league_key_full = f"{country}: {league_name}".strip(": ")
        if league_name.lower() in blacklisted_leagues or league_key_full.lower() in blacklisted_leagues:
            blacklisted_skipped += 1
            continue

        eligible_items.append(item)
        if league_id and season:
            league_buckets.setdefault((int(league_id), int(season)), []).append(item)

    odds_by_fixture: Dict[int, List[Dict[str, Any]]] = {}
    api_odds_calls = 0

    if limit_day >= 500:
        # Full global pagination for paid API-Football tiers
        pinnacle_odds_raw = client.get_daily_odds(date_str, bookmaker_id=PINNACLE_BOOKMAKER_ID, max_pages=60)
        for entry in pinnacle_odds_raw:
            fid = (entry.get("fixture") or {}).get("id")
            if fid:
                odds_by_fixture[int(fid)] = entry.get("bookmakers", []) or []

        all_odds_raw = client.get_daily_odds(date_str, bookmaker_id=None, max_pages=60)
        for entry in all_odds_raw:
            fid = (entry.get("fixture") or {}).get("id")
            if fid and int(fid) not in odds_by_fixture:
                odds_by_fixture[int(fid)] = entry.get("bookmakers", []) or []
    else:
        # Quota-smart mode (Free 100 req/day, 10 req/min): prioritize all SHARP_LEAGUE_IDS first,
        # then top remaining senior leagues, keeping budget <= 20 calls per pass.
        budget = min(20, max(6, (remaining_quota // 2) - 4))
        ordered_leagues = sorted(
            league_buckets.items(),
            key=lambda kv: (
                0 if kv[0][0] in SHARP_LEAGUE_IDS else 1,
                -len(kv[1]),
            ),
        )
        for (lid, season), _bucket in ordered_leagues:
            if api_odds_calls >= budget:
                break
            try:
                entries = client.get_league_daily_odds(date_str, lid, season, bookmaker_id=PINNACLE_BOOKMAKER_ID)
                api_odds_calls += 1
                for entry in entries:
                    fid = (entry.get("fixture") or {}).get("id")
                    if fid:
                        odds_by_fixture[int(fid)] = entry.get("bookmakers", []) or []
                # Sharp fallback (Bet365 ID 8) for major sharp leagues if Pinnacle absent
                if not entries and lid in SHARP_LEAGUE_IDS and api_odds_calls < budget:
                    fb_entries = client.get_league_daily_odds(date_str, lid, season, bookmaker_id=8)
                    api_odds_calls += 1
                    for entry in fb_entries:
                        fid = (entry.get("fixture") or {}).get("id")
                        if fid and int(fid) not in odds_by_fixture:
                            odds_by_fixture[int(fid)] = entry.get("bookmakers", []) or []
            except ApiFootballFatalError:
                raise
            except Exception:
                continue

    qualifying_fixtures: List[Dict[str, Any]] = []
    no_odds_skipped = 0

    for item in eligible_items:
        fx = item.get("fixture") or {}
        lg = item.get("league") or {}
        teams = item.get("teams") or {}

        fixture_id = int(fx.get("id", 0) or 0)
        kickoff_iso = fx.get("date", "")
        league_name = lg.get("name") or ""
        country = lg.get("country") or ""
        league_id = lg.get("id")
        home_team = (teams.get("home") or {}).get("name") or ""
        away_team = (teams.get("away") or {}).get("name") or ""
        league_key_full = f"{country}: {league_name}".strip(": ")

        bookmakers = odds_by_fixture.get(fixture_id, [])
        best_bm, is_pinnacle = select_best_bookmaker(bookmakers)
        if not best_bm:
            no_odds_skipped += 1
            continue

        parsed = extract_markets_from_bookmaker(best_bm, home_team, away_team)
        if not parsed["qualifying_selections"]:
            no_odds_skipped += 1
            continue

        liquidity_tier = determine_liquidity_tier(league_id, is_pinnacle, parsed["markets"])
        is_restricted = (
            league_name.lower() in restricted_leagues
            or league_key_full.lower() in restricted_leagues
        )
        min_ev_required = (
            float(active_rules.get("restricted_min_ev_pct", 3.5))
            if is_restricted
            else (
                float(active_rules.get("min_ev_pct_sharp", 2.0))
                if liquidity_tier == "sharp"
                else float(active_rules.get("min_ev_pct_low_liquidity", 3.0))
            )
        )

        # Snapshot storage & line movement computation
        snap_entry = day_snaps.setdefault(
            str(fixture_id),
            {
                "fixture_id": fixture_id,
                "kickoff_eet": kickoff_iso,
                "home_team": home_team,
                "away_team": away_team,
                "league": league_name,
                "country": country,
                "league_id": league_id,
            },
        )

        selection_index = {
            sel["market_key"]: {
                "odds": sel["odds"],
                "novig_prob": sel["novig_prob"],
                "novig_odds": sel["novig_odds"],
            }
            for sel in parsed["qualifying_selections"]
        }

        if mode == "early":
            snap_entry["early_1230"] = {
                "captured_eet": now_iso,
                "bookmaker": parsed["bookmaker"],
                "is_pinnacle": is_pinnacle,
                "markets": parsed["markets"],
                "selections": selection_index,
            }
        else:
            snap_entry["final_1730"] = {
                "captured_eet": now_iso,
                "bookmaker": parsed["bookmaker"],
                "is_pinnacle": is_pinnacle,
                "markets": parsed["markets"],
                "selections": selection_index,
            }

        early_sels = (snap_entry.get("early_1230") or {}).get("selections", {})
        enriched_selections: List[Dict[str, Any]] = []
        for sel in parsed["qualifying_selections"]:
            mk = sel["market_key"]
            early_ref = early_sels.get(mk)
            if mode == "final":
                lm = classify_line_movement(
                    early_ref["odds"] if early_ref else None,
                    sel["odds"],
                    early_ref["novig_prob"] if early_ref else None,
                    sel["novig_prob"],
                )
            else:
                lm = {
                    "early_odds_1230": sel["odds"],
                    "final_odds_1730": None,
                    "delta_odds": 0.0,
                    "implied_prob_shift_pct": 0.0,
                    "direction": "BASELINE_1230",
                }
            sel_out = dict(sel)
            sel_out["line_movement"] = lm
            enriched_selections.append(sel_out)

        qualifying_fixtures.append(
            {
                "fixture_id": fixture_id,
                "kickoff_eet": kickoff_iso,
                "date_eet": date_str,
                "home_team": home_team,
                "away_team": away_team,
                "league": league_name,
                "country": country,
                "league_id": league_id,
                "bookmaker": parsed["bookmaker"],
                "is_pinnacle": is_pinnacle,
                "liquidity_tier": liquidity_tier,
                "league_status": "RESTRICTED" if is_restricted else "ACTIVE",
                "min_ev_required_pct": min_ev_required,
                "markets": parsed["markets"],
                "qualifying_selections": enriched_selections,
            }
        )

    # Sort priority: Pinnacle sharp first, then kickoff time
    qualifying_fixtures.sort(
        key=lambda x: (
            0 if x["is_pinnacle"] else 1,
            0 if x["liquidity_tier"] == "sharp" else 1,
            x["kickoff_eet"],
        )
    )

    snapshots_doc["last_updated_eet"] = now_iso
    save_json(SNAPSHOTS_PATH, snapshots_doc)

    slate = {
        "pass_mode": mode,
        "date_eet": date_str,
        "generated_eet": now_iso,
        "stats": {
            "total_api_fixtures": len(fixtures_raw),
            "excluded_non_senior_or_friendly": excluded_count,
            "skipped_already_started": started_skipped,
            "skipped_blacklisted_league": blacklisted_skipped,
            "skipped_no_qualifying_odds": no_odds_skipped,
            "qualifying_fixtures": len(qualifying_fixtures),
            "pinnacle_priced_fixtures": sum(1 for f in qualifying_fixtures if f["is_pinnacle"]),
            "api_odds_calls_used": api_odds_calls,
            "api_plan_daily_limit": limit_day,
        },
        "fixtures": qualifying_fixtures,
    }

    out_path = RUNTIME_DIR / f"slate_{mode}.json"
    save_json(out_path, slate)
    return slate


def _lookup_closing_novig(
    bet: Dict[str, Any],
    snapshots_doc: Dict[str, Any],
    client: Optional[ApiFootballClient] = None,
) -> Tuple[Optional[float], Optional[float]]:
    """
    Locate closing Pinnacle No-Vig odds & probability for a bet from
    odds_snapshots.json (preferring final_1730 over early_1230), or query
    API-Football as fallback.
    """
    fid_str = str(bet.get("fixture_id", ""))
    date_eet = bet.get("date_eet", "")
    market_key = bet.get("market_key")
    snaps = snapshots_doc.get("snapshots", {})

    day_entry = (snaps.get(date_eet) or {}).get(fid_str)
    if not day_entry:
        # Search across all dates in snapshots
        for d_map in snaps.values():
            if isinstance(d_map, dict) and fid_str in d_map:
                day_entry = d_map[fid_str]
                break

    if day_entry:
        for slot in ("closing", "final_1730", "early_1230"):
            slot_data = day_entry.get(slot)
            if not slot_data:
                continue
            sels = slot_data.get("selections", {})
            if market_key and market_key in sels:
                ref = sels[market_key]
                return ref.get("novig_odds"), ref.get("novig_prob")
            # Fallback match via market_type + side + line inside markets dict
            m_type = bet.get("market_type")
            side = bet.get("side")
            line = bet.get("line")
            mkts = slot_data.get("markets", {})
            if m_type == "1X2" and side in (mkts.get("1X2", {}).get("novig_probs") or {}):
                p = mkts["1X2"]["novig_probs"][side]
                return round(1.0 / p, 4), p
            if m_type == "Asian Handicap" and line is not None:
                for line_obj in (mkts.get("Asian Handicap") or {}).values():
                    if side == "Home" and line_obj.get("home_line") == line:
                        p = line_obj["novig_probs"]["Home"]
                        return round(1.0 / p, 4), p
                    if side == "Away" and line_obj.get("away_line") == line:
                        p = line_obj["novig_probs"]["Away"]
                        return round(1.0 / p, 4), p
            if m_type == "Over/Under" and line is not None:
                for line_obj in (mkts.get("Over/Under") or {}).values():
                    if line_obj.get("line") == line and side in (line_obj.get("novig_probs") or {}):
                        p = line_obj["novig_probs"][side]
                        return round(1.0 / p, 4), p

    # Live API fallback if no snapshot match
    if client and bet.get("fixture_id"):
        try:
            odds_resp = client.get_fixture_odds(int(bet["fixture_id"]))
            if odds_resp:
                bm, _is_pin = select_best_bookmaker(odds_resp[0].get("bookmakers", []) or [])
                if bm:
                    parsed = extract_markets_from_bookmaker(
                        bm, bet.get("home_team", ""), bet.get("away_team", "")
                    )
                    for sel in parsed["qualifying_selections"]:
                        if market_key and sel["market_key"] == market_key:
                            return sel["novig_odds"], sel["novig_prob"]
                        if (
                            sel["market_type"] == bet.get("market_type")
                            and sel["side"] == bet.get("side")
                            and sel["line"] == bet.get("line")
                        ):
                            return sel["novig_odds"], sel["novig_prob"]
        except Exception:
            pass

    return bet.get("pinnacle_novig_odds"), bet.get("pinnacle_novig_prob")


def run_settlement_fetch() -> Dict[str, Any]:
    """
    Fetch final 90-minute scores and closing Pinnacle No-Vig odds for all
    PENDING / PROVISIONAL bets whose matches have finished or been postponed.
    """
    ledger = load_json(LEDGER_PATH, {"bets": []})
    snapshots_doc = load_json(SNAPSHOTS_PATH, {"snapshots": {}})
    open_bets = [
        b for b in ledger.get("bets", [])
        if b.get("status") in ("PENDING", "PROVISIONAL") and b.get("fixture_id")
    ]

    if not open_bets:
        out = {
            "generated_eet": iso_sofia(),
            "open_bets_checked": 0,
            "ready_to_settle": [],
        }
        save_json(RUNTIME_DIR / "settlement_input.json", out)
        return out

    client = ApiFootballClient()
    fixture_ids = sorted({int(b["fixture_id"]) for b in open_bets})
    fixtures_data = client.get_fixtures_by_ids(fixture_ids)
    fx_map = {int((f.get("fixture") or {}).get("id", 0)): f for f in fixtures_data}

    ready: List[Dict[str, Any]] = []
    finished_codes = {"FT", "AET", "PEN"}
    void_codes = {"PST", "CANC", "ABD", "AWD", "WO"}

    for bet in open_bets:
        fid = int(bet["fixture_id"])
        fx_item = fx_map.get(fid)
        if not fx_item:
            continue
        fx_status = ((fx_item.get("fixture") or {}).get("status") or {}).get("short", "")
        if fx_status not in finished_codes and fx_status not in void_codes:
            continue

        score = fx_item.get("score") or {}
        ft = score.get("fulltime") or {}
        goals = fx_item.get("goals") or {}
        # Soccer 1X2 / AH / Totals settle on 90-minute regular time + stoppage time
        h_90 = ft.get("home") if ft.get("home") is not None else goals.get("home")
        a_90 = ft.get("away") if ft.get("away") is not None else goals.get("away")

        closing_odds, closing_prob = _lookup_closing_novig(bet, snapshots_doc, client=client)

        ready.append(
            {
                "bet_id": bet["id"],
                "fixture_id": fid,
                "match_status": fx_status,
                "home_goals_90": h_90,
                "away_goals_90": a_90,
                "final_score": f"{h_90}-{a_90}" if (h_90 is not None and a_90 is not None) else fx_status,
                "closing_novig_odds": closing_odds,
                "closing_novig_prob": closing_prob,
            }
        )

    out = {
        "generated_eet": iso_sofia(),
        "open_bets_checked": len(open_bets),
        "ready_to_settle": ready,
    }
    save_json(RUNTIME_DIR / "settlement_input.json", out)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="VIGZERO Agent 0 — Market & Line-Movement Scout")
    parser.add_argument(
        "--mode",
        choices=["early", "final", "settle", "healthcheck"],
        required=True,
        help="Execution mode: early (12:30 EET), final (17:30 EET), settle (fetch final scores/closing odds), healthcheck",
    )
    parser.add_argument(
        "--date",
        default=now_sofia().strftime("%Y-%m-%d"),
        help="Target date in YYYY-MM-DD (Europe/Sofia timezone). Defaults to today.",
    )
    args = parser.parse_args()

    if args.mode == "healthcheck":
        client = ApiFootballClient()
        if not client.api_key:
            print(json.dumps({"ok": False, "reason": "API_FOOTBALL_KEY_UNSET"}, indent=2))
            return 2
        status = client.status()
        resp = status.get("response") or {}
        print(
            json.dumps(
                {
                    "ok": True,
                    "account": (resp.get("account") or {}).get("email"),
                    "plan": (resp.get("subscription") or {}).get("plan"),
                    "requests": resp.get("requests"),
                },
                indent=2,
            )
        )
        return 0

    if args.mode in ("early", "final"):
        slate = run_slate_scan(args.mode, args.date)
        print(json.dumps(slate["stats"], indent=2))
        return 0

    if args.mode == "settle":
        res = run_settlement_fetch()
        print(
            json.dumps(
                {
                    "open_bets_checked": res["open_bets_checked"],
                    "ready_to_settle": len(res["ready_to_settle"]),
                },
                indent=2,
            )
        )
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
