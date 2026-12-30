#!/usr/bin/env python3
"""
VIGZERO // SYNDICATE TERMINAL — Agent 0: Market, Line-Movement & xG Scout
=========================================================================
Powered by TheStatsAPI (https://api.thestatsapi.com/api).
Authentication: Authorization: Bearer $THESTATSAPI_API_KEY

Capabilities:
  - Pulls daily senior soccer matches via GET /football/matches (date_from/date_to
    with Europe/Sofia utc_offset).
  - Enforces strict exclusion filters (youth U17–U23, reserves, amateur, women's,
    and friendly matches).
  - Fetches Pinnacle pre-match & closing odds (with sharp fallback: Betfair Exchange,
    Bet365, Paddy Power, BetMGM UK) for allowed single markets ONLY:
      * 1X2 (match_odds)
      * Asian Handicap (asian_handicap)
      * Over/Under (total_goals)
  - Computes Power No-Vig implied probabilities and filters selections to >= 1.80.
  - Enriches qualifying fixtures with team season xG & recent match xG whenever
    xg_available is true (for Agent 2 pricing).
  - Saves 12:00 EET baseline snapshots in odds_snapshots.json and calculates exact
    12:00 -> 18:00 Pinnacle line movement (steam / drift).
  - Fetches 90-minute regulation final scores, closing Pinnacle No-Vig odds, and
    post-match xG (when xg_available is true) for Agent 4 grading & CLV audit.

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

DEFAULT_API_BASE = "https://api.thestatsapi.com/api"
ODDS_BOOKMAKERS_QUERY = "pinnacle,betfair-exchange,bet365,paddy-power,betmgm-uk"

# Bookmaker priority order (Pinnacle strictly first; sharp exchange/books fallback)
BOOKMAKER_PRIORITY = [
    ("pinnacle", True),
    ("betfair exchange", False),
    ("betfair-exchange", False),
    ("bet365", False),
    ("paddy power", False),
    ("paddy-power", False),
    ("betmgm uk", False),
    ("betmgm-uk", False),
]

MIN_DECIMAL_ODDS = 1.80

# Exclusion patterns (case-insensitive)
LEAGUE_EXCLUSION_PATTERNS = [
    # Youth (U14-U23, academies, juniors)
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

# High-liquidity senior competitions (matched by normalized competition name)
SHARP_COMPETITION_NAMES = {
    "premier league",
    "championship",
    "league one",
    "league two",
    "fa cup",
    "efl cup",
    "carabao cup",
    "laliga",
    "la liga",
    "laliga2",
    "la liga 2",
    "segunda division",
    "copa del rey",
    "serie a",
    "serie b",
    "coppa italia",
    "bundesliga",
    "2. bundesliga",
    "dfb-pokal",
    "dfb pokal",
    "ligue 1",
    "ligue 2",
    "coupe de france",
    "eredivisie",
    "eerste divisie",
    "primeira liga",
    "liga portugal",
    "pro league",
    "jupiler pro league",
    "super lig",
    "süper lig",
    "premiership",
    "scottish premiership",
    "uefa champions league",
    "champions league",
    "uefa europa league",
    "europa league",
    "uefa conference league",
    "uefa europa conference league",
    "fifa world cup",
    "uefa euro",
    "uefa nations league",
    "copa america",
    "major league soccer",
    "mls",
    "brasileirao serie a",
    "serie a",
    "liga profesional",
    "liga mx",
    "j1 league",
    "k league 1",
    "a-league",
    "super league",
    "superliga",
    "eliteserien",
    "allsvenskan",
    "ekstraklasa",
    "first league",
    "parva liga",
}


def now_sofia() -> datetime:
    return datetime.now(SOFIA_TZ)


def iso_sofia(dt: Optional[datetime] = None) -> str:
    return (dt or now_sofia()).isoformat(timespec="seconds")


def sofia_utc_offset(date_str: Optional[str] = None) -> str:
    """Return Europe/Sofia UTC offset string ('+02:00' or '+03:00') for the given date."""
    if date_str:
        dt = datetime.fromisoformat(f"{date_str}T12:00:00").replace(tzinfo=SOFIA_TZ)
    else:
        dt = now_sofia()
    offset = dt.utcoffset() or timedelta(hours=2)
    total_mins = int(offset.total_seconds() // 60)
    sign = "+" if total_mins >= 0 else "-"
    total_mins = abs(total_mins)
    return f"{sign}{total_mins // 60:02d}:{total_mins % 60:02d}"


def utc_to_sofia_iso(utc_iso: str) -> str:
    if not utc_iso:
        return ""
    try:
        dt = datetime.fromisoformat(utc_iso.replace("Z", "+00:00"))
        return dt.astimezone(SOFIA_TZ).isoformat(timespec="seconds")
    except ValueError:
        return utc_iso


def compute_scan_window(
    date_str: str,
    overlap_minutes: int = 30,
    start_hour: int = 12,
    start_minute: int = 0,
) -> Tuple[datetime, datetime]:
    """
    Compute the DST-safe Europe/Sofia wall-clock scan window:
      [date_str HH:MM:00 Europe/Sofia, next_day (HH:MM + overlap_minutes) Europe/Sofia)

    Using explicit local wall-clock dates (instead of +24h) prevents a 1-hour blind spot on
    autumn DST fall-back days, and the 30-minute overlap past tomorrow's early scan guarantees
    that seam fixtures are never dropped by cloud-schedule jitter or the 10-minute pre-kickoff lock.
    """
    start_dt = datetime.fromisoformat(f"{date_str}T{start_hour:02d}:{start_minute:02d}:00").replace(tzinfo=SOFIA_TZ)
    next_date = (start_dt.date() + timedelta(days=1)).isoformat()
    end_anchor = datetime.fromisoformat(f"{next_date}T{start_hour:02d}:{start_minute:02d}:00").replace(tzinfo=SOFIA_TZ)
    end_dt = end_anchor + timedelta(minutes=overlap_minutes)
    return start_dt, end_dt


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
    country: str = "",
) -> Tuple[bool, Optional[str]]:
    """Return (excluded, reason) for youth, reserves, amateur, women's, or friendly fixtures."""
    league_text = f"{country or ''} {league_name or ''} {league_type or ''}".strip()
    for pattern in _LEAGUE_RE:
        if pattern.search(league_text):
            return True, f"Excluded league pattern ({pattern.pattern}): {league_text}"

    for team in (home_team or "", away_team or ""):
        for pattern in _TEAM_RE:
            if pattern.search(team.strip()):
                return True, f"Excluded team pattern ({pattern.pattern}): {team}"

    return False, None


