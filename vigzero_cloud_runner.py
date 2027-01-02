#!/usr/bin/env python3
"""
VIGZERO // SYNDICATE TERMINAL — Headless Cloud 5-Agent Runner
=============================================================
Runs the complete isolated 5-agent sharp soccer betting syndicate headlessly
inside GitHub Actions (zero interactive chat threads, deterministic git push).

Pipeline:
  0. Settlement & Agent 4 Quant Audit (always runs first on both 12:00 & 18:00 passes)
  1. Agent 0 Market, Steam & xG Scout (100% of fixtures in [12:00, 12:30 next day) Sofia)
  2. Deterministic 100% Full-Slate Quantitative Pre-Screen (Poisson/Dixon-Coles xG + Steam)
  3. Agent 1 (Deep Context Scout — stateless Gemini API + live Google Search grounding)
  4. Agent 2 (Sharp Pricing & +EV Analyst — clean-context stateless Gemini API)
  5. Agent 3 (Syndicate Risk Manager & Devil's Advocate — blank-context stateless Gemini API)
  6. Deterministic vigzero_engine.py sizing, caps, correlation firewall, and ledger commit

Environment Variables:
  - THESTATSAPI_KEY or THESTATSAPI_API_KEY : Required for Agent 0 market/xG/settlement data
  - GEMINI_API_KEY                         : Enables headless Agents 1-3 via Gemini API + Google Search
  - VIGZERO_GEMINI_MODEL                   : Optional override (default: gemini-2.5-pro, fallback: gemini-2.5-flash)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

import agent0_market_scout as a0
import vigzero_engine as eng

REPO_ROOT = Path(__file__).resolve().parent
RUNTIME_DIR = REPO_ROOT / "runtime"
LEDGER_PATH = REPO_ROOT / "betting_ledger.json"
CHANGELOG_PATH = REPO_ROOT / "rules_changelog.json"

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_MODEL = os.getenv("VIGZERO_GEMINI_MODEL", "gemini-2.5-pro")
FALLBACK_GEMINI_MODEL = "gemini-2.5-flash"


def _poisson_pmf(lam: float, k: int) -> float:
    if lam <= 0.0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _dixon_coles_grid(lam_h: float, lam_a: float, rho: float = -0.06, max_goals: int = 8) -> List[List[float]]:
    """Compute bivariate Poisson goal matrix with mild Dixon-Coles low-score correlation."""
    grid: List[List[float]] = []
    total = 0.0
    for i in range(max_goals + 1):
        row: List[float] = []
        pi = _poisson_pmf(lam_h, i)
        for j in range(max_goals + 1):
            p = pi * _poisson_pmf(lam_a, j)
            if i == 0 and j == 0:
                p *= max(0.01, 1.0 - lam_h * lam_a * rho)
            elif i == 0 and j == 1:
                p *= max(0.01, 1.0 + lam_h * rho)
            elif i == 1 and j == 0:
                p *= max(0.01, 1.0 + lam_a * rho)
            elif i == 1 and j == 1:
                p *= max(0.01, 1.0 - rho)
            row.append(p)
            total += p
        grid.append(row)
    if total > 0:
        for i in range(max_goals + 1):
            for j in range(max_goals + 1):
                grid[i][j] /= total
    return grid


def _model_prob_from_grid(grid: List[List[float]], market_type: str, side: str, line: Optional[float]) -> Optional[float]:
    """Compute fair win probability (ex-push equivalent) for 1X2, Over/Under, or Asian Handicap."""
    n = len(grid)
    if market_type == "1X2":
        if side == "Home":
            return sum(grid[i][j] for i in range(n) for j in range(n) if i > j)
        if side == "Draw":
            return sum(grid[i][j] for i in range(n) for j in range(n) if i == j)
        if side == "Away":
            return sum(grid[i][j] for i in range(n) for j in range(n) if i < j)
        return None

    if line is None:
        return None

    def _eval_half_line(sub_line: float) -> Tuple[float, float]:
        win_p = 0.0
        push_p = 0.0
        for i in range(n):
            for j in range(n):
                p = grid[i][j]
                if market_type == "Over/Under":
                    diff = (i + j) - sub_line if side == "Over" else sub_line - (i + j)
                else:
                    diff = (i - j + sub_line) if side == "Home" else (j - i + sub_line)
                if diff > 1e-6:
                    win_p += p
                elif abs(diff) <= 1e-6:
                    push_p += p
        return win_p, push_p

    # Split quarter lines (.25 / .75) into equal half-stakes
    frac = round(abs(line) % 1.0, 2)
    if frac in (0.25, 0.75):
        w1, p1 = _eval_half_line(line - 0.25)
        w2, p2 = _eval_half_line(line + 0.25)
        win_p = 0.5 * (w1 + w2)
        push_p = 0.5 * (p1 + p2)
    else:
        win_p, push_p = _eval_half_line(line)

    non_push = 1.0 - push_p
    if non_push <= 1e-6:
        return None
    return win_p / non_push


def estimate_fixture_lambdas(fixture: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    """
    Estimate home/away expected goals (lambda_h, lambda_a) with sample shrinkage:
      - Primary: season xG per match when xG is available (unchanged).
      - Fallback for NON_XG fixtures: season goals_for / goals_against per match
        with stronger empirical Bayes shrinkage toward neutral 1.35.
    """
    xg = fixture.get("xg_context") or {}
    hs = xg.get("home_season") or {}
    as_ = xg.get("away_season") or {}
    if not hs or not as_:
        return None

    h_xgf = hs.get("xg_for_per_match")
    h_xga = hs.get("xg_against_per_match")
    a_xgf = as_.get("xg_for_per_match")
    a_xga = as_.get("xg_against_per_match")
    has_xg = None not in (h_xgf, h_xga, a_xgf, a_xga)

    if has_xg:
        hm = int(hs.get("xg_matches") or hs.get("matches_played") or 0)
        am = int(as_.get("xg_matches") or as_.get("matches_played") or 0)
        if hm < 4 or am < 4:
            return None
        prior_strength = 4.0
        h_f, h_a, a_f, a_a = float(h_xgf), float(h_xga), float(a_xgf), float(a_xga)
    else:
        hm = int(hs.get("matches_played") or 0)
        am = int(as_.get("matches_played") or 0)
        if hm < 4 or am < 4:
            return None
        h_gf = hs.get("goals_for_per_match")
        h_ga = hs.get("goals_against_per_match")
        a_gf = as_.get("goals_for_per_match")
        a_ga = as_.get("goals_against_per_match")
        if h_gf is None and hs.get("goals_for") is not None:
            h_gf = float(hs["goals_for"]) / hm
        if h_ga is None and hs.get("goals_against") is not None:
            h_ga = float(hs["goals_against"]) / hm
        if a_gf is None and as_.get("goals_for") is not None:
            a_gf = float(as_["goals_for"]) / am
        if a_ga is None and as_.get("goals_against") is not None:
            a_ga = float(as_["goals_against"]) / am
        if None in (h_gf, h_ga, a_gf, a_ga):
            return None
        prior_strength = 6.0
        h_f, h_a, a_f, a_a = float(h_gf), float(h_ga), float(a_gf), float(a_ga)

    # Empirical Bayes shrinkage toward neutral 1.35 goals/team for small samples
    prior = 1.35
    w_h = min(1.0, hm / (hm + prior_strength))
    w_a = min(1.0, am / (am + prior_strength))
    h_att = w_h * h_f + (1.0 - w_h) * prior
    h_def = w_h * h_a + (1.0 - w_h) * prior
    a_att = w_a * a_f + (1.0 - w_a) * prior
    a_def = w_a * a_a + (1.0 - w_a) * prior

    # Blend attacking + opponent defensive rates with standard ~8% home/away pitch split (unless neutral)
    neutral = bool(fixture.get("is_neutral"))
    home_boost = 1.0 if neutral else 1.08
    away_drag = 1.0 if neutral else 0.92
    lam_h = max(0.35, min(3.6, 0.5 * (h_att + a_def) * home_boost))
    lam_a = max(0.35, min(3.6, 0.5 * (a_att + h_def) * away_drag))
    return round(lam_h, 3), round(lam_a, 3)


def _fixture_data_tier(fixture: Dict[str, Any]) -> str:
    """Return 'XG' if fixture has real team xG stats, else 'NON_XG'."""
    explicit = str(fixture.get("data_tier") or "").upper()
    if explicit in ("XG", "NON_XG"):
        return explicit
    xg = fixture.get("xg_context") or {}
    hs = xg.get("home_season") or {}
    as_ = xg.get("away_season") or {}
    if hs.get("xg_for_per_match") is not None and as_.get("xg_for_per_match") is not None:
        return "XG"
    return "NON_XG"


def _fixture_xg_sample(fixture: Dict[str, Any]) -> Tuple[int, int, int]:
    """Return (home_matches, away_matches, min_matches) from Agent 0 season stats (xG or goals)."""
    xg = fixture.get("xg_context") or {}
    hs = xg.get("home_season") or {}
    as_ = xg.get("away_season") or {}
    hm = int(hs.get("xg_matches") or hs.get("matches_played") or 0)
    am = int(as_.get("xg_matches") or as_.get("matches_played") or 0)
    return hm, am, min(hm, am)


def prescreen_slate(
    slate: Dict[str, Any],
    ledger: Dict[str, Any],
    max_shortlist: int = 24,
    exclude_fixture_ids: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """
    Deterministically evaluate 100% of qualifying_fixtures across the entire
    [12:00 today, 12:30 tomorrow) window so zero regions or kickoffs are truncated.

    Includes BOTH xG fixtures (XG) and non-xG fixtures (NON_XG, using season goals/form/table
    and Pinnacle line movement) while applying anti-longshot and small-sample safeguards.
    """
    provisional_ids = {
        str(b.get("fixture_id"))
        for b in ledger.get("bets", [])
        if b.get("status") == "PROVISIONAL"
    }
    active_ids = {
        str(b.get("fixture_id"))
        for b in ledger.get("bets", [])
        if b.get("status") == "PENDING"
    }
    excluded_ids = exclude_fixture_ids or set()

    scored: List[Dict[str, Any]] = []
    for fx in slate.get("fixtures", []):
        fid = str(fx.get("fixture_id") or "")
        if fid in active_ids or fid in excluded_ids:
            continue
        is_prov = fid in provisional_ids
        data_tier = _fixture_data_tier(fx)
        hm, am, min_xg_m = _fixture_xg_sample(fx)
        lambdas = estimate_fixture_lambdas(fx)
        grid = _dixon_coles_grid(lambdas[0], lambdas[1]) if lambdas else None

        # VIGZERO v2.1 Calibrated 70/30 Bayesian prior (30% xG / 18% non-xG / 14% small-sample)
        if data_tier == "XG" and min_xg_m >= 10:
            poisson_w = 0.30
        elif data_tier == "NON_XG" and min_xg_m >= 10:
            poisson_w = 0.18
        else:
            poisson_w = 0.14

        best_signal: Optional[Dict[str, Any]] = None
        min_ev = float(fx.get("min_ev_required_pct") or 2.0)

        for sel in fx.get("qualifying_selections", []):
            odds = float(sel.get("odds") or 0.0)
            pin_prob = float(sel.get("novig_prob") or 0.0)
            if odds < 1.80 or pin_prob <= 0.0:
                continue

            lm = sel.get("line_movement") or {}
            shift_pct = float(lm.get("implied_prob_shift_pct") or 0.0)

            # Skip banned naked -0.5 AH and steep <= -1.25 AH favorite traps (unless >= +1.5% sharp steam)
            if sel.get("market_type") == "Asian Handicap" and sel.get("line") is not None:
                try:
                    ah_ln = float(sel.get("line"))
                except (TypeError, ValueError):
                    ah_ln = None
                if ah_ln is not None:
                    if abs(ah_ln - (-0.5)) < 1e-6:
                        continue
                    if ah_ln <= -1.25 and shift_pct < 1.5:
                        continue

            model_prob: Optional[float] = None
            blended_prob: Optional[float] = None
            blended_ev: Optional[float] = None
            if grid is not None:
                model_prob = _model_prob_from_grid(grid, sel["market_type"], sel["side"], sel.get("line"))
                if model_prob is not None:
                    blended_prob = (1.0 - poisson_w) * pin_prob + poisson_w * model_prob
                    blended_ev = round(((odds * blended_prob) - 1.0) * 100.0, 2)

            # Prevent raw Poisson tail miscalibration on extreme longshots (>4.50) from dominating shortlist
            raw_ev = blended_ev if blended_ev is not None else -99.0
            if odds > 4.50:
                # Extreme longshots only qualify on sharp supportive steam (>= +1.2%), never Poisson alone
                if shift_pct >= 1.2:
                    score = min(max(raw_ev, shift_pct * 1.1), 3.0)
                else:
                    score = -99.0
            elif odds > 3.50:
                # Moderate underdogs (>3.50..4.50) damped unless supported by sharp steam
                score = min(raw_ev, 5.0) if shift_pct < 1.2 else min(max(raw_ev, shift_pct * 1.1), 8.0)
            else:
                score = raw_ev
                if abs(shift_pct) >= 1.2:
                    score = max(score, abs(shift_pct) * 1.1)
                # Slight structural tie-break preference for draw-protected AH & underdog cushions
                if sel.get("market_type") == "Asian Handicap" and sel.get("line") is not None:
                    try:
                        ah_ln2 = float(sel.get("line"))
                        if ah_ln2 in (0.0, -0.25, -0.75, -1.0, 0.25, 0.5, 0.75, 1.0, 1.25):
                            score += 0.35
                    except (TypeError, ValueError):
                        pass

            cand_sig = {
                "market_key": sel["market_key"],
                "market_type": sel["market_type"],
                "side": sel["side"],
                "line": sel.get("line"),
                "selection": sel["selection"],
                "odds": odds,
                "pinnacle_novig_prob": round(pin_prob, 5),
                "pinnacle_novig_odds": sel.get("novig_odds"),
                "model_prob": round(model_prob, 4) if model_prob is not None else None,
                "blended_prob": round(blended_prob, 4) if blended_prob is not None else None,
                "blended_ev_pct": blended_ev,
                "implied_prob_shift_pct": shift_pct,
                "line_movement": lm,
                "screen_score": round(score, 3),
            }
            if best_signal is None or cand_sig["screen_score"] > best_signal["screen_score"]:
                best_signal = cand_sig

        if not best_signal:
            continue

        is_extreme_longshot = best_signal["odds"] > 4.50
        passes_ev = (
            not is_extreme_longshot
            and best_signal["blended_ev_pct"] is not None
            and best_signal["blended_ev_pct"] >= min_ev - 0.5
        )
        passes_steam = (
            best_signal["implied_prob_shift_pct"] >= 1.2
            if is_extreme_longshot
            else abs(best_signal["implied_prob_shift_pct"]) >= 1.2
        )
        if is_prov or passes_ev or passes_steam:
            # Tier 0: Mature xG (>=10m) core sharp odds (1.80-3.50); Tier 1: NON_XG / moderate / small-sample; Tier 2: >4.50
            if data_tier == "XG" and 1.80 <= best_signal["odds"] <= 3.50 and min_xg_m >= 10:
                quality_tier = 0
            elif best_signal["odds"] <= 4.50:
                quality_tier = 1
            else:
                quality_tier = 2

            scored.append(
                {
                    "fixture": fx,
                    "is_provisional": is_prov,
                    "data_tier": data_tier,
                    "xg_sample": {"home": hm, "away": am, "min_matches": min_xg_m},
                    "lambdas": {"home": lambdas[0], "away": lambdas[1]} if lambdas else None,
                    "best_signal": best_signal,
                    "sort_key": (
                        0 if is_prov else 1,
                        0 if fx.get("is_pinnacle") else 1,
                        quality_tier,
                        -best_signal["screen_score"],
                        fx.get("kickoff_eet", ""),
                    ),
                }
            )

    scored.sort(key=lambda x: x["sort_key"])
    shortlist = scored[:max_shortlist]
    return {
        "total_screened": len(slate.get("fixtures", [])),
        "candidates_flagged": len(scored),
        "shortlisted": len(shortlist),
        "items": shortlist,
    }


def _strip_json_fences(text: str) -> str:
    cleaned = text.strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # Fallback: extract outermost JSON object or array
    first_obj = cleaned.find("{")
    first_arr = cleaned.find("[")
    starts = [i for i in (first_obj, first_arr) if i != -1]
    if starts:
        s = min(starts)
        end_ch = "}" if cleaned[s] == "{" else "]"
        e = cleaned.rfind(end_ch)
        if e > s:
            return cleaned[s : e + 1]
    return cleaned


_DISCOVERED_CATALOG_CACHE: Optional[List[str]] = None
_WORKING_MODEL_BY_ROLE: Dict[str, str] = {}
_QUOTA_BLOCKED_MODELS: set[str] = set()
_DEAD_MODELS: set[str] = set()
_MODEL_COOLDOWN_UNTIL: Dict[str, float] = {}
_SEARCH_GROUNDING_BLOCKED: bool = False

MODEL_COOLDOWN_SECONDS = 600.0  # 10m cooldown after a model times out or 503-fails all attempts
RUN_SOFT_BUDGET_SECONDS = 1500.0  # 25m soft budget inside 40m GitHub Actions timeout

# Frontier priority lists (strong reasoning models first before flash-lite; fast high-quota first for Agent 1)
REASONING_MODEL_PRIORITY = [
    "gemini-4-carbon",
    "gemini-4-neon",
    "gemini-helium",
    "gemini-4-helium",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.5-flash",
    "gemini-3.1-pro-preview",
    "gemini-3.5-flash-lite",
    "gemini-flash-latest",
    "gemini-flash-lite-latest",
]
SCOUT_MODEL_PRIORITY = [
    "gemini-helium",
    "gemini-4-helium",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash",
    "gemini-4-neon",
    "gemini-4-carbon",
]


def _mark_model_unhealthy(mdl: str, role: str, reason: str, cooldown_sec: float = MODEL_COOLDOWN_SECONDS) -> None:
    """Demote a hung/503-failing model into cooldown so subsequent batches never re-stall on it."""
    _MODEL_COOLDOWN_UNTIL[mdl] = time.monotonic() + cooldown_sec
    if _WORKING_MODEL_BY_ROLE.get(role) == mdl:
        _WORKING_MODEL_BY_ROLE.pop(role, None)
    print(
        f"[VIGZERO CLOUD] Circuit-breaker: cooling down {mdl} for {int(cooldown_sec)}s ({reason}).",
        flush=True,
    )


def _fetch_live_model_catalog(api_key: str) -> List[str]:
    """Query Google AI Studio once per run to list all active text generateContent Gemini models."""
    global _DISCOVERED_CATALOG_CACHE
    if _DISCOVERED_CATALOG_CACHE is not None:
        return list(_DISCOVERED_CATALOG_CACHE)

    valid: List[str] = []
    try:
        resp = requests.get(
            GEMINI_BASE_URL,
            params={"key": api_key, "pageSize": 100},
            timeout=30,
        )
        if resp.status_code == 200:
            models = resp.json().get("models") or []
            skip_tokens = (
                "embedding", "aqa", "imagen", "veo", "tts", "audio", "robotics",
                "computer-use", "image", "deep-research", "live", "translate", "nano-banana",
                "transcribe", "argon",
            )
            for m in models:
                methods = m.get("supportedGenerationMethods") or []
                if "generateContent" not in methods:
                    continue
                name = str(m.get("name") or "").replace("models/", "").strip()
                low = name.lower()
                if not low.startswith("gemini-") or any(tok in low for tok in skip_tokens):
                    continue
                valid.append(name)
            print(f"[VIGZERO CLOUD] Discovered {len(valid)} active text Gemini models: {valid}", flush=True)
        else:
            print(f"[VIGZERO CLOUD] Model catalog lookup returned HTTP {resp.status_code}: {resp.text[:200]}", flush=True)
    except Exception as exc:
        print(f"[VIGZERO CLOUD] Model catalog lookup failed ({exc}); using built-in Gemini 4 priority list.", flush=True)

    _DISCOVERED_CATALOG_CACHE = valid
    return list(valid)


def discover_gemini_models(api_key: str, role: str = "reasoning") -> List[str]:
    """
    Build the ordered model list for a specific syndicate role:
      - role='reasoning' (Agents 2 & 3): Gemini 4 Carbon -> Neon -> Helium -> 4-Helium -> Hydrogen -> 3.1 Pro -> 3.8/3.7 Flash
      - role='scout'     (Agent 1):      Gemini Helium -> 4-Helium -> 4 Hydrogen -> 3.8/3.7 Flash -> Flash-Lite
    Always prioritizes the role's already-verified working model, skips zero-quota/404 models,
    and demotes any model currently in timeout/503 cooldown behind all healthy candidates.
    """
    now = time.monotonic()
    blocked = _QUOTA_BLOCKED_MODELS | _DEAD_MODELS
    cooling = {m for m, until in _MODEL_COOLDOWN_UNTIL.items() if until > now}

    candidates: List[str] = []
    override = (os.getenv("VIGZERO_GEMINI_MODEL") or "").strip()
    if override and override not in blocked:
        candidates.append(override)

    cached_ok = _WORKING_MODEL_BY_ROLE.get(role)
    if cached_ok and cached_ok not in candidates and cached_ok not in blocked and cached_ok not in cooling:
        candidates.append(cached_ok)

    catalog = _fetch_live_model_catalog(api_key)
    catalog_set = set(catalog)
    preferred = REASONING_MODEL_PRIORITY if role == "reasoning" else SCOUT_MODEL_PRIORITY

    # First add preferred models confirmed present in live catalog (or all preferred if catalog fetch failed)
    for mdl in preferred:
        if mdl not in candidates and mdl not in blocked and (not catalog_set or mdl in catalog_set):
            candidates.append(mdl)

    # Also include any newer gemini-4* or gemini-helium* models in the live catalog not yet listed
    for mdl in catalog:
        low = mdl.lower()
        if (low.startswith("gemini-4") or "helium" in low) and mdl not in candidates and mdl not in blocked:
            candidates.append(mdl)

    # Finally append remaining catalog fallbacks
    for mdl in catalog:
        if mdl not in candidates and mdl not in blocked:
            candidates.append(mdl)

    # Put healthy models first; keep cooling models only as last-resort tail so we never re-stall
    healthy = [m for m in candidates if m not in cooling]
    demoted = [m for m in candidates if m in cooling]
    ordered = healthy + demoted
    return ordered[:14]


def call_gemini_json(
    api_key: str,
    system_instruction: str,
    user_prompt: str,
    use_google_search: bool = False,
    model: Optional[str] = None,
    max_models: Optional[int] = None,
    role: str = "reasoning",
    thinking_level: Optional[str] = None,
    read_timeout: Optional[int] = None,
) -> Dict[str, Any]:
    """Stateless isolated Gemini REST API call returning parsed JSON with role-based Gemini 4 routing."""
    models_to_try = [model] if model else discover_gemini_models(api_key, role=role)
    if max_models is not None:
        models_to_try = models_to_try[:max_models]
    last_err: Optional[Exception] = None
    base_timeout = read_timeout if read_timeout is not None else (65 if role == "reasoning" else 60)

    for mdl in models_to_try:
        url = f"{GEMINI_BASE_URL}/{mdl}:generateContent"
        mdl_low = mdl.lower()
        effective_thinking = thinking_level
        if effective_thinking == "XHIGH" and not ("helium" in mdl_low or "neon" in mdl_low):
            effective_thinking = "HIGH"

        gen_cfg: Dict[str, Any] = {
            "temperature": 0.2,
            "maxOutputTokens": 65536 if role == "reasoning" else 16384,
        }
        if effective_thinking:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": effective_thinking}

        body: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_cfg,
        }
        if use_google_search:
            body["tools"] = [{"google_search": {}}]
        else:
            body["generationConfig"]["responseMimeType"] = "application/json"

        max_attempts = 2
        transient_failures = 0
        timed_out_count = 0
        for attempt in range(max_attempts):
            attempt_timeout = base_timeout if attempt == 0 else max(35, base_timeout - 10)
            t0 = time.monotonic()
            try:
                print(
                    f"[VIGZERO CLOUD] Calling Gemini: role={role} model={mdl} "
                    f"thinking={effective_thinking or 'default'} search={use_google_search} "
                    f"attempt={attempt + 1}/{max_attempts} timeout={attempt_timeout}s",
                    flush=True,
                )
                resp = requests.post(
                    url,
                    params={"key": api_key},
                    json=body,
                    timeout=(12, attempt_timeout),
                )
                elapsed = time.monotonic() - t0
                if resp.status_code in (500, 502, 503, 504):
                    transient_failures += 1
                    last_err = RuntimeError(f"Model {mdl} HTTP {resp.status_code} after {elapsed:.1f}s")
                    print(f"[VIGZERO CLOUD] {last_err}", flush=True)
                    if attempt < max_attempts - 1:
                        time.sleep(3 * (attempt + 1))
                    else:
                        _mark_model_unhealthy(mdl, role, f"HTTP {resp.status_code} x{transient_failures}")
                    continue
                if resp.status_code == 429:
                    txt = resp.text[:220]
                    last_err = RuntimeError(f"Model {mdl} rate-limited (429): {txt}")
                    print(f"[VIGZERO CLOUD] {last_err}", flush=True)
                    if "limit: 0" in resp.text or "check your plan" in resp.text.lower():
                        if not use_google_search:
                            _QUOTA_BLOCKED_MODELS.add(mdl)
                        break
                    if attempt >= max_attempts - 1:
                        _mark_model_unhealthy(mdl, role, "HTTP 429 burst", cooldown_sec=180.0)
                        break
                    time.sleep(4)
                    continue
                if resp.status_code == 400 and effective_thinking and "thinking" in resp.text.lower():
                    if effective_thinking == "XHIGH":
                        effective_thinking = "HIGH"
                        body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "HIGH"}
                    else:
                        effective_thinking = None
                        body["generationConfig"].pop("thinkingConfig", None)
                    continue
                if resp.status_code == 404:
                    _DEAD_MODELS.add(mdl)
                    last_err = RuntimeError(f"Model {mdl} HTTP 404 (cached dead): {resp.text[:220]}")
                    print(f"[VIGZERO CLOUD] {last_err}", flush=True)
                    break
                if resp.status_code in (400, 403):
                    last_err = RuntimeError(f"Model {mdl} HTTP {resp.status_code}: {resp.text[:220]}")
                    print(f"[VIGZERO CLOUD] {last_err}", flush=True)
                    break  # move to next model in fallback list
                resp.raise_for_status()
                payload = resp.json()
                candidates = payload.get("candidates") or []
                if not candidates:
                    raise RuntimeError(f"Gemini ({mdl}) returned no candidates: {json.dumps(payload)[:300]}")
                parts = (candidates[0].get("content") or {}).get("parts") or []
                raw_text = "\n".join(str(p.get("text") or "") for p in parts if p.get("text") and not p.get("thought"))
                parsed = json.loads(_strip_json_fences(raw_text), strict=False)
                if not isinstance(parsed, dict):
                    raise RuntimeError(f"Expected top-level JSON object from Gemini ({mdl})")
                if not use_google_search:
                    _WORKING_MODEL_BY_ROLE[role] = mdl
                    _MODEL_COOLDOWN_UNTIL.pop(mdl, None)
                print(
                    f"[VIGZERO CLOUD] Gemini call succeeded in {elapsed:.1f}s: "
                    f"role={role} model={mdl} thinking={effective_thinking or 'default'} search={use_google_search}",
                    flush=True,
                )
                return parsed
            except requests.exceptions.Timeout as exc:
                elapsed = time.monotonic() - t0
                timed_out_count += 1
                last_err = RuntimeError(f"Model {mdl} timed out after {elapsed:.1f}s (thinking={effective_thinking})")
                print(f"[VIGZERO CLOUD] {last_err}", flush=True)
                if attempt < max_attempts - 1 and effective_thinking == "XHIGH":
                    effective_thinking = "HIGH"
                    body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "HIGH"}
                    print(f"[VIGZERO CLOUD] Stepping {mdl} thinking XHIGH -> HIGH for retry.", flush=True)
                    continue
                if attempt < max_attempts - 1 and effective_thinking == "HIGH":
                    effective_thinking = "MEDIUM"
                    body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "MEDIUM"}
                    print(f"[VIGZERO CLOUD] Stepping {mdl} thinking HIGH -> MEDIUM for retry.", flush=True)
                    continue
                _mark_model_unhealthy(mdl, role, f"timed out x{timed_out_count}")
                break
            except Exception as exc:
                last_err = exc
                print(f"[VIGZERO CLOUD] Model {mdl} error on attempt {attempt + 1}: {exc}", flush=True)
                if attempt < max_attempts - 1:
                    time.sleep(2)

    raise RuntimeError(f"Gemini API call failed across models {models_to_try}: {last_err}")


def _clean_team_query_name(name: str) -> str:
    """Strip common club prefixes/suffixes (FC, CF, SC, SK, AC, FK, Club de Fútbol) so news queries match real headlines."""
    s = str(name or "").strip()
    s = re.sub(r"\b(FC|CF|SC|SK|AC|FK|SV|AS|SS|US|CD|UD|CA|RC|RCD|SD|KRC|KAA|RSC|KVC|OSC|OGC|AFC|Club de Fútbol|Club de Futbol)\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip(" -.")
    return s or str(name or "").strip()


def _rss_search_once(query: str, limit: int = 4) -> List[str]:
    import xml.etree.ElementTree as ET
    from urllib.parse import quote_plus

    url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
    try:
        resp = requests.get(url, timeout=7, headers={"User-Agent": "VIGZERO-Syndicate/2.1"})
        if resp.status_code != 200:
            return []
        root = ET.fromstring(resp.text)
        out: List[str] = []
        for item in root.findall(".//item")[:limit]:
            title = (item.findtext("title") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            if title:
                out.append(f"{title} ({pub})" if pub else title)
        return out
    except Exception:
        return []


def _fetch_google_news_headlines(home_team: str, away_team: str, league: str, limit: int = 8) -> List[str]:
    """
    3-pronged fresh (7d) live Google News RSS lookup per fixture:
      1. Unquoted match preview / team news / lineup
      2. Home club injury / suspension / manager / form
      3. Away club injury / suspension / manager / form
    Eliminates false 'Thin public reporting' caused by overly rigid exact-quoted full API team names.
    """
    h = _clean_team_query_name(home_team)
    a = _clean_team_query_name(away_team)
    queries = [
        f"{h} {a} preview OR lineup OR \"team news\" OR injury when:7d",
        f"\"{h}\" injury OR suspended OR lineup OR manager OR sacked football when:7d",
        f"\"{a}\" injury OR suspended OR lineup OR manager OR sacked football when:7d",
    ]
    seen: set[str] = set()
    merged: List[str] = []
    for q in queries:
        for hl in _rss_search_once(q, limit=3):
            key = hl.split(" (")[0].strip().lower()
            if key and key not in seen:
                seen.add(key)
                merged.append(hl)
                if len(merged) >= limit:
                    return merged
    return merged


def run_agent1_context(api_key: str, shortlist_items: List[Dict[str, Any]], mode: str) -> Dict[str, Dict[str, Any]]:
    """Agent 1 (Deep Context Scout): Live Google Search grounding (with 3-pronged parallel RSS news fallback), ZERO odds/EV visibility."""
    from concurrent.futures import ThreadPoolExecutor

    fixture_stubs = [
        {
            "fixture_id": it["fixture"]["fixture_id"],
            "kickoff_eet": it["fixture"]["kickoff_eet"],
            "league": it["fixture"]["league"],
            "country": it["fixture"]["country"],
            "home_team": it["fixture"]["home_team"],
            "away_team": it["fixture"]["away_team"],
            "home_manager": it["fixture"].get("home_manager"),
            "away_manager": it["fixture"].get("away_manager"),
        }
        for it in shortlist_items
    ]
    sys_prompt = (
        "You are Agent 1 (Deep Context Scout) for VIGZERO v2.1 sharp soccer betting syndicate. "
        "Gather factual, verified, GAME-CHANGING pre-match intelligence ONLY—specifically hunting: "
        "(1) Named injuries, yellow/red suspensions, goalkeeper/CB/striker absences, and confirmed XIs; "
        "(2) Schedule congestion (<72h cup/European turnaround vs rested opponent) & tactical mismatches; "
        "(3) Motivation & momentum shocks (relegation/playoff six-pointers, coach under fire / fan pressure, derby ambushes, winless-rut desperation, home fortresses); "
        "(4) Public/media brand-name bias or table-position illusion creating contrarian surprise value. "
        "You have ZERO access to odds or betting lines. Never fabricate injuries or lineups—if reliable "
        "team news is truly unavailable after checking headlines, explicitly state 'Thin public reporting'. "
        "Keep each field dense and specific (1-2 sentences max, naming actual players/absences/streaks when present). "
        "Return ONLY a valid JSON object matching: "
        '{"briefs": [{"fixture_id": "...", "team_news": "...", "tactics": "...", '
        '"motivation": "...", "weather": "...", "sentiment": "...", "public_hype_side": "NONE|Home|Away|Over|Under"}]}.'
    )
    user_prompt = (
        f"Pass mode: {mode}. Search current verified news, named injuries/suspensions, confirmed/expected lineups, "
        f"<72h schedule fatigue, manager pressure, momentum/motivation, weather, and public brand-name sentiment for these {len(fixture_stubs)} senior soccer fixtures:\n"
        + json.dumps(fixture_stubs, indent=2, ensure_ascii=False)
    )
    global _SEARCH_GROUNDING_BLOCKED
    res: Optional[Dict[str, Any]] = None
    if not _SEARCH_GROUNDING_BLOCKED:
        try:
            res = call_gemini_json(
                api_key, sys_prompt, user_prompt,
                use_google_search=True, max_models=2, role="scout", thinking_level="LOW", read_timeout=45,
            )
        except Exception as search_err:
            if "429" in str(search_err):
                _SEARCH_GROUNDING_BLOCKED = True
            print(
                f"[VIGZERO CLOUD] Native Google Search grounding unavailable ({search_err}); "
                f"falling back to parallel live Google News RSS + Gemini.",
                flush=True,
            )
    else:
        print(
            "[VIGZERO CLOUD] Skipping rate-limited Google Search grounding (cached this run); "
            "using parallel live Google News RSS + Gemini.",
            flush=True,
        )

    if res is None:
        def _enrich_one(st: Dict[str, Any]) -> Dict[str, Any]:
            st_copy = dict(st)
            st_copy["live_news_headlines"] = _fetch_google_news_headlines(st["home_team"], st["away_team"], st["league"])
            return st_copy

        with ThreadPoolExecutor(max_workers=6) as pool:
            enriched_stubs = list(pool.map(_enrich_one, fixture_stubs))

        fallback_prompt = (
            f"Pass mode: {mode}. Synthesize concise 5-point pre-match briefs using the live Google News headlines "
            f"provided for each fixture (if headlines are empty, explicitly write 'Thin public reporting' and never invent injuries):\n"
            + json.dumps(enriched_stubs, indent=2, ensure_ascii=False)
        )
        res = call_gemini_json(
            api_key, sys_prompt, fallback_prompt,
            use_google_search=False, role="scout", thinking_level="LOW", read_timeout=60,
        )

    briefs_map: Dict[str, Dict[str, Any]] = {}
    for b in res.get("briefs") or []:
        fid = str(b.get("fixture_id") or "")
        if fid:
            briefs_map[fid] = b
    eng.save_json(RUNTIME_DIR / "agent1_briefs.json", {"generated_eet": a0.iso_sofia(), "briefs": briefs_map})
    return briefs_map


def _prioritize_selections_for_agent2(
    selections: List[Dict[str, Any]],
    best_market_key: Optional[str] = None,
    limit: int = 18,
    enforce_handicap_bans: bool = True,
) -> List[Dict[str, Any]]:
    """Order qualifying selections prioritizing draw-protected AH / underdog cushions and filtering banned AH traps."""
    filtered: List[Dict[str, Any]] = []
    for sel in selections:
        if enforce_handicap_bans and sel.get("market_type") == "Asian Handicap" and sel.get("line") is not None:
            try:
                ah_ln = float(sel.get("line"))
            except (TypeError, ValueError):
                ah_ln = None
            shift_pct = float((sel.get("line_movement") or {}).get("implied_prob_shift_pct") or 0.0)
            if ah_ln is not None:
                if abs(ah_ln - (-0.5)) < 1e-6:
                    continue
                if ah_ln <= -1.25 and shift_pct < 1.5:
                    continue
        filtered.append(sel)

    pool = filtered if filtered else selections

    def _sel_sort_key(sel: Dict[str, Any]) -> Tuple[int, int, int, float, str]:
        odds = float(sel.get("odds") or 99.0)
        is_best = 0 if (best_market_key and sel.get("market_key") == best_market_key) else 1
        if 1.80 <= odds <= 3.50:
            odds_tier = 0
        elif odds <= 4.50:
            odds_tier = 1
        else:
            odds_tier = 2
        is_draw_prot = 1
        if sel.get("market_type") == "Asian Handicap" and sel.get("line") is not None:
            try:
                if float(sel.get("line")) in (0.0, -0.25, -0.75, -1.0, 0.25, 0.5, 0.75, 1.0, 1.25):
                    is_draw_prot = 0
            except (TypeError, ValueError):
                pass
        return (is_best, odds_tier, is_draw_prot, abs(odds - 2.00), str(sel.get("market_key") or ""))

    return sorted(pool, key=_sel_sort_key)[:limit]


def run_agent2_pricing(
    api_key: str,
    shortlist_items: List[Dict[str, Any]],
    briefs_map: Dict[str, Dict[str, Any]],
    rules_doc: Dict[str, Any],
    mode: str,
    batch_size: int = 4,
    shortlist_wave: int = 1,
    deadline_monotonic: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Agent 2 (Sharp Pricing & +EV Analyst): Clean context, VIGZERO v2.0 (Quant Pitch v4.3 hybrid) pricing batches."""
    pricing_pack = []
    for it in shortlist_items:
        fx = it["fixture"]
        fid = fx["fixture_id"]
        best_mk = (it.get("best_signal") or {}).get("market_key")
        hm, am, min_xg_m = _fixture_xg_sample(fx)
        data_tier = _fixture_data_tier(fx)
        pricing_pack.append(
            {
                "fixture_id": fid,
                "kickoff_eet": fx["kickoff_eet"],
                "date_eet": fx["date_eet"],
                "home_team": fx["home_team"],
                "away_team": fx["away_team"],
                "league": fx["league"],
                "country": fx["country"],
                "bookmaker": fx["bookmaker"],
                "is_pinnacle": fx["is_pinnacle"],
                "liquidity_tier": fx["liquidity_tier"],
                "min_ev_required_pct": fx["min_ev_required_pct"],
                "data_tier": data_tier,
                "xg_available": (data_tier == "XG"),
                "xg_sample_matches": {"home": hm, "away": am, "min_matches": min_xg_m},
                "xg_context": fx["xg_context"],
                "poisson_lambdas": it["lambdas"],
                "best_screen_signal": it["best_signal"],
                "qualifying_selections": _prioritize_selections_for_agent2(
                    fx.get("qualifying_selections") or [], best_market_key=best_mk, limit=18
                ),
                "agent1_brief": briefs_map.get(fid, {}),
            }
        )

    sys_prompt = (
        "You are Agent 2 (Sharp Pricing & +EV Analyst) for VIGZERO v2.1 (First-10 Giant-Killer + Quant Pitch Hybrid) in a CLEAN context window. "
        "Our highest-ROI wins (e.g. Sparta Rotterdam @ 2.69, Central Coast Mariners @ 4.27, Lommel SK +1 AH @ 2.63, Cesena @ 3.41, Vaduz +0.5, Reading @ 2.46, Burgos @ 3.14, Millwall Under 2.5) "
        "all came from pairing calibrated xG/market math with GAME-CHANGING team news, momentum, motivation, and contrarian brand-name fades.\n"
        "PRICING METHODOLOGY (5-STEP GIANT-KILLER FRAMEWORK):\n"
        "1. CALIBRATED 70/30 BAYESIAN PRIOR: Start from ~70% Pinnacle No-Vig + ~30% internal xG/Dixon-Coles rating "
        "(see best_screen_signal.blended_prob; ~82/18 for NON_XG). NEVER blindly copy raw Poisson +15%..+23% EV outliers without verified context!\n"
        "2. HUNT THE 4 PROVEN GIANT-KILLER / SURPRISE ARCHETYPES (apply capped adjustments atop the prior):\n"
        "   - Game-Changing Absences / <72h Fatigue Shock (±0% to ±4.0%): Named starting GK, multi-CB, primary striker/creator out, or <72h European/cup turnaround vs rested opponent. "
        "HARD RULE: NEVER back a team suffering a confirmed severe injury crisis (e.g. 5-10+ players out or fresh key injury blow) just because season xG looks good—FADE them or pass!\n"
        "   - Brand-Name & Table-Position Illusion Fade (0% to ±3.5%): Public overprices big-name clubs or surface table rank when underlying xG/momentum/coach pressure contradicts reputation.\n"
        "   - Momentum, Desperation & Derby Ambush (0% to ±3.0%): Relegation/playoff six-pointers, winless-rut desperation, home fortresses, or manager-under-fire spots.\n"
        "   - xG Regression / Finishing Variance (0% to -3.0%): Fading unsustainable G-xG overperformance; auto-pass dead-rubber locked-in teams.\n"
        "3. RICH CONTEXT DISCIPLINE (CRITICAL): Our ledger shows RICH NEWS = +97% ROI vs THIN NEWS = -59% ROI. "
        "If agent1_brief.team_news says 'Thin public reporting', DO NOT propose the fixture UNLESS Pinnacle has strong supportive steam >= +2.0% AND clear xG mispricing!\n"
        "4. MARKET SELECTION (ACTIVE 1X2 SURPRISES + DRAW-PROTECTED AH):\n"
        "   - 1X2 is our highest-ROI market (+115% ROI, +1.69% CLV): actively back high-conviction 1X2 surprises/underdogs when game-changing news + momentum + xG all align.\n"
        "   - STRICTLY BANNED: naked -0.5 AH on favorites (use 0.0 AH DNB, -0.25 AH, -0.75 AH, or -1.0 AH) and steep <= -1.25 AH traps (allowed ONLY with confirmed multi-key absences AND >= +1.5% steam).\n"
        "   - Use underdog cushions (+0.25 / +0.5 / +0.75 / +1.0 / +1.25 AH) when fading fatigued/injury-hit favorites where draw/1-goal protection is optimal.\n"
        "5. CORE GUARDRAILS:\n"
        "   - SINGLES ONLY (1X2, Asian Handicap, Over/Under). Max 1 proposal per fixture_id. Decimal odds >= 1.80.\n"
        "   - EV% = ((odds * fair_prob) - 1) * 100 MUST clear min_ev_required_pct (+2.0% sharp, +3.0% low_liquidity, +3.5% restricted).\n"
        "   - Keep fair_prob disciplined (rarely > +6pp above Pinnacle No-Vig unless major confirmed injury crisis + supportive steam).\n"
        "- Return ONLY valid JSON: {\"proposals\": [{\"fixture_id\": \"...\", \"market_key\": \"...\", \"market_type\": \"1X2|Asian Handicap|Over/Under\", "
        "\"side\": \"Home|Draw|Away|Over|Under\", \"line\": null_or_number, \"selection\": \"...\", \"odds\": 2.10, "
        "\"pinnacle_novig_prob\": 0.48, \"fair_prob\": 0.515, \"thesis\": \"...\"}]}. "
        "If no fixture truly has +EV, return {\"proposals\": []}."
    )

    proposals_raw: List[Dict[str, Any]] = []
    total_batches = max(1, (len(pricing_pack) + batch_size - 1) // batch_size)
    for b_idx in range(0, len(pricing_pack), batch_size):
        chunk = pricing_pack[b_idx : b_idx + batch_size]
        batch_num = (b_idx // batch_size) + 1
        if deadline_monotonic is not None and time.monotonic() > deadline_monotonic - 90.0:
            print(
                f"[VIGZERO CLOUD] Soft time budget reached before Agent 2 batch {batch_num}/{total_batches} "
                f"(wave {shortlist_wave}); finishing cleanly with {len(proposals_raw)} proposal(s) collected so far.",
                flush=True,
            )
            break
        print(f"[VIGZERO CLOUD] Agent 2 pricing batch {batch_num}/{total_batches} (wave {shortlist_wave}, {len(chunk)} fixtures)...", flush=True)
        user_prompt = (
            f"Pass mode: {mode}. Wave {shortlist_wave}, Batch {batch_num}/{total_batches}. Active syndicate rules:\n"
            + json.dumps(rules_doc.get("active_rules", {}), indent=2)
            + "\n\nEvaluate these fixtures and propose ONLY genuine +EV singles:\n"
            + json.dumps(chunk, indent=2, ensure_ascii=False)
        )
        try:
            res = call_gemini_json(
                api_key, sys_prompt, user_prompt,
                use_google_search=False, role="reasoning", thinking_level="MEDIUM",
            )
            proposals_raw.extend(res.get("proposals") or [])
        except Exception as batch_err:
            print(
                f"[VIGZERO CLOUD] Agent 2 batch {batch_num}/{total_batches} hit transient API failure ({batch_err}); "
                f"cooling down 6s and retrying at LOW thinking...",
                flush=True,
            )
            time.sleep(6)
            try:
                res_retry = call_gemini_json(
                    api_key, sys_prompt, user_prompt,
                    use_google_search=False, role="reasoning", thinking_level="LOW",
                )
                proposals_raw.extend(res_retry.get("proposals") or [])
            except Exception as retry_err:
                print(
                    f"[VIGZERO CLOUD] Agent 2 batch {batch_num}/{total_batches} failed after recovery retry ({retry_err}); "
                    f"continuing remaining batches.",
                    flush=True,
                )

    # Hydrate proposals with exact canonical fixture metadata & Agent 0 line movement
    fx_by_id = {it["fixture"]["fixture_id"]: it["fixture"] for it in shortlist_items}
    hydrated: List[Dict[str, Any]] = []
    seen_fids: set[str] = set()
    for p in proposals_raw:
        fid = str(p.get("fixture_id") or "")
        if not fid or fid in seen_fids:
            continue
        fx = fx_by_id.get(fid)
        if not fx:
            continue
        # Match exact canonical selection from Agent 0 so odds/novig/line_movement can never be hallucinated
        sel_match = None
        for s in fx.get("qualifying_selections", []):
            if s.get("market_key") == p.get("market_key") or (
                s.get("market_type") == p.get("market_type")
                and s.get("side") == p.get("side")
                and s.get("line") == p.get("line")
            ):
                sel_match = s
                break
        if not sel_match:
            continue
        fair_prob = float(p.get("fair_prob") or 0.0)
        if not (0.05 <= fair_prob <= 0.95):
            continue
        seen_fids.add(fid)
        hm, am, min_xg_m = _fixture_xg_sample(fx)
        data_tier = _fixture_data_tier(fx)
        hydrated.append(
            {
                "fixture_id": fid,
                "kickoff_eet": fx["kickoff_eet"],
                "date_eet": fx["date_eet"],
                "home_team": fx["home_team"],
                "away_team": fx["away_team"],
                "league": fx["league"],
                "country": fx["country"],
                "liquidity_tier": fx["liquidity_tier"],
                "bookmaker": fx["bookmaker"],
                "data_tier": data_tier,
                "xg_available": (data_tier == "XG"),
                "shortlist_wave": shortlist_wave,
                "xg_sample_matches": {"home": hm, "away": am, "min_matches": min_xg_m},
                "market_key": sel_match["market_key"],
                "market_type": sel_match["market_type"],
                "side": sel_match["side"],
                "line": sel_match.get("line"),
                "selection": sel_match["selection"],
                "odds": sel_match["odds"],
                "pinnacle_novig_prob": sel_match["novig_prob"],
                "pinnacle_novig_odds": sel_match["novig_odds"],
                "fair_prob": round(fair_prob, 4),
                "line_movement": sel_match.get("line_movement") or {},
                "agent1_context": briefs_map.get(fid, {}),
                "thesis": str(p.get("thesis") or ""),
                "agent2_thesis": str(p.get("thesis") or ""),
            }
        )

    eng.save_json(RUNTIME_DIR / "agent2_proposals.json", {"generated_eet": a0.iso_sofia(), "proposals": hydrated})
    return hydrated


def run_agent3_risk_audit(
    api_key: str,
    proposals: List[Dict[str, Any]],
    ledger: Dict[str, Any],
    mode: str,
) -> List[Dict[str, Any]]:
    """Agent 3 (Syndicate Risk Manager & Devil's Advocate): Blank context, attacks Agent 2 theses."""
    if not proposals:
        eng.save_json(RUNTIME_DIR / "agent3_audited.json", {"generated_eet": a0.iso_sofia(), "proposals": []})
        return []

    audit_pack = [
        {
            "fixture_id": p["fixture_id"],
            "match": f"{p['home_team']} vs {p['away_team']}",
            "league": p["league"],
            "selection": p["selection"],
            "odds": p["odds"],
            "pinnacle_novig_prob": p["pinnacle_novig_prob"],
            "fair_prob": p["fair_prob"],
            "ev_pct": round(((p["odds"] * p["fair_prob"]) - 1.0) * 100.0, 2),
            "data_tier": p.get("data_tier", "XG"),
            "xg_available": p.get("xg_available", True),
            "shortlist_wave": p.get("shortlist_wave", 1),
            "xg_sample_matches": p.get("xg_sample_matches") or {},
            "line_movement": p["line_movement"],
            "agent2_thesis": p["agent2_thesis"],
            "agent1_news_and_sentiment": {
                "team_news": (p.get("agent1_context") or {}).get("team_news"),
                "sentiment": (p.get("agent1_context") or {}).get("sentiment"),
                "public_hype_side": (p.get("agent1_context") or {}).get("public_hype_side"),
            },
        }
        for p in proposals
    ]

    sys_prompt = (
        "You are Agent 3 (Syndicate Risk Manager & Devil's Advocate) for VIGZERO v2.1 in a BLANK context window. "
        "Protect bankroll from phantom Poisson outliers, blind thin-news bets, injury-crisis contradictions, public-hype traps, and toxic reverse steam—while approving genuine giant-killer / sharp edges cleanly. "
        "For EVERY proposal:\n"
        "1. INJURY-CRISIS CONTRADICTION CHECK (HARD VETO): If Agent 1 news reports that OUR BACKED TEAM is missing multiple key players / suffering a fresh injury crisis (e.g. 5-10+ players out or key striker/GK ruled out), set verdict='NO BET' immediately—never bet into a confirmed injury crisis just because season xG looks high.\n"
        "2. RICH-CONTEXT DISCIPLINE: If Agent 1 news says 'Thin public reporting' with NO concrete lineup/injury/momentum edge AND implied_prob_shift_pct < +2.0%, set verdict='NO BET' (blind thin-news Poisson bets have -59% ROI).\n"
        "3. Contrarian Sentiment check: set contrarian_veto=true and verdict='NO BET' if we are buying into public media hype or recency bias. Reward genuine contrarian fades of overpriced brand-name favorites.\n"
        "4. Pinnacle Reverse-Steam check: if implied_prob_shift_pct <= -2.5% against our side without verified public news explaining it, set verdict='NO BET' (or steam_action='HALF_STAKE' only if mild -2.5% to -3.4%).\n"
        "5. Draw-Protection & Handicap Bans:\n"
        "   - VETO naked -0.5 AH on a favorite (must use draw-protected 0.0 / -0.25 / -0.75 / -1.0 AH).\n"
        "   - VETO steep <= -1.25 AH favorite traps UNLESS confirmed multi-key opponent absences AND supportive Pinnacle steam >= +1.5%.\n"
        "   - VETO dead-rubber locked-in teams against sides fighting for survival, promotion, or Europe.\n"
        "6. Small-sample & longshot skepticism: VETO any proposal relying on <10 matches of data or odds > 3.50 unless corroborated by confirmed game-changing team news / motivation asymmetry AND non-negative Pinnacle line movement.\n"
        "Return ONLY valid JSON: {\"reviews\": [{\"fixture_id\": \"...\", \"verdict\": \"APPROVE|NO BET\", "
        "\"contrarian_veto\": false, \"contrarian_check\": \"PASS/VETO explanation\", "
        "\"steam_explained_by_public_news\": false, \"steam_action\": \"PASS|HALF_STAKE|VETO\", "
        "\"steam_check\": \"PASS/CAUTION/VETO explanation\", \"veto_reason\": \"...\", \"audit_summary\": \"...\"}]}."
    )
    user_prompt = (
        f"Pass mode: {mode}. Current bankroll state:\n"
        + json.dumps(ledger.get("bankroll", {}), indent=2)
        + "\n\nAudit these Agent 2 proposals:\n"
        + json.dumps(audit_pack, indent=2, ensure_ascii=False)
    )
    try:
        res = call_gemini_json(
            api_key, sys_prompt, user_prompt,
            use_google_search=False, role="reasoning", thinking_level="HIGH",
        )
    except Exception as a3_err:
        print(
            f"[VIGZERO CLOUD] Agent 3 hit transient API failure ({a3_err}); "
            f"cooling down 8s and retrying at MEDIUM thinking...",
            flush=True,
        )
        time.sleep(8)
        res = call_gemini_json(
            api_key, sys_prompt, user_prompt,
            use_google_search=False, role="reasoning", thinking_level="MEDIUM",
        )
    reviews_by_id = {str(r.get("fixture_id") or ""): r for r in (res.get("reviews") or [])}

    audited: List[Dict[str, Any]] = []
    for p in proposals:
        out = dict(p)
        rev = reviews_by_id.get(p["fixture_id"]) or {
            "verdict": "NO BET",
            "veto_reason": "Missing Agent 3 explicit approval (fail-closed).",
        }
        out["agent3_review"] = rev
        audited.append(out)

    eng.save_json(RUNTIME_DIR / "agent3_audited.json", {"generated_eet": a0.iso_sofia(), "proposals": audited})
    return audited


def run_optional_fallback_slate(
    api_key: str,
    shortlist_items: List[Dict[str, Any]],
    briefs_map: Dict[str, Dict[str, Any]],
    rules_doc: Dict[str, Any],
    ledger: Dict[str, Any],
    mode: str,
    max_picks: int = 2,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    VIGZERO v2.0 High-Confidence Fair-Price Optional Tier (replaces low-liquidity forced fallback).
    Triggered ONLY when core +2.0% EV volume is light (< 2 picks).
    Selects 1-2 highest-conviction OPTIONAL singles STRICTLY from sharp Pinnacle liquid leagues
    (never thin low-liquidity leagues), >= 1.80 odds, EV >= 0.0%, draw-protected AH/underdog cushions
    (NO -0.5 AH, NO <= -1.25 AH, NO reverse steam <= -1.2%), sized 0.50u-0.85u, excluded from Official stats.
    """
    open_fids = {
        str(b.get("fixture_id") or "")
        for b in ledger.get("bets", [])
        if b.get("status") in ("PENDING", "PROVISIONAL")
    }
    sharp_items = [
        it for it in shortlist_items
        if it["fixture"].get("liquidity_tier") == "sharp"
        and it["fixture"].get("is_pinnacle", True) is not False
        and str(it["fixture"].get("fixture_id") or "") not in open_fids
    ]
    top_items = sharp_items[:12]
    if not top_items:
        return [], []

    pack = []
    for it in top_items:
        fx = it["fixture"]
        fid = fx["fixture_id"]
        best_mk = (it.get("best_signal") or {}).get("market_key")
        hm, am, min_xg_m = _fixture_xg_sample(fx)
        data_tier = _fixture_data_tier(fx)
        sels = _prioritize_selections_for_agent2(
            fx.get("qualifying_selections") or [],
            best_market_key=best_mk,
            limit=12,
            enforce_handicap_bans=True,
        )
        # Filter out reverse-steam selections (<= -1.2%) for Fair-Price optional picks
        clean_sels = [
            s for s in sels
            if float((s.get("line_movement") or {}).get("implied_prob_shift_pct") or 0.0) > -1.2
        ]
        if not clean_sels:
            continue
        pack.append(
            {
                "fixture_id": fid,
                "kickoff_eet": fx["kickoff_eet"],
                "home_team": fx["home_team"],
                "away_team": fx["away_team"],
                "league": fx["league"],
                "bookmaker": fx["bookmaker"],
                "liquidity_tier": fx["liquidity_tier"],
                "data_tier": data_tier,
                "xg_sample_matches": {"home": hm, "away": am, "min_matches": min_xg_m},
                "xg_context": fx["xg_context"],
                "poisson_lambdas": it["lambdas"],
                "best_screen_signal": it["best_signal"],
                "qualifying_selections": clean_sels,
                "agent1_brief": briefs_map.get(fid, {}),
            }
        )

    if not pack:
        return [], []

    sys_prompt = (
        "You are Agent 2 (Sharp Pricing Analyst) running VIGZERO v2.0's HIGH-CONFIDENCE FAIR-PRICE OPTIONAL pass "
        "(Quant Pitch v4.3 Tier 2) across SHARP, HIGH-LIQUIDITY Pinnacle leagues ONLY. "
        "Core +2.0% EV volume was light today; identify the 1 to 2 cleanest HIGH-CONFIDENCE singles where multi-factor "
        "alignment (xG differential, form, verified team news, tactics, motivation, stable/supportive Pinnacle odds) is "
        "strongly aligned even if Pinnacle pricing is near fair value (EV >= 0.0% to +2.5%):\n"
        "- SINGLES ONLY (1X2, Asian Handicap, Over/Under). Max 1 proposal per fixture_id. Core odds 1.80 to 2.80 preferred.\n"
        "- STRICTLY BANNED: naked -0.5 AH and steep <= -1.25 AH. Prefer draw-protected 0.0 AH (DNB), -0.25 AH, -0.75 AH, "
        "-1.0 AH, or underdog cushions (+0.5 / +0.75 / +1.0 / +1.25 AH).\n"
        "- NEVER pick any side with reverse steam (implied_prob_shift_pct <= -1.2%) or public-hype trap.\n"
        "- If NO sharp fixture genuinely meets high-confidence multi-factor alignment, return {\"proposals\": []}.\n"
        "- Return ONLY valid JSON: {\"proposals\": [{\"fixture_id\": \"...\", \"market_key\": \"...\", \"market_type\": \"1X2|Asian Handicap|Over/Under\", "
        "\"side\": \"Home|Draw|Away|Over|Under\", \"line\": null_or_number, \"selection\": \"...\", \"odds\": 1.92, "
        "\"pinnacle_novig_prob\": 0.52, \"fair_prob\": 0.53, \"thesis\": \"[HIGH-CONFIDENCE FAIR PRICE] ...\"}]}."
    )
    user_prompt = (
        f"Pass mode: {mode} (HIGH-CONFIDENCE FAIR-PRICE OPTIONAL — max {max_picks} sharp picks). "
        "Select the 1-2 sharpest draw-protected high-confidence singles:\n"
        + json.dumps(pack, indent=2, ensure_ascii=False)
    )
    res = call_gemini_json(
        api_key, sys_prompt, user_prompt,
        use_google_search=False, role="reasoning", thinking_level="MEDIUM",
    )
    proposals_raw = (res.get("proposals") or [])[: max_picks + 1]

    fx_by_id = {it["fixture"]["fixture_id"]: it["fixture"] for it in top_items}
    hydrated: List[Dict[str, Any]] = []
    seen_fids: set[str] = set()
    for p in proposals_raw:
        fid = str(p.get("fixture_id") or "")
        if not fid or fid in seen_fids or fid not in fx_by_id:
            continue
        fx = fx_by_id[fid]
        sel_match = None
        for s in fx.get("qualifying_selections", []):
            if s.get("market_key") == p.get("market_key") or (
                s.get("market_type") == p.get("market_type")
                and s.get("side") == p.get("side")
                and s.get("line") == p.get("line")
            ):
                sel_match = s
                break
        if not sel_match:
            continue
        fair_prob = float(p.get("fair_prob") or 0.0)
        if not (0.05 <= fair_prob <= 0.95):
            continue
        seen_fids.add(fid)
        hm, am, min_xg_m = _fixture_xg_sample(fx)
        data_tier = _fixture_data_tier(fx)
        hydrated.append(
            {
                "fixture_id": fid,
                "kickoff_eet": fx["kickoff_eet"],
                "date_eet": fx["date_eet"],
                "home_team": fx["home_team"],
                "away_team": fx["away_team"],
                "league": fx["league"],
                "country": fx["country"],
                "liquidity_tier": fx["liquidity_tier"],
                "bookmaker": fx["bookmaker"],
                "data_tier": data_tier,
                "xg_available": (data_tier == "XG"),
                "shortlist_wave": 1,
                "is_optional_fallback": True,
                "optional_tier_tag": "HIGH_CONFIDENCE_FAIR_PRICE",
                "xg_sample_matches": {"home": hm, "away": am, "min_matches": min_xg_m},
                "market_key": sel_match["market_key"],
                "market_type": sel_match["market_type"],
                "side": sel_match["side"],
                "line": sel_match.get("line"),
                "selection": sel_match["selection"],
                "odds": sel_match["odds"],
                "pinnacle_novig_prob": sel_match["novig_prob"],
                "pinnacle_novig_odds": sel_match["novig_odds"],
                "fair_prob": round(fair_prob, 4),
                "line_movement": sel_match.get("line_movement") or {},
                "agent1_context": briefs_map.get(fid, {}),
                "thesis": str(p.get("thesis") or ""),
                "agent2_thesis": str(p.get("thesis") or ""),
            }
        )

    if not hydrated:
        return [], []

    audit_pack = [
        {
            "fixture_id": p["fixture_id"],
            "match": f"{p['home_team']} vs {p['away_team']}",
            "league": p["league"],
            "selection": p["selection"],
            "odds": p["odds"],
            "pinnacle_novig_prob": p["pinnacle_novig_prob"],
            "fair_prob": p["fair_prob"],
            "ev_pct": round(((p["odds"] * p["fair_prob"]) - 1.0) * 100.0, 2),
            "data_tier": p["data_tier"],
            "line_movement": p["line_movement"],
            "agent2_thesis": p["agent2_thesis"],
            "agent1_news_and_sentiment": {
                "team_news": (p.get("agent1_context") or {}).get("team_news"),
                "sentiment": (p.get("agent1_context") or {}).get("sentiment"),
                "public_hype_side": (p.get("agent1_context") or {}).get("public_hype_side"),
            },
        }
        for p in hydrated
    ]
    a3_sys = (
        "You are Agent 3 (Syndicate Risk Manager) auditing VIGZERO v2.0 HIGH-CONFIDENCE FAIR-PRICE OPTIONAL picks "
        "(sharp liquid leagues only, capped 0.50u-0.85u, tracked separately from Official stats). "
        "APPROVE the cleanest 1-2 draw-protected picks that have strong multi-factor alignment, NO reverse steam "
        "(implied_prob_shift_pct > -1.2%), NO -0.5 AH or <= -1.25 AH trap, and NO public-hype trap. "
        "VETO if there is a trap, dead rubber, or major injury contradiction. "
        "Return ONLY valid JSON: {\"reviews\": [{\"fixture_id\": \"...\", \"verdict\": \"APPROVE|NO BET\", "
        "\"contrarian_veto\": false, \"contrarian_check\": \"...\", \"steam_explained_by_public_news\": false, "
        "\"steam_action\": \"PASS|HALF_STAKE|VETO\", \"steam_check\": \"...\", \"veto_reason\": \"...\", \"audit_summary\": \"...\"}]}."
    )
    a3_res = call_gemini_json(
        api_key, a3_sys,
        f"Pass mode: {mode} (HIGH-CONFIDENCE FAIR-PRICE OPTIONAL). Audit:\n" + json.dumps(audit_pack, indent=2, ensure_ascii=False),
        use_google_search=False, role="reasoning", thinking_level="HIGH",
    )
    reviews_by_id = {str(r.get("fixture_id") or ""): r for r in (a3_res.get("reviews") or [])}
    audited = []
    for p in hydrated:
        out = dict(p)
        out["agent3_review"] = reviews_by_id.get(p["fixture_id"]) or {"verdict": "NO BET", "veto_reason": "Missing review"}
        audited.append(out)

    approved_fb, rejected_fb = eng.evaluate_and_size_slate(
        audited, ledger, rules_doc, pass_mode=mode, allow_optional_fallback=True
    )
    return approved_fb[:max_picks], rejected_fb


def _stamp_ledger_sync(ledger: Dict[str, Any], rules_doc: Dict[str, Any]) -> None:
    """Refresh official bankroll invariants, separate optional_stats, model_version, and live EET sync timestamp."""
    eng.refresh_bankroll_state(ledger, rules_doc.get("active_rules") or {})
    ledger["optional_stats"] = eng.compute_optional_stats(ledger.get("bets") or [])
    if rules_doc.get("current_version"):
        ledger["model_version"] = rules_doc["current_version"]
    ledger["last_sync_eet"] = a0.iso_sofia()
    eng.save_json(LEDGER_PATH, ledger)


def _lookup_latest_market_quote_in_slate(
    bet: Dict[str, Any],
    slate: Dict[str, Any],
) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """
    Look up the latest 18:00 (odds, novig_odds, novig_prob) for a PROVISIONAL bet directly
    from Agent 0's full parsed markets — even if sharp steam shortened its odds below 1.80.
    """
    fid = str(bet.get("fixture_id") or "")
    fx = next((f for f in (slate.get("fixtures") or []) if str(f.get("fixture_id") or "") == fid), None)
    if not fx:
        return None, None, None

    # 1. Check qualifying_selections (>= 1.80) first
    for s in fx.get("qualifying_selections") or []:
        if s.get("market_key") == bet.get("market_key") or (
            s.get("market_type") == bet.get("market_type")
            and s.get("side") == bet.get("side")
            and s.get("line") == bet.get("line")
        ):
            return float(s["odds"]), s.get("novig_odds"), s.get("novig_prob")

    # 2. Fall back to full markets dict (captures lines that steamed below 1.80!)
    mkts = fx.get("markets") or {}
    mtype = bet.get("market_type")
    side = bet.get("side")
    line = bet.get("line")

    if mtype == "1X2":
        m1 = mkts.get("1X2") or {}
        odd = (m1.get("odds") or {}).get(side)
        prob = (m1.get("novig_probs") or {}).get(side)
        if odd and prob and float(prob) > 0:
            return round(float(odd), 4), round(1.0 / float(prob), 4), round(float(prob), 6)

    elif mtype == "Asian Handicap" and line is not None:
        target_line = round(float(line), 2)
        for _lk, entry in (mkts.get("Asian Handicap") or {}).items():
            line_for_side = entry.get("home_line") if side == "Home" else entry.get("away_line")
            if line_for_side is not None and abs(float(line_for_side) - target_line) < 1e-6:
                odd = (entry.get("odds") or {}).get(side)
                prob = (entry.get("novig_probs") or {}).get(side)
                if odd and prob and float(prob) > 0:
                    return round(float(odd), 4), round(1.0 / float(prob), 4), round(float(prob), 6)

    elif mtype == "Over/Under" and line is not None:
        target_line = round(float(line), 2)
        for lk, entry in (mkts.get("Over/Under") or {}).items():
            try:
                if abs(float(lk) - target_line) < 1e-6:
                    odd = (entry.get("odds") or {}).get(side)
                    prob = (entry.get("novig_probs") or {}).get(side)
                    if odd and prob and float(prob) > 0:
                        return round(float(odd), 4), round(1.0 / float(prob), 4), round(float(prob), 6)
            except (TypeError, ValueError):
                continue

    return None, None, None


def reconcile_provisional_bets_on_final_pass(
    ledger: Dict[str, Any],
    slate: Dict[str, Any],
    approved_fids: set[str],
    rejected_proposals: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Reconcile remaining 12:00 PROVISIONAL picks on the 18:00 final pass:
      1. NEVER drop a pick if the market moved IN FAVOR of it (shift_pct > 0, even if odds fell
         below 1.80) or stayed stable/flat (shift_pct > -1.2). Promote to PENDING and lock the
         earliest 12:00 odds for all stats while logging 18:00 odds/EV/interim CLV deltas.
      2. ONLY drop a pick from the slate if BOTH:
         (a) The market moved AGAINST our side (shift_pct <= -1.2), AND
         (b) Established rules / 18:00 Agent 3 evidence invalidate the bet:
             - Heavy sharp steam against our side (shift_pct <= -2.5, HEAVY_STEAM_AGAINST)
               without justifying public news, OR
             - Adverse market drift (shift_pct <= -1.2) combined with an explicit 18:00
               Agent 3 / engine veto (e.g. contrarian hype, negative lineup news, EV breach).
    """
    promoted = 0
    dropped = 0
    dropped_details: List[Dict[str, Any]] = []
    now_iso = a0.iso_sofia()

    # Index 18:00 rejections by fixture_id (and fixture_id + market_key) for evidence lookup
    rej_by_fid: Dict[str, List[Dict[str, Any]]] = {}
    for rej in rejected_proposals or []:
        rfid = str(rej.get("fixture_id") or "")
        if rfid:
            rej_by_fid.setdefault(rfid, []).append(rej)

    kept_bets: List[Dict[str, Any]] = []
    for b in ledger.get("bets", []):
        fid = str(b.get("fixture_id") or "")
        if b.get("status") != "PROVISIONAL" or fid in approved_fids:
            kept_bets.append(b)
            continue

        earliest_odds = float(b.get("earliest_odds") or b.get("odds") or 0.0)
        b["earliest_odds"] = round(earliest_odds, 4)
        b.setdefault("earliest_captured_eet", b.get("created_eet"))
        b["odds"] = round(earliest_odds, 4)

        latest_odds, latest_novig_odds, latest_novig_prob = _lookup_latest_market_quote_in_slate(b, slate)
        fair_prob = float(b.get("fair_prob") or 0.0)
        early_novig_prob = b.get("pinnacle_novig_prob")

        interim_clv = eng.compute_clv_pct(earliest_odds, latest_novig_odds) if latest_novig_odds else None
        latest_ev = eng.compute_ev_pct(latest_odds, fair_prob) if (latest_odds and fair_prob > 0) else None

        shift_pct = 0.0
        lm: Dict[str, Any] = {}
        if latest_odds:
            lm = a0.classify_line_movement(earliest_odds, latest_odds, early_novig_prob, latest_novig_prob)
            b["line_movement"] = lm
            shift_pct = float(lm.get("implied_prob_shift_pct") or 0.0)

        # Look up any explicit 18:00 rejection/veto evidence for this same fixture & side
        matching_rejs = [
            r for r in rej_by_fid.get(fid, [])
            if not r.get("market_key") or r.get("market_key") == b.get("market_key")
        ]
        rej_reasons: List[str] = []
        public_news_explains_steam = False
        for r in matching_rejs:
            for rr in (r.get("rejection_reasons") or []):
                if rr and str(rr) not in rej_reasons:
                    rej_reasons.append(str(rr))
            if r.get("public_news_explains_steam") is True:
                public_news_explains_steam = True

        # Only consider dropping if the market actually moved AGAINST our pick (shift_pct <= -1.2)
        should_drop = False
        drop_reason = ""
        if latest_odds and shift_pct <= -1.2:
            if shift_pct <= -2.5 and not public_news_explains_steam:
                should_drop = True
                drop_reason = (
                    f"DROPPED_HEAVY_STEAM_AGAINST ({earliest_odds:.2f} → {latest_odds:.2f}, "
                    f"shift {shift_pct:+.2f}% against without public news"
                    + (f"; 18:00 veto: {', '.join(rej_reasons)}" if rej_reasons else "")
                    + ")"
                )
            elif rej_reasons:
                should_drop = True
                drop_reason = (
                    f"DROPPED_ADVERSE_MOVE_AND_VETO ({earliest_odds:.2f} → {latest_odds:.2f}, "
                    f"shift {shift_pct:+.2f}% against; 18:00 rule/evidence veto: {', '.join(rej_reasons)})"
                )

        if should_drop:
            dropped += 1
            dropped_details.append(
                {
                    "id": b.get("id"),
                    "fixture_id": fid,
                    "match": f"{b.get('home_team')} vs {b.get('away_team')}",
                    "selection": b.get("selection"),
                    "earliest_odds": round(earliest_odds, 4),
                    "final_1800_odds": latest_odds,
                    "shift_pct": round(shift_pct, 2),
                    "reason": drop_reason,
                }
            )
            continue

        # Market moved IN FAVOR, stayed stable, or had only mild drift without rule/evidence veto -> KEEP & PROMOTE
        if latest_odds:
            if latest_odds < 1.80 and shift_pct > 0:
                status_note = "STEAM_CONFIRMED_BELOW_180"
            elif shift_pct >= 1.2:
                status_note = "STEAM_CONFIRMED"
            elif shift_pct <= -1.2:
                status_note = "REVERSE_DRIFT_NOTED"
            else:
                status_note = "PROMOTED_1800_STABLE"
        else:
            status_note = "PROMOTED_1800_LOCKED"

        b["latest_market_update"] = {
            "updated_eet": now_iso,
            "earliest_odds": round(earliest_odds, 4),
            "final_1800_odds": latest_odds,
            "final_1800_novig_odds": latest_novig_odds,
            "final_1800_novig_prob": latest_novig_prob,
            "final_1800_ev_pct": latest_ev,
            "interim_clv_pct": interim_clv,
            "status_note": status_note,
        }

        clv_txt = f"{interim_clv:+.2f}%" if interim_clv is not None else "N/A"
        ev_txt = f"{latest_ev:+.2f}%" if latest_ev is not None else "N/A"
        odds_txt = f"{earliest_odds:.2f} → {latest_odds:.2f}" if latest_odds else f"@ {earliest_odds:.2f} (locked)"
        update_note = (
            f" | 18:00 Update [{status_note}]: {odds_txt} "
            f"(Interim CLV {clv_txt}, 18:00 EV {ev_txt}; earliest @ {earliest_odds:.2f} locked for stats)"
        )
        a3_notes = b.setdefault("agent_notes", {}).setdefault("agent3_risk", {})
        a3_notes["steam_check"] = str(a3_notes.get("steam_check") or "PASS") + update_note

        b["status"] = "PENDING"
        b["updated_eet"] = now_iso
        kept_bets.append(b)
        promoted += 1

    ledger["bets"] = kept_bets
    return {"promoted": promoted, "dropped": dropped, "dropped_details": dropped_details}


def run_cloud_pass(mode: str, date_str: str) -> int:
    print(f"[VIGZERO CLOUD] Starting {mode.upper()} pass for {date_str} ({a0.iso_sofia()})", flush=True)

    # Stage 0: Always settle finished open bets FIRST (updates bankroll & clears completed games)
    settle_out = a0.run_settlement_fetch()
    ready_count = len(settle_out.get("ready_to_settle") or [])
    print(f"[VIGZERO CLOUD] Agent 0 settlement fetch: {ready_count} bet(s) ready to grade", flush=True)
    if ready_count > 0:
        ledger = eng.load_json(LEDGER_PATH)
        rules_doc = eng.load_json(CHANGELOG_PATH)
        audit_rep = eng.run_agent4_audit(ledger, rules_doc, settle_out["ready_to_settle"])
        eng.save_json(LEDGER_PATH, ledger)
        eng.save_json(CHANGELOG_PATH, rules_doc)
        print(
            f"[VIGZERO CLOUD] Agent 4 graded {audit_rep.get('newly_settled_count', 0)} bet(s) "
            f"(total non-void: {audit_rep.get('total_settled_non_void', 0)}) | "
            f"Bankroll: {float((audit_rep.get('bankroll') or {}).get('current', 0.0)):.2f}u | "
            f"Rule changes: {len(audit_rep.get('rule_changes') or [])}",
            flush=True,
        )

    # Stage 1: Agent 0 full 12:00->12:30 next-day slate scan & Pinnacle snapshot
    slate = a0.run_slate_scan(mode=mode, date_str=date_str, include_recent_match_xg=False, max_fixtures=0)
    st = slate.get("stats") or {}
    print(
        f"[VIGZERO CLOUD] Agent 0 {mode} scan complete: {st.get('qualifying_fixtures', 0)} qualifying "
        f"({st.get('pinnacle_priced_fixtures', 0)} Pinnacle, {st.get('xg_enriched_fixtures', 0)} xG, "
        f"{st.get('non_xg_stats_fixtures', 0)} non-xG stats, "
        f"pagination_complete={(st.get('pagination') or {}).get('complete')}, "
        f"errors={st.get('per_fixture_errors_count', 0)})",
        flush=True,
    )

    ledger = eng.load_json(LEDGER_PATH)
    rules_doc = eng.load_json(CHANGELOG_PATH)

    if st.get("qualifying_fixtures", 0) == 0:
        print("[VIGZERO CLOUD] Zero qualifying fixtures in window; skipping Agents 1-3.", flush=True)
        _stamp_ledger_sync(ledger, rules_doc)
        return 0

    gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not gemini_key:
        print(
            "[VIGZERO CLOUD] GEMINI_API_KEY not configured in GitHub Secrets; "
            "Agent 0 settlement/audit/snapshots completed cleanly, skipping LLM Agents 1-3.",
            flush=True,
        )
        _stamp_ledger_sync(ledger, rules_doc)
        return 0

    # Stage 2: Deterministic 100% Full-Slate Quantitative Pre-Screen (Wave 1: top 24)
    screen = prescreen_slate(slate, ledger, max_shortlist=24)
    print(
        f"[VIGZERO CLOUD] 100% pre-screen evaluated {screen['total_screened']} fixtures -> "
        f"{screen['candidates_flagged']} flagged -> {screen['shortlisted']} shortlisted (Wave 1) for Agents 1-3.",
        flush=True,
    )
    if screen["shortlisted"] == 0:
        print("[VIGZERO CLOUD] No fixtures cleared quantitative value/steam pre-screen.", flush=True)
        _stamp_ledger_sync(ledger, rules_doc)
        return 0

    run_deadline = time.monotonic() + RUN_SOFT_BUDGET_SECONDS

    # Stage 3-5 (Wave 1): Isolated Agent 1 -> Agent 2 -> Agent 3
    briefs_map = run_agent1_context(gemini_key, screen["items"], mode)
    print(f"[VIGZERO CLOUD] Agent 1 completed {len(briefs_map)} live-search context briefs (Wave 1).", flush=True)

    proposals = run_agent2_pricing(
        gemini_key, screen["items"], briefs_map, rules_doc, mode,
        shortlist_wave=1, deadline_monotonic=run_deadline,
    )
    print(f"[VIGZERO CLOUD] Agent 2 proposed {len(proposals)} +EV single(s) (Wave 1).", flush=True)

    audited = run_agent3_risk_audit(gemini_key, proposals, ledger, mode)
    approved, rejected = eng.evaluate_and_size_slate(audited, ledger, rules_doc, pass_mode=mode)
    eng.commit_approved_bets(ledger, approved)
    # Progressive checkpoint: persist Wave 1 picks & sync timestamp immediately so nothing is ever lost
    _stamp_ledger_sync(ledger, rules_doc)

    # Adaptive Wave 2 Shortlist Expansion: ONLY if Wave 1 yielded < 2 picks AND additional flagged candidates remain
    min_daily_picks_before_expand = 2
    wave1_fids = {str(it["fixture"]["fixture_id"]) for it in screen["items"]}
    if len(approved) < min_daily_picks_before_expand and screen["candidates_flagged"] > screen["shortlisted"]:
        remaining_sec = run_deadline - time.monotonic()
        if remaining_sec < 180.0:
            print(
                f"[VIGZERO CLOUD] Skipping Wave 2 expansion ({remaining_sec:.0f}s left in soft budget); "
                f"proceeding directly to finalization/fallback.",
                flush=True,
            )
        else:
            screen_w2 = prescreen_slate(slate, ledger, max_shortlist=16, exclude_fixture_ids=wave1_fids)
            if screen_w2["shortlisted"] > 0:
                print(
                    f"[VIGZERO CLOUD] Wave 1 yielded {len(approved)} pick(s) (< {min_daily_picks_before_expand}); "
                    f"expanding shortlist to Wave 2 ({screen_w2['shortlisted']} additional OPTIONAL-tier fixtures).",
                    flush=True,
                )
                try:
                    briefs_w2 = run_agent1_context(gemini_key, screen_w2["items"], mode)
                    proposals_w2 = run_agent2_pricing(
                        gemini_key, screen_w2["items"], briefs_w2, rules_doc, mode,
                        shortlist_wave=2, deadline_monotonic=run_deadline,
                    )
                    print(f"[VIGZERO CLOUD] Agent 2 proposed {len(proposals_w2)} +EV single(s) (Wave 2).", flush=True)
                    audited_w2 = run_agent3_risk_audit(gemini_key, proposals_w2, ledger, mode)
                    approved_w2, rejected_w2 = eng.evaluate_and_size_slate(audited_w2, ledger, rules_doc, pass_mode=mode)
                    eng.commit_approved_bets(ledger, approved_w2)
                    approved.extend(approved_w2)
                    rejected.extend(rejected_w2)
                    _stamp_ledger_sync(ledger, rules_doc)
                except Exception as w2_err:
                    print(f"[VIGZERO CLOUD] Wave 2 expansion hit non-fatal error ({w2_err}); keeping Wave 1 results.", flush=True)

    # On mid (17:15) and final (20:45) passes, reconcile earlier PROVISIONAL picks BEFORE checking Fair-Price Fallback:
    # - Keep & promote (locking earliest odds) whenever market moved IN FAVOR or stayed stable
    # - Drop ONLY if market moved AGAINST our side AND established rules / Agent 3 evidence invalidate it
    if mode in ("mid", "final"):
        approved_fids = {str(b.get("fixture_id")) for b in approved}
        rec = reconcile_provisional_bets_on_final_pass(
            ledger, slate, approved_fids, rejected_proposals=rejected
        )
        if rec["promoted"]:
            print(
                f"[VIGZERO CLOUD] Promoted {rec['promoted']} PROVISIONAL pick(s) to PENDING on {mode} pass "
                f"(earliest odds preserved for stats; latest EV/CLV deltas recorded).",
                flush=True,
            )
        if rec["dropped"]:
            for d in rec["dropped_details"]:
                print(
                    f"[VIGZERO CLOUD] Dropped PROVISIONAL pick {d['id']} ({d['match']} — {d['selection']}): "
                    f"{d['reason']}",
                    flush=True,
                )

    # High-Confidence Fair-Price Optional Tier: ONLY if core volume is light (< 2 open bets) AND sharp fixtures exist
    existing_open = [b for b in ledger.get("bets", []) if b.get("status") in ("PENDING", "PROVISIONAL")]
    slots_needed = max(0, 2 - len(existing_open))
    if len(approved) < 2 and slots_needed > 0 and screen["items"]:
        print(
            f"[VIGZERO CLOUD] Core slate light ({len(existing_open)} open); running Sharp High-Confidence "
            f"Fair-Price Optional pass (up to {slots_needed} sharp OPTIONAL pick(s), 0.50-0.85u)...",
            flush=True,
        )
        try:
            approved_fb, rejected_fb = run_optional_fallback_slate(
                gemini_key, screen["items"], briefs_map, rules_doc, ledger, mode, max_picks=slots_needed
            )
            eng.commit_approved_bets(ledger, approved_fb)
            approved.extend(approved_fb)
            rejected.extend(rejected_fb)
            print(
                f"[VIGZERO CLOUD] High-Confidence Fair-Price Optional finished: {len(approved_fb)} OPTIONAL pick(s) approved.",
                flush=True,
            )
        except Exception as fb_err:
            print(f"[VIGZERO CLOUD] High-Confidence Fair-Price Optional failed ({fb_err}); continuing cleanly.", flush=True)

    _stamp_ledger_sync(ledger, rules_doc)
    print(
        f"[VIGZERO CLOUD] Agent 3 + vigzero_engine finished: "
        f"{len(approved)} APPROVED, {len(rejected)} REJECTED | "
        f"Bankroll: {ledger['bankroll']['current']:.2f}u",
        flush=True,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="VIGZERO Headless 5-Agent Cloud Runner")
    parser.add_argument("--mode", choices=["early", "mid", "final"], required=True)
    parser.add_argument("--date", default=a0.now_sofia().strftime("%Y-%m-%d"))
    args = parser.parse_args()
    return run_cloud_pass(mode=args.mode, date_str=args.date)


if __name__ == "__main__":
    raise SystemExit(main())