def compute_novig_probabilities(odds_map: Dict[str, float]) -> Tuple[Dict[str, float], float]:
    """
    Compute exact No-Vig implied probabilities using the Power De-Vig method
    (solves sum((1 / o_i)^k) = 1 via bisection), accurately accounting for
    favorite-longshot bias in soccer markets.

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
        probs = {k: round(q / total_raw, 6) for k, q in raw.items()}
        return probs, margin_pct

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
    """Compute exact steam/drift metrics between 12:00 EET (or opening) and 18:00 EET snapshots."""
    if not early_odds or not final_odds:
        return {
            "early_odds_1200": early_odds,
            "final_odds_1800": final_odds,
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
        "early_odds_1200": round(early_odds, 4),
        "final_odds_1800": round(final_odds, 4),
        "delta_odds": delta_odds,
        "implied_prob_shift_pct": shift_pct,
        "direction": direction,
    }


class TheStatsApiFatalError(RuntimeError):
    """Non-retryable TheStatsAPI error (invalid key, revoked account, monthly quota exceeded)."""


class TheStatsApiClient:
    """
    Resilient client for TheStatsAPI (https://api.thestatsapi.com/api).
    Handles Bearer auth, pagination, and both X-RateLimit-* and X-Monthly-Quota-* headers.
    """

    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None) -> None:
        raw_key = (
            api_key
            or os.environ.get("THESTATSAPI_KEY", "")
            or os.environ.get("THESTATSAPI_API_KEY", "")
        ).strip().strip('"').strip("'")
        if raw_key.lower().startswith("bearer "):
            raw_key = raw_key[7:].strip()
        self.api_key = raw_key
        self.base_url = (base_url or os.environ.get("THESTATSAPI_BASE_URL", DEFAULT_API_BASE)).rstrip("/")
        self.session = requests.Session()
        if self.api_key:
            self.session.headers.update({"Authorization": f"Bearer {self.api_key}"})
        self.session.headers.update({"Accept": "application/json"})
        self.rate_limit_info: Dict[str, Any] = {}
        self.calls_made: int = 0

    def ensure_key(self) -> None:
        if not self.api_key:
            raise TheStatsApiFatalError(
                "THESTATSAPI_API_KEY environment variable is not set. "
                "Configure THESTATSAPI_API_KEY before running live TheStatsAPI queries."
            )

    def _capture_headers(self, headers: Any) -> None:
        def _int_hdr(name: str) -> Optional[int]:
            val = headers.get(name)
            try:
                return int(val) if val is not None else None
            except ValueError:
                return None

        self.rate_limit_info = {
            "minute_limit": _int_hdr("X-RateLimit-Limit"),
            "minute_remaining": _int_hdr("X-RateLimit-Remaining"),
            "minute_reset": _int_hdr("X-RateLimit-Reset"),
            "monthly_limit": _int_hdr("X-Monthly-Quota-Limit"),
            "monthly_remaining": _int_hdr("X-Monthly-Quota-Remaining"),
            "monthly_reset": _int_hdr("X-Monthly-Quota-Reset"),
        }

    def health(self) -> Dict[str, Any]:
        resp = self.session.get(f"{self.base_url}/health", timeout=15)
        resp.raise_for_status()
        return resp.json()

    def get(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        allow_404: bool = False,
        allow_409: bool = False,
    ) -> Optional[Dict[str, Any]]:
        self.ensure_key()
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        last_err: Optional[Exception] = None

        for attempt in range(3):
            # Pre-emptively pause if previous response reported 0 remaining in current minute window
            rem_min = self.rate_limit_info.get("minute_remaining")
            reset_ts = self.rate_limit_info.get("minute_reset")
            if rem_min is not None and rem_min <= 0 and reset_ts:
                wait_s = max(1.0, min(65.0, float(reset_ts) - time.time() + 1.0))
                time.sleep(wait_s)

            try:
                resp = self.session.get(url, params=params or {}, timeout=25)
                self.calls_made += 1
                self._capture_headers(resp.headers)

                if resp.status_code == 404 and allow_404:
                    return None
                if resp.status_code == 409 and allow_409:
                    return None

                if resp.status_code in (401, 403):
                    raise TheStatsApiFatalError(f"HTTP {resp.status_code} on {endpoint}: {resp.text[:300]}")

                if resp.status_code == 429:
                    code = ""
                    try:
                        code = (resp.json().get("error") or {}).get("code", "")
                    except Exception:
                        pass
                    if code == "USAGE_LIMIT_EXCEEDED":
                        raise TheStatsApiFatalError(f"TheStatsAPI monthly quota exhausted: {resp.text[:250]}")
                    retry_after = resp.headers.get("Retry-After")
                    wait_s = float(retry_after) if (retry_after and retry_after.replace(".", "", 1).isdigit()) else 60.0
                    time.sleep(min(65.0, max(1.0, wait_s)))
                    continue

                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code} on {endpoint}: {resp.text[:300]}")

                return resp.json()
            except TheStatsApiFatalError:
                raise
            except Exception as exc:
                last_err = exc
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))

        raise RuntimeError(f"TheStatsAPI request failed for {endpoint}: {last_err}")

    def get_paginated(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        per_page: int = 100,
        max_pages: int = 50,
    ) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        page = 1
        total_pages = 1
        pages_fetched = 0
        while page <= max_pages:
            p = dict(params or {})
            p["page"] = page
            p["per_page"] = per_page
            payload = self.get(endpoint, p)
            if not payload:
                break
            pages_fetched += 1
            chunk = payload.get("data") or []
            results.extend(chunk)
            meta = payload.get("meta") or {}
            total_pages = int(meta.get("total_pages") or 1)
            if page >= total_pages:
                break
            page += 1
        self.last_pagination_meta = {
            "endpoint": endpoint,
            "pages_fetched": pages_fetched,
            "total_pages": total_pages,
            "complete": pages_fetched >= total_pages,
        }
        return results

    def list_competitions(self) -> Dict[str, Dict[str, Any]]:
        comps = self.get_paginated("football/competitions", per_page=100, max_pages=25)
        return {c["id"]: c for c in comps if c.get("id")}

    def get_daily_matches(
        self,
        date_from: str,
        utc_offset: str,
        status: Optional[str] = "scheduled",
        date_to: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "date_from": date_from,
            "date_to": date_to or date_from,
            "utc_offset": utc_offset,
            "sort": "utc_date",
        }
        if status:
            params["status"] = status
        return self.get_paginated("football/matches", params=params, per_page=100, max_pages=50)

    def get_match(self, match_id: str) -> Optional[Dict[str, Any]]:
        payload = self.get(f"football/matches/{match_id}", allow_404=True)
        return (payload or {}).get("data")

    def get_match_odds(self, match_id: str, bookmaker: str = ODDS_BOOKMAKERS_QUERY) -> Optional[Dict[str, Any]]:
        params = {"bookmaker": bookmaker} if bookmaker else None
        payload = self.get(f"football/matches/{match_id}/odds", params=params, allow_404=True)
        return (payload or {}).get("data")

    def get_match_stats(self, match_id: str) -> Optional[Dict[str, Any]]:
        payload = self.get(f"football/matches/{match_id}/stats", allow_404=True, allow_409=True)
        return (payload or {}).get("data")

    def get_team_season_stats(self, team_id: str, season_id: str) -> Optional[Dict[str, Any]]:
        payload = self.get(
            f"football/teams/{team_id}/stats",
            params={"season_id": season_id},
            allow_404=True,
        )
        return (payload or {}).get("data")

    def get_team_injuries_suspensions(self, team_id: str) -> Optional[Dict[str, Any]]:
        payload = self.get(
            f"football/teams/{team_id}/injuries-suspensions",
            params={"current": "true"},
            allow_404=True,
        )
        return (payload or {}).get("data")

    def get_team_recent_finished_matches(self, team_id: str, limit: int = 5) -> List[Dict[str, Any]]:
        payload = self.get(
            "football/matches",
            params={
                "team_id": team_id,
                "status": "finished",
                "sort": "-utc_date",
                "per_page": limit,
            },
            allow_404=True,
        )
        return (payload or {}).get("data") or []


def _parse_float(value: Any) -> Optional[float]:
    try:
        v = float(value)
        return v if math.isfinite(v) and v > 1.0 else None
    except (TypeError, ValueError):
        return None


def _parse_line(value: Any) -> Optional[float]:
    try:
        v = float(str(value).strip())
        return round(v, 2) if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _extract_price(odds_val: Any, prefer: str = "last_seen") -> Optional[float]:
    if not isinstance(odds_val, dict):
        return _parse_float(odds_val)
    if prefer == "opening":
        return _parse_float(odds_val.get("opening")) or _parse_float(odds_val.get("last_seen"))
    return _parse_float(odds_val.get("last_seen")) or _parse_float(odds_val.get("opening"))


def select_best_bookmaker(bookmakers: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Select Pinnacle if present, otherwise pick the sharpest available fallback."""
    if not bookmakers:
        return None, False

    by_name: Dict[str, Dict[str, Any]] = {}
    for bm in bookmakers:
        name_low = (bm.get("bookmaker") or bm.get("name") or "").strip().lower()
        if name_low:
            by_name[name_low] = bm

    for key, is_pin in BOOKMAKER_PRIORITY:
        if key in by_name:
            bm = by_name[key]
            mkts = bm.get("markets") or {}
            if mkts.get("match_odds") or mkts.get("asian_handicap") or mkts.get("total_goals"):
                return bm, is_pin

    for bm in bookmakers:
        mkts = bm.get("markets") or {}
        if mkts.get("match_odds") or mkts.get("asian_handicap") or mkts.get("total_goals"):
            name_low = (bm.get("bookmaker") or "").strip().lower()
            return bm, (name_low == "pinnacle")
    return None, False


def extract_markets_from_bookmaker(
    bookmaker_entry: Dict[str, Any],
    home_team: str,
    away_team: str,
    price_field: str = "last_seen",
) -> Dict[str, Any]:
    """
    Parse 1X2 (match_odds), Asian Handicap (asian_handicap), and Over/Under (total_goals)
    from a TheStatsAPI bookmaker entry, compute exact Power No-Vig probabilities for every
    complete market/line, and return both full markets and qualifying >= 1.80 singles.
    """
    raw_markets = bookmaker_entry.get("markets") or {}
    markets: Dict[str, Any] = {
        "1X2": {},
        "Asian Handicap": {},
        "Over/Under": {},
    }
    qualifying_selections: List[Dict[str, Any]] = []

    # 1. 1X2 (match_odds)
    m_1x2 = raw_markets.get("match_odds") or {}
    if isinstance(m_1x2, dict):
        h_odd = _extract_price(m_1x2.get("home"), prefer=price_field)
        d_odd = _extract_price(m_1x2.get("draw"), prefer=price_field)
        a_odd = _extract_price(m_1x2.get("away"), prefer=price_field)
        if h_odd and d_odd and a_odd:
            raw_1x2 = {"Home": h_odd, "Draw": d_odd, "Away": a_odd}
            open_1x2 = {
                "Home": _extract_price(m_1x2.get("home"), prefer="opening"),
                "Draw": _extract_price(m_1x2.get("draw"), prefer="opening"),
                "Away": _extract_price(m_1x2.get("away"), prefer="opening"),
            }
            probs, margin_pct = compute_novig_probabilities(raw_1x2)
            markets["1X2"] = {
                "odds": raw_1x2,
                "opening_odds": open_1x2,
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
                            "opening_odds": open_1x2.get(side),
                            "novig_prob": prob,
                            "novig_odds": round(1.0 / prob, 4),
                            "margin_pct": margin_pct,
                        }
                    )

    # 2. Asian Handicap (asian_handicap: {home: {line: OddsValue}, away: {line: OddsValue}})
    m_ah = raw_markets.get("asian_handicap") or {}
    if isinstance(m_ah, dict):
        home_lines: Dict[float, Tuple[float, Optional[float]]] = {}
        away_lines: Dict[float, Tuple[float, Optional[float]]] = {}

        for line_str, ov in (m_ah.get("home") or {}).items():
            lf = _parse_line(line_str)
            odd = _extract_price(ov, prefer=price_field)
            if lf is not None and odd:
                home_lines[lf] = (odd, _extract_price(ov, prefer="opening"))

        for line_str, ov in (m_ah.get("away") or {}).items():
            lf = _parse_line(line_str)
            odd = _extract_price(ov, prefer=price_field)
            if lf is not None and odd:
                away_lines[lf] = (odd, _extract_price(ov, prefer="opening"))

        for h_line, (h_odd, h_open) in sorted(home_lines.items()):
            a_line = round(-h_line, 2)
            if a_line == -0.0:
                a_line = 0.0
            a_pair = away_lines.get(a_line)
            if not a_pair:
                continue
            a_odd, a_open = a_pair
            if abs(h_line) > 2.5:
                continue

            line_key = f"{h_line:+.2f}".rstrip("0").rstrip(".") if h_line != 0 else "0"
            probs, margin_pct = compute_novig_probabilities({"Home": h_odd, "Away": a_odd})
            markets["Asian Handicap"][line_key] = {
                "home_line": h_line,
                "away_line": a_line,
                "odds": {"Home": h_odd, "Away": a_odd},
                "opening_odds": {"Home": h_open, "Away": a_open},
                "novig_probs": probs,
                "margin_pct": margin_pct,
            }
            for side, s_line, s_odd, s_open, team_name in (
                ("Home", h_line, h_odd, h_open, home_team),
                ("Away", a_line, a_odd, a_open, away_team),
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
                            "opening_odds": s_open,
                            "novig_prob": prob,
                            "novig_odds": round(1.0 / prob, 4),
                            "margin_pct": margin_pct,
                        }
                    )

    # 3. Over/Under (total_goals: {line: {over: OddsValue, under: OddsValue}})
    m_ou = raw_markets.get("total_goals") or {}
    if isinstance(m_ou, dict):
        parsed_ou: Dict[float, Tuple[float, float, Optional[float], Optional[float]]] = {}
        for line_str, pair in m_ou.items():
            lf = _parse_line(line_str)
            if lf is None or not isinstance(pair, dict):
                continue
            o_odd = _extract_price(pair.get("over"), prefer=price_field)
            u_odd = _extract_price(pair.get("under"), prefer=price_field)
            if o_odd and u_odd:
                o_open = _extract_price(pair.get("over"), prefer="opening")
                u_open = _extract_price(pair.get("under"), prefer="opening")
                parsed_ou[lf] = (o_odd, u_odd, o_open, u_open)

        for line, (o_odd, u_odd, o_open, u_open) in sorted(parsed_ou.items()):
            if line < 1.5 or line > 4.0:
                continue
            probs, margin_pct = compute_novig_probabilities({"Over": o_odd, "Under": u_odd})
            line_key = f"{line:.2f}".rstrip("0").rstrip(".")
            markets["Over/Under"][line_key] = {
                "line": line,
                "odds": {"Over": o_odd, "Under": u_odd},
                "opening_odds": {"Over": o_open, "Under": u_open},
                "novig_probs": probs,
                "margin_pct": margin_pct,
            }
            for side, s_odd, s_open in (("Over", o_odd, o_open), ("Under", u_odd, u_open)):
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
                            "opening_odds": s_open,
                            "novig_prob": prob,
                            "novig_odds": round(1.0 / prob, 4),
                            "margin_pct": margin_pct,
                        }
                    )

    return {
        "bookmaker": bookmaker_entry.get("bookmaker") or bookmaker_entry.get("name") or "Unknown",
        "markets": markets,
        "qualifying_selections": qualifying_selections,
    }


def determine_liquidity_tier(
    league_name: str,
    is_pinnacle: bool,
    markets: Dict[str, Any],
) -> str:
    """Classify match liquidity tier (sharp vs low_liquidity)."""
    if not is_pinnacle:
        return "low_liquidity"
    m_1x2 = markets.get("1X2") or {}
    margin = m_1x2.get("margin_pct")
    if (league_name or "").strip().lower() in SHARP_COMPETITION_NAMES and (margin is None or margin <= 5.5):
        return "sharp"
    if margin is not None and margin <= 4.2:
        return "sharp"
    return "low_liquidity"


def _summarize_team_xg(team_stats: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not team_stats:
        return None
    mp = int(team_stats.get("matches_played") or 0)
    xg_m = int(team_stats.get("xg_matches") or 0)
    xg_for = team_stats.get("expected_goals_for")
    xg_ag = team_stats.get("expected_goals_against")
    gf = int(team_stats.get("goals_for") or 0)
    ga = int(team_stats.get("goals_against") or 0)

    xg_for_p90 = round(float(xg_for) / xg_m, 3) if (xg_for is not None and xg_m > 0) else None
    xg_ag_p90 = round(float(xg_ag) / xg_m, 3) if (xg_ag is not None and xg_m > 0) else None
    xgd_p90 = round(xg_for_p90 - xg_ag_p90, 3) if (xg_for_p90 is not None and xg_ag_p90 is not None) else None
    gf_p90 = round(gf / mp, 3) if mp > 0 else None
    ga_p90 = round(ga / mp, 3) if mp > 0 else None

    return {
        "matches_played": mp,
        "position": team_stats.get("position"),
        "points": team_stats.get("points"),
        "form": team_stats.get("form"),
        "goals_for": gf,
        "goals_against": ga,
        "goals_for_per_match": gf_p90,
        "goals_against_per_match": ga_p90,
        "xg_matches": xg_m,
        "expected_goals_for": xg_for,
        "expected_goals_against": xg_ag,
        "xg_for_per_match": xg_for_p90,
        "xg_against_per_match": xg_ag_p90,
        "xgd_per_match": xgd_p90,
        "goals_minus_xg_for": round(gf - float(xg_for), 2) if (xg_for is not None and xg_m == mp and mp > 0) else None,
    }


def extract_match_xg_from_stats(stats_data: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Extract full-time match xG, big chances, shots, and possession from /matches/{id}/stats."""
    if not stats_data:
        return None
    ov = stats_data.get("overview") or {}
    xg = (ov.get("expected_goals") or {}).get("all") or {}
    if xg.get("home") is None and xg.get("away") is None:
        return None
    bc = (ov.get("big_chances") or {}).get("all") or {}
    shots = (ov.get("total_shots") or {}).get("all") or {}
    poss = (ov.get("ball_possession") or {}).get("all") or {}
    return {
        "xg_home": xg.get("home"),
        "xg_away": xg.get("away"),
        "big_chances_home": bc.get("home"),
        "big_chances_away": bc.get("away"),
        "shots_home": shots.get("home"),
        "shots_away": shots.get("away"),
        "possession_home": poss.get("home"),
        "possession_away": poss.get("away"),
    }


def _fetch_recent_team_match_xg(
    client: TheStatsApiClient,
    team_id: str,
    cache: Dict[str, List[Dict[str, Any]]],
    max_matches: int = 3,
) -> List[Dict[str, Any]]:
    """Fetch up to `max_matches` recent finished matches with match-level xG for a team."""
    if team_id in cache:
        return cache[team_id]

    out: List[Dict[str, Any]] = []
    recent = client.get_team_recent_finished_matches(team_id, limit=5)
    for m in recent:
        if len(out) >= max_matches:
            break
        if not m.get("xg_available"):
            continue
        mid = m.get("id")
        if not mid:
            continue
        m_stats = client.get_match_stats(mid)
        xg_info = extract_match_xg_from_stats(m_stats)
        if not xg_info:
            continue
        is_home = (m.get("home_team") or {}).get("id") == team_id
        score = m.get("score") or {}
        reg = score.get("regulation") or score
        out.append(
            {
                "match_id": mid,
                "date": (m.get("utc_date") or "")[:10],
                "opponent": (m.get("away_team") if is_home else m.get("home_team") or {}).get("name"),
                "venue": "H" if is_home else "A",
                "goals_for": reg.get("home") if is_home else reg.get("away"),
                "goals_against": reg.get("away") if is_home else reg.get("home"),
                "xg_for": xg_info["xg_home"] if is_home else xg_info["xg_away"],
                "xg_against": xg_info["xg_away"] if is_home else xg_info["xg_home"],
            }
        )

    cache[team_id] = out
    return out


def run_slate_scan(
    mode: str,
    date_str: str,
    include_recent_match_xg: bool = False,
    max_fixtures: int = 0,
) -> Dict[str, Any]:
    """
    Execute either the 12:00 EET ('early') or 18:00 EET ('final') market scan via TheStatsAPI:
      1. Uses 7-day cached competition catalog for league metadata & xg_available coverage.
      2. Pulls 100% of scheduled matches across the rolling 24-hour window:
         [date_str 12:00:00 Europe/Sofia, next_day 12:00:00 Europe/Sofia) with ZERO midnight gaps.
      3. Drops youth (U17–U23), reserves, amateur, women's, friendly, and blacklisted matches.
      4. Pulls Pinnacle odds (sharp fallback) for ALL eligible matches (uncapped when max_fixtures == 0).
      5. Computes Power No-Vig probabilities, snapshots 12:00 baselines, computes 18:00 steam/drift.
      6. Enriches qualifying fixtures with team season xG (cached 24h on disk) where xg_available is true.
    """
    client = TheStatsApiClient()
    rules_doc = load_json(CHANGELOG_PATH, {})
    active_rules = rules_doc.get("active_rules", {})
    blacklisted_leagues = {x.lower() for x in active_rules.get("blacklisted_leagues", [])}
    restricted_leagues = {x.lower() for x in active_rules.get("restricted_leagues", [])}

    snapshots_doc = load_json(
        SNAPSHOTS_PATH,
        {"schema_version": "2.0", "provider": "TheStatsAPI", "timezone": "Europe/Sofia", "last_updated_eet": None, "snapshots": {}},
    )

    comp_cache_path = REPO_ROOT / "competitions_cache.json"
    comp_cache = load_json(comp_cache_path, {})
    comp_map: Dict[str, Dict[str, Any]] = {}
    cached_at = comp_cache.get("cached_at_eet")
    if cached_at and comp_cache.get("competitions"):
        try:
            age_days = (now_sofia() - datetime.fromisoformat(cached_at)).total_seconds() / 86400.0
            if age_days < 7.0:
                comp_map = comp_cache["competitions"]
        except ValueError:
            pass
    if not comp_map:
        comp_map = client.list_competitions()
        save_json(comp_cache_path, {"cached_at_eet": iso_sofia(), "competitions": comp_map})

    # DST-safe rolling 24h window with 30-minute seam overlap:
    # [date_str 11:30:00 Sofia, next_day 12:00:00 Sofia) matching the 11:30 / 17:15 / 20:45 schedule
    window_start, window_end = compute_scan_window(date_str, overlap_minutes=30, start_hour=11, start_minute=30)
    next_date_str = window_end.strftime("%Y-%m-%d")

    utc_off = sofia_utc_offset(date_str)
    matches_raw = client.get_daily_matches(
        date_from=date_str,
        date_to=next_date_str,
        utc_offset=utc_off,
        status="scheduled",
    )
    pagination_meta = dict(getattr(client, "last_pagination_meta", {}) or {})

    # Auto-conserve quota on bounded monthly plans (< 1000 req/month)
    monthly_lim = client.rate_limit_info.get("monthly_limit")
    if monthly_lim is not None and 0 < monthly_lim < 1000:
        include_recent_match_xg = False

    now_dt = now_sofia()
    now_iso = iso_sofia(now_dt)

    excluded_count = 0
    outside_window_skipped = 0
    started_skipped = 0
    blacklisted_skipped = 0
    no_odds_skipped = 0
    per_fixture_errors: List[Dict[str, str]] = []
    seen_match_ids: set[str] = set()

    candidates: List[Dict[str, Any]] = []

    for m in matches_raw:
        match_id = str(m.get("id") or "")
        if not match_id or match_id in seen_match_ids:
            continue
        seen_match_ids.add(match_id)

        kickoff_utc = m.get("utc_date") or ""
        kickoff_eet = utc_to_sofia_iso(kickoff_utc)
        try:
            ko_dt = datetime.fromisoformat(kickoff_utc.replace("Z", "+00:00")).astimezone(SOFIA_TZ)
            if ko_dt < window_start or ko_dt >= window_end:
                outside_window_skipped += 1
                continue
            if ko_dt <= now_dt + timedelta(minutes=10):
                started_skipped += 1
                continue
        except ValueError:
            pass

        comp_id = m.get("competition_id") or ""
        comp = comp_map.get(comp_id) or {}
        league_name = comp.get("name") or m.get("competition_name") or comp_id
        country = comp.get("country") or ""
        comp_type = comp.get("type") or ""
        home_team_obj = m.get("home_team") or {}
        away_team_obj = m.get("away_team") or {}
        home_team = home_team_obj.get("name") or ""
        away_team = away_team_obj.get("name") or ""

        excluded, _reason = is_excluded_fixture(league_name, home_team, away_team, comp_type, country=country)
        if excluded:
            excluded_count += 1
            continue

        league_key_full = f"{country}: {league_name}".strip(": ")
        if league_name.lower() in blacklisted_leagues or league_key_full.lower() in blacklisted_leagues:
            blacklisted_skipped += 1
            continue

        if not m.get("odds_available", True):
            no_odds_skipped += 1
            continue

        comp_xg = bool(comp.get("xg_available"))
        match_xg = bool(m.get("xg_available"))
        is_sharp_league = (league_name or "").strip().lower() in SHARP_COMPETITION_NAMES

        candidates.append(
            {
                "raw": m,
                "match_id": match_id,
                "kickoff_eet": kickoff_eet,
                "kickoff_date_eet": kickoff_eet[:10] if len(kickoff_eet) >= 10 else date_str,
                "league_name": league_name,
                "country": country,
                "comp_id": comp_id,
                "season_id": m.get("season_id") or "",
                "home_team_id": home_team_obj.get("id") or "",
                "away_team_id": away_team_obj.get("id") or "",
                "home_team": home_team,
                "away_team": away_team,
                "xg_available": match_xg or comp_xg,
                "match_xg_available": match_xg,
                "is_sharp_league": is_sharp_league,
                "is_restricted": (
                    league_name.lower() in restricted_leagues
                    or league_key_full.lower() in restricted_leagues
                ),
            }
        )

    # Prioritize sharp leagues & xG-covered fixtures first
    candidates.sort(
        key=lambda c: (
            0 if c["is_sharp_league"] else 1,
            0 if c["xg_available"] else 1,
            c["kickoff_eet"],
        )
    )

    # Persistent 24-hour team season xG disk cache (reused across 12:00 & 18:00 passes)
    team_cache_path = RUNTIME_DIR / "team_stats_cache.json"
    team_cache_doc = load_json(team_cache_path, {"entries": {}})
    team_cache_entries: Dict[str, Any] = team_cache_doc.get("entries") or {}
    # Prune entries older than 24 hours
    fresh_team_cache: Dict[str, Any] = {}
    for k, v in team_cache_entries.items():
        ts = v.get("cached_at_eet")
        if ts:
            try:
                if (now_dt - datetime.fromisoformat(ts)).total_seconds() < 86400.0:
                    fresh_team_cache[k] = v
            except ValueError:
                pass
    team_cache_entries = fresh_team_cache

    qualifying_fixtures: List[Dict[str, Any]] = []
    recent_xg_cache: Dict[str, List[Dict[str, Any]]] = {}

    target_candidates = candidates if (max_fixtures <= 0) else candidates[:max_fixtures]

    for cand in target_candidates:
        match_id = cand["match_id"]
        try:
            odds_data = client.get_match_odds(match_id)
        except TheStatsApiFatalError:
            raise
        except Exception as exc:
            per_fixture_errors.append({"match_id": match_id, "stage": "odds", "error": str(exc)[:200]})
            continue
        if not odds_data:
            no_odds_skipped += 1
            continue

        best_bm, is_pinnacle = select_best_bookmaker(odds_data.get("bookmakers") or [])
        if not best_bm:
            no_odds_skipped += 1
            continue

        parsed = extract_markets_from_bookmaker(best_bm, cand["home_team"], cand["away_team"], price_field="last_seen")
        if not parsed["qualifying_selections"]:
            no_odds_skipped += 1
            continue

        liquidity_tier = determine_liquidity_tier(cand["league_name"], is_pinnacle, parsed["markets"])
        min_ev_required = (
            float(active_rules.get("restricted_min_ev_pct", 3.5))
            if cand["is_restricted"]
            else (
                float(active_rules.get("min_ev_pct_sharp", 2.0))
                if liquidity_tier == "sharp"
                else float(active_rules.get("min_ev_pct_low_liquidity", 3.0))
            )
        )

        # Snapshot storage indexed by fixture kickoff date
        snap_date = cand["kickoff_date_eet"]
        day_snaps = snapshots_doc.setdefault("snapshots", {}).setdefault(snap_date, {})
        snap_entry = day_snaps.setdefault(
            match_id,
            {
                "fixture_id": match_id,
                "kickoff_eet": cand["kickoff_eet"],
                "home_team": cand["home_team"],
                "away_team": cand["away_team"],
                "league": cand["league_name"],
                "country": cand["country"],
                "competition_id": cand["comp_id"],
                "season_id": cand["season_id"],
            },
        )

        selection_index = {
            sel["market_key"]: {
                "odds": sel["odds"],
                "opening_odds": sel.get("opening_odds"),
                "novig_prob": sel["novig_prob"],
                "novig_odds": sel["novig_odds"],
            }
            for sel in parsed["qualifying_selections"]
        }

        if mode == "early":
            snap_entry["early_1200"] = {
                "captured_eet": now_iso,
                "bookmaker": parsed["bookmaker"],
                "is_pinnacle": is_pinnacle,
                "markets": parsed["markets"],
                "selections": selection_index,
            }
        elif mode == "mid":
            snap_entry["mid_1715"] = {
                "captured_eet": now_iso,
                "bookmaker": parsed["bookmaker"],
                "is_pinnacle": is_pinnacle,
                "markets": parsed["markets"],
                "selections": selection_index,
            }
        else:
            snap_entry["final_1800"] = {
                "captured_eet": now_iso,
                "bookmaker": parsed["bookmaker"],
                "is_pinnacle": is_pinnacle,
                "markets": parsed["markets"],
                "selections": selection_index,
            }

        early_sels = (snap_entry.get("early_1200") or snap_entry.get("early_1230") or {}).get("selections", {})
        mid_sels = (snap_entry.get("mid_1715") or {}).get("selections", {})
        enriched_selections: List[Dict[str, Any]] = []
        for sel in parsed["qualifying_selections"]:
            mk = sel["market_key"]
            early_ref = early_sels.get(mk) or (mid_sels.get(mk) if mode == "final" else None)
            if mode in ("mid", "final"):
                ref_odds = early_ref["odds"] if early_ref else sel.get("opening_odds")
                ref_prob = early_ref["novig_prob"] if early_ref else None
                lm = classify_line_movement(ref_odds, sel["odds"], ref_prob, sel["novig_prob"])
            else:
                open_o = sel.get("opening_odds")
                if open_o and abs(open_o - sel["odds"]) > 1e-4:
                    lm = classify_line_movement(open_o, sel["odds"], None, None)
                    lm["baseline_source"] = "pinnacle_opening"
                else:
                    lm = {
                        "early_odds_1200": sel["odds"],
                        "final_odds_1800": None,
                        "delta_odds": 0.0,
                        "implied_prob_shift_pct": 0.0,
                        "direction": "BASELINE_1130",
                    }
            sel_out = dict(sel)
            sel_out["line_movement"] = lm
            enriched_selections.append(sel_out)

        # Pull team season stats (xG + goals/table/form, cached 24h on disk) for ALL leagues (both xG and non-xG)
        xg_context: Dict[str, Any] = {
            "xg_available": cand["xg_available"],
            "data_tier": "XG" if cand["xg_available"] else "NON_XG",
            "home_season": None,
            "away_season": None,
            "home_recent_matches": [],
            "away_recent_matches": [],
        }
        if cand["season_id"]:
            for side_key, tid in (("home_season", cand["home_team_id"]), ("away_season", cand["away_team_id"])):
                if not tid:
                    continue
                ck_str = f"{tid}::{cand['season_id']}"
                if ck_str not in team_cache_entries:
                    try:
                        raw_ts = client.get_team_season_stats(tid, cand["season_id"])
                        team_cache_entries[ck_str] = {"cached_at_eet": now_iso, "data": raw_ts}
                    except TheStatsApiFatalError:
                        raise
                    except Exception as exc:
                        per_fixture_errors.append({"match_id": match_id, "stage": f"stats_{side_key}", "error": str(exc)[:200]})
                        continue
                xg_context[side_key] = _summarize_team_xg(team_cache_entries[ck_str].get("data"))

            if cand["xg_available"] and include_recent_match_xg and is_pinnacle:
                if cand["home_team_id"]:
                    xg_context["home_recent_matches"] = _fetch_recent_team_match_xg(
                        client, cand["home_team_id"], recent_xg_cache, max_matches=3
                    )
                if cand["away_team_id"]:
                    xg_context["away_recent_matches"] = _fetch_recent_team_match_xg(
                        client, cand["away_team_id"], recent_xg_cache, max_matches=3
                    )

        # Confirm whether actual team xG values exist (some competitions flag xg_available without team xG rows)
        hs_sum = xg_context.get("home_season") or {}
        as_sum = xg_context.get("away_season") or {}
        has_real_xg = bool(
            cand["xg_available"]
            and hs_sum.get("xg_for_per_match") is not None
            and as_sum.get("xg_for_per_match") is not None
        )
        data_tier = "XG" if has_real_xg else "NON_XG"
        xg_context["data_tier"] = data_tier

        raw_m = cand["raw"]
        qualifying_fixtures.append(
            {
                "fixture_id": match_id,
                "match_id": match_id,
                "kickoff_eet": cand["kickoff_eet"],
                "date_eet": cand["kickoff_date_eet"],
                "home_team": cand["home_team"],
                "away_team": cand["away_team"],
                "home_team_id": cand["home_team_id"],
                "away_team_id": cand["away_team_id"],
                "league": cand["league_name"],
                "country": cand["country"],
                "competition_id": cand["comp_id"],
                "season_id": cand["season_id"],
                "is_neutral": raw_m.get("is_neutral"),
                "home_manager": (raw_m.get("home_manager") or {}).get("name"),
                "away_manager": (raw_m.get("away_manager") or {}).get("name"),
                "bookmaker": parsed["bookmaker"],
                "is_pinnacle": is_pinnacle,
                "liquidity_tier": liquidity_tier,
                "league_status": "RESTRICTED" if cand["is_restricted"] else "ACTIVE",
                "min_ev_required_pct": min_ev_required,
                "xg_available": has_real_xg,
                "data_tier": data_tier,
                "xg_context": xg_context,
                "markets": parsed["markets"],
                "qualifying_selections": enriched_selections,
            }
        )

    save_json(team_cache_path, {"updated_eet": now_iso, "entries": team_cache_entries})

    qualifying_fixtures.sort(
        key=lambda x: (
            0 if x["is_pinnacle"] else 1,
            0 if x["liquidity_tier"] == "sharp" else 1,
            0 if x["xg_available"] else 1,
            x["kickoff_eet"],
        )
    )

    # Keep a lean 7-day rolling snapshot window (+ any date referenced by an open bet)
    ledger_open_dates = {
        str(b.get("date_eet") or "")
        for b in (load_json(LEDGER_PATH, {"bets": []}).get("bets") or [])
        if b.get("status") in ("PENDING", "PROVISIONAL")
    }
    cutoff_date = (now_dt.date() - timedelta(days=7)).isoformat()
    snaps_map = snapshots_doc.get("snapshots") or {}
    snapshots_doc["snapshots"] = {
        d_key: d_val
        for d_key, d_val in snaps_map.items()
        if d_key >= cutoff_date or d_key in ledger_open_dates
    }

    snapshots_doc["provider"] = "TheStatsAPI"
    snapshots_doc["last_updated_eet"] = now_iso
    save_json(SNAPSHOTS_PATH, snapshots_doc)

    slate = {
        "provider": "TheStatsAPI",
        "pass_mode": mode,
        "date_eet": date_str,
        "window_start_eet": window_start.isoformat(timespec="seconds"),
        "window_end_eet": window_end.isoformat(timespec="seconds"),
        "generated_eet": now_iso,
        "stats": {
            "total_api_matches_2day": len(matches_raw),
            "unique_api_matches_2day": len(seen_match_ids),
            "pagination": pagination_meta,
            "outside_24h_window": outside_window_skipped,
            "excluded_non_senior_or_friendly": excluded_count,
            "skipped_already_started": started_skipped,
            "skipped_blacklisted_league": blacklisted_skipped,
            "skipped_no_qualifying_odds": no_odds_skipped,
            "per_fixture_errors_count": len(per_fixture_errors),
            "per_fixture_errors": per_fixture_errors[:10],
            "eligible_window_candidates": len(candidates),
            "qualifying_fixtures": len(qualifying_fixtures),
            "pinnacle_priced_fixtures": sum(1 for f in qualifying_fixtures if f["is_pinnacle"]),
            "xg_enriched_fixtures": sum(1 for f in qualifying_fixtures if f["xg_available"]),
            "non_xg_stats_fixtures": sum(
                1 for f in qualifying_fixtures
                if not f["xg_available"] and ((f.get("xg_context") or {}).get("home_season") is not None)
            ),
            "api_calls_used": client.calls_made,
            "rate_limit": client.rate_limit_info,
        },
        "fixtures": qualifying_fixtures,
    }

    out_path = RUNTIME_DIR / f"slate_{mode}.json"
    save_json(out_path, slate)
    return slate


def _lookup_closing_novig_from_odds(
    bet: Dict[str, Any],
    odds_data: Optional[Dict[str, Any]],
) -> Tuple[Optional[float], Optional[float]]:
    """Extract closing Pinnacle No-Vig odds & prob from TheStatsAPI /matches/{id}/odds response."""
    if not odds_data:
        return None, None
    best_bm, _is_pin = select_best_bookmaker(odds_data.get("bookmakers") or [])
    if not best_bm:
        return None, None

    parsed = extract_markets_from_bookmaker(
        best_bm, bet.get("home_team", ""), bet.get("away_team", ""), price_field="last_seen"
    )
    mkts = parsed["markets"]
    m_type = bet.get("market_type")
    side = bet.get("side")
    line = bet.get("line")

    if m_type == "1X2":
        p = ((mkts.get("1X2") or {}).get("novig_probs") or {}).get(side)
        if p:
            return round(1.0 / p, 4), p
    elif m_type == "Asian Handicap" and line is not None:
        lf = float(line)
        for line_obj in (mkts.get("Asian Handicap") or {}).values():
            if side == "Home" and abs(float(line_obj.get("home_line", 999)) - lf) < 1e-6:
                p = line_obj["novig_probs"]["Home"]
                return round(1.0 / p, 4), p
            if side == "Away" and abs(float(line_obj.get("away_line", 999)) - lf) < 1e-6:
                p = line_obj["novig_probs"]["Away"]
                return round(1.0 / p, 4), p
    elif m_type == "Over/Under" and line is not None:
        lf = float(line)
        for line_obj in (mkts.get("Over/Under") or {}).values():
            if abs(float(line_obj.get("line", 999)) - lf) < 1e-6:
                p = (line_obj.get("novig_probs") or {}).get(side)
                if p:
                    return round(1.0 / p, 4), p
    return None, None


def _lookup_snapshot_novig(bet: Dict[str, Any], snapshots_doc: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    mid = str(bet.get("fixture_id") or bet.get("match_id") or "")
    date_eet = bet.get("date_eet", "")
    market_key = bet.get("market_key")
    snaps = snapshots_doc.get("snapshots", {})
    day_entry = (snaps.get(date_eet) or {}).get(mid)
    if not day_entry:
        for d_map in snaps.values():
            if isinstance(d_map, dict) and mid in d_map:
                day_entry = d_map[mid]
                break
    if day_entry:
        for slot in ("closing", "final_1800", "mid_1715", "final_1730", "early_1200", "early_1230"):
            slot_data = day_entry.get(slot) or {}
            sels = slot_data.get("selections") or {}
            if market_key and market_key in sels:
                ref = sels[market_key]
                return ref.get("novig_odds"), ref.get("novig_prob")
    return bet.get("pinnacle_novig_odds"), bet.get("pinnacle_novig_prob")


def run_settlement_fetch() -> Dict[str, Any]:
    """
    Fetch 90-minute regulation final scores, closing Pinnacle No-Vig odds, and
    post-match xG (when xg_available is true) for all open PENDING/PROVISIONAL singles.
    """
    ledger = load_json(LEDGER_PATH, {"bets": []})
    snapshots_doc = load_json(SNAPSHOTS_PATH, {"snapshots": {}})
    open_bets = [
        b for b in ledger.get("bets", [])
        if b.get("status") in ("PENDING", "PROVISIONAL") and (b.get("fixture_id") or b.get("match_id"))
    ]

    if not open_bets:
        out = {
            "provider": "TheStatsAPI",
            "generated_eet": iso_sofia(),
            "open_bets_checked": 0,
            "ready_to_settle": [],
        }
        save_json(RUNTIME_DIR / "settlement_input.json", out)
        return out

    client = TheStatsApiClient()
    ready: List[Dict[str, Any]] = []

    status_map = {
        "finished": "FT",
        "postponed": "PST",
        "cancelled": "CANC",
    }

    for bet in open_bets:
        mid = str(bet.get("fixture_id") or bet.get("match_id"))
        match_data = client.get_match(mid)
        if not match_data:
            continue
        raw_status = (match_data.get("status") or "").lower()
        if raw_status not in status_map:
            continue

        mapped_status = status_map[raw_status]
        score = match_data.get("score") or {}
        reg = score.get("regulation") or {}
        # Soccer 1X2 / Asian Handicap / Over-Under settle strictly on 90-minute regulation score
        h_90 = reg.get("home") if reg.get("home") is not None else score.get("home")
        a_90 = reg.get("away") if reg.get("away") is not None else score.get("away")

        # Fetch true closing Pinnacle odds from TheStatsAPI (last_seen on finished match = closing line)
        closing_odds: Optional[float] = None
        closing_prob: Optional[float] = None
        if match_data.get("odds_available", True):
            odds_data = client.get_match_odds(mid)
            closing_odds, closing_prob = _lookup_closing_novig_from_odds(bet, odds_data)
        if closing_odds is None:
            closing_odds, closing_prob = _lookup_snapshot_novig(bet, snapshots_doc)

        # Fetch post-match xG if xg_available is true
        post_xg = None
        if raw_status == "finished" and match_data.get("xg_available"):
            m_stats = client.get_match_stats(mid)
            post_xg = extract_match_xg_from_stats(m_stats)

        ready.append(
            {
                "bet_id": bet["id"],
                "fixture_id": mid,
                "match_status": mapped_status,
                "home_goals_90": h_90,
                "away_goals_90": a_90,
                "final_score": f"{h_90}-{a_90}" if (h_90 is not None and a_90 is not None) else mapped_status,
                "closing_novig_odds": closing_odds,
                "closing_novig_prob": closing_prob,
                "post_match_xg": post_xg,
            }
        )

    out = {
        "provider": "TheStatsAPI",
        "generated_eet": iso_sofia(),
        "open_bets_checked": len(open_bets),
        "ready_to_settle": ready,
    }
    save_json(RUNTIME_DIR / "settlement_input.json", out)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="VIGZERO Agent 0 — TheStatsAPI Market, Steam & xG Scout")
    parser.add_argument(
        "--mode",
        choices=["early", "mid", "final", "settle", "healthcheck"],
        required=True,
        help="Execution mode: early (11:30 EET), mid (17:15 EET), final (20:45 EET), settle (90m scores & closing Pinnacle odds), healthcheck",
    )
    parser.add_argument(
        "--date",
        default=now_sofia().strftime("%Y-%m-%d"),
        help="Target date in YYYY-MM-DD (Europe/Sofia timezone). Defaults to today.",
    )
    parser.add_argument(
        "--max-fixtures",
        type=int,
        default=0,
        help="Maximum qualifying matches to fetch odds/xG for per pass (0 = unlimited full 24h window, default: 0).",
    )
    parser.add_argument(
        "--include-recent-xg",
        action="store_true",
        help="Also fetch per-match recent xG history (team season xG is always fetched when xg_available is true).",
    )
    args = parser.parse_args()

    if args.mode == "healthcheck":
        client = TheStatsApiClient()
        health = client.health()
        if not client.api_key:
            print(json.dumps({"ok": False, "health": health, "reason": "THESTATSAPI_API_KEY_UNSET"}, indent=2))
            return 2
        probe = client.get("football/competitions", {"per_page": 1})
        print(
            json.dumps(
                {
                    "ok": True,
                    "provider": "TheStatsAPI",
                    "health": health,
                    "competitions_total": ((probe or {}).get("meta") or {}).get("total"),
                    "rate_limit": client.rate_limit_info,
                },
                indent=2,
            )
        )
        return 0

    if args.mode in ("early", "mid", "final"):
        slate = run_slate_scan(
            args.mode,
            args.date,
            include_recent_match_xg=args.include_recent_xg,
            max_fixtures=args.max_fixtures,
        )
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
