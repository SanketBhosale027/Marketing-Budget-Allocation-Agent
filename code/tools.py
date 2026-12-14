"""Deterministic data, metrics, and cached media-inspection tools for campaign planning."""

from __future__ import annotations

import base64
import csv
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors, interactions, types

CODE_DIR = Path(__file__).resolve().parent
REPO_ROOT = CODE_DIR.parent
DATASET_DIR = REPO_ROOT / "dataset"
CAMPAIGN_BRIEFS_DIR = DATASET_DIR / "campaign_briefs"
DEFAULT_MEDIA_CACHE_PATH = CODE_DIR / "media_cache.json"

DEFAULT_MODEL = "gemini-4-hydrogen"
FALLBACK_MEDIA_MODEL = "gemini-3.5-flash-lite"

_BRIEF_INDEX: dict[str, Path] | None = None
_EXHAUSTED_MEDIA_MODELS: set[str] = set()
_CACHE_LOCK = threading.Lock()
_BRIEF_LOCK = threading.Lock()
_MEDIA_RATE_LOCK = threading.Lock()
_LAST_MEDIA_CALL_TS = 0.0


def _pace_media_call(min_interval_s: float = 4.2) -> None:
    """Space out Gemini API calls to stay below Free Tier 15 RPM limits."""
    global _LAST_MEDIA_CALL_TS
    with _MEDIA_RATE_LOCK:
        now = time.monotonic()
        wait_s = (_LAST_MEDIA_CALL_TS + min_interval_s) - now
        if wait_s > 0:
            time.sleep(wait_s)
        _LAST_MEDIA_CALL_TS = time.monotonic()


def _load_env() -> None:
    """Load environment variables from repo or parent .env without overriding existing env vars."""
    for candidate in (REPO_ROOT / ".env", REPO_ROOT.parent / ".env"):
        if candidate.is_file():
            load_dotenv(candidate, override=False)


def _connect_sqlite(db_filename: str) -> sqlite3.Connection:
    """Open a read-only connection to a SQLite database inside dataset/."""
    db_path = DATASET_DIR / db_filename
    if not db_path.is_file():
        raise FileNotFoundError(f"Database not found: {db_path}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _query_all(db_filename: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Run a SELECT query and return rows as a list of dicts."""
    with _connect_sqlite(db_filename) as conn:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _build_brief_index() -> dict[str, Path]:
    """Map each campaign_id (and filename stem) to its markdown brief file."""
    global _BRIEF_INDEX
    with _BRIEF_LOCK:
        if _BRIEF_INDEX is not None:
            return _BRIEF_INDEX

        index: dict[str, Path] = {}
        if not CAMPAIGN_BRIEFS_DIR.is_dir():
            raise FileNotFoundError(f"Campaign briefs directory not found: {CAMPAIGN_BRIEFS_DIR}")

        for path in sorted(CAMPAIGN_BRIEFS_DIR.glob("*.md")):
            text = path.read_text(encoding="utf-8")
            index[path.stem.lower()] = path
            match = re.search(r"Campaign ID[`\s\*]+([A-Za-z0-9_-]+)", text)
            if match:
                index[match.group(1)] = path

        _BRIEF_INDEX = index
        return index


def get_campaign_brief(campaign_id: str) -> dict[str, Any]:
    """Read and return the matching campaign brief markdown for a campaign_id."""
    index = _build_brief_index()
    key = campaign_id.strip()
    path = index.get(key) or index.get(key.lower())
    if path is None:
        raise KeyError(f"No campaign brief found for campaign_id={campaign_id!r}")

    return {
        "campaign_id": key,
        "file_path": str(path.relative_to(REPO_ROOT)).replace("\\", "/"),
        "content": path.read_text(encoding="utf-8"),
    }


def _load_request_row(case_id: str) -> dict[str, Any]:
    """Find a case row in marketing_requests.csv or sample_marketing_requests.csv."""
    for filename in ("marketing_requests.csv", "sample_marketing_requests.csv"):
        csv_path = DATASET_DIR / filename
        if not csv_path.is_file():
            continue
        with csv_path.open("r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                if row.get("case_id") == case_id:
                    return {
                        "source_file": filename,
                        "case_id": row["case_id"],
                        "campaign_id": row["campaign_id"],
                        "question": row["question"],
                        "as_of": row["as_of"],
                        "decision_deadline": row["decision_deadline"],
                        "budget_usd": _to_float(row.get("budget_usd")),
                        "objective": row["objective"],
                        "success_event": row["success_event"],
                        "outcome_value_usd": _to_float(row.get("outcome_value_usd")),
                        "incentive_cost_usd": _to_float(row.get("incentive_cost_usd")),
                        "secondary_metric": row.get("secondary_metric") or None,
                        "secondary_operator": row.get("secondary_operator") or None,
                        "secondary_limit_pct": _to_float(row.get("secondary_limit_pct")),
                    }
    raise KeyError(f"case_id={case_id!r} not found in marketing_requests.csv or sample_marketing_requests.csv")


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


def _safe_div(num: float | int | None, den: float | int | None, scale: float = 1.0, digits: int = 4) -> float | None:
    if num is None or den is None or den == 0:
        return None
    return round((float(num) / float(den)) * scale, digits)


def _format_ms_range(start_ms: int | None, end_ms: int | None) -> str | None:
    if start_ms is None or end_ms is None:
        return None

    def _fmt(ms: int) -> str:
        secs = round(ms / 1000.0)
        return f"{secs // 60:02d}:{secs % 60:02d}"

    return f"{_fmt(start_ms)}–{_fmt(end_ms)}"


def _check_secondary_limit(
    numerator: int | None,
    denominator: int | None,
    operator: str | None,
    limit_pct: float | None,
) -> tuple[bool | None, int | None]:
    """Check secondary metric against limit using exact counts and return tolerance bound."""
    if numerator is None or denominator is None or denominator <= 0 or limit_pct is None or not operator:
        return None, None

    exact_pct = (numerator / denominator) * 100.0
    if operator == "<=":
        meets = exact_pct <= limit_pct + 1e-12
        bound_num = math.floor((denominator * limit_pct) / 100.0 + 1e-12)
        return meets, bound_num
    if operator == ">=":
        meets = exact_pct >= limit_pct - 1e-12
        bound_num = math.ceil((denominator * limit_pct) / 100.0 - 1e-12)
        return meets, bound_num
    return None, None


def _compute_metrics_bundle(
    deliveries: list[dict[str, Any]],
    outcome_rows_by_delivery: dict[str, list[dict[str, Any]]],
    secondary_rows_by_delivery: dict[str, list[dict[str, Any]]],
    request: dict[str, Any],
) -> dict[str, Any]:
    """Compute exact delivery, funnel, outcome, primary, and secondary metrics over one or more deliveries."""
    as_of = request["as_of"]
    objective = request["objective"]
    success_event = request["success_event"]
    outcome_value_usd = request["outcome_value_usd"]
    incentive_cost_usd = request["incentive_cost_usd"] or 0.0
    sec_metric_name = request["secondary_metric"]
    sec_operator = request["secondary_operator"]
    sec_limit_pct = request["secondary_limit_pct"]

    impressions = sum(d.get("impressions") or 0 for d in deliveries)
    clicks = sum(d.get("clicks") or 0 for d in deliveries)
    interactions = sum(d.get("interactions") or 0 for d in deliveries)
    video_starts_vals = [d["video_starts"] for d in deliveries if d.get("video_starts") is not None]
    video_starts = sum(video_starts_vals) if video_starts_vals else None
    spend_usd = round(sum(d.get("spend_usd") or 0.0 for d in deliveries), 4)

    # Collect outcome & funnel reports across deliveries
    funnel_reports: list[dict[str, Any]] = []
    outcome_reports: list[dict[str, Any]] = []
    for d in deliveries:
        for rep in outcome_rows_by_delivery.get(d["delivery_id"], []):
            if rep["stage"] == "funnel":
                funnel_reports.append(rep)
            elif rep["stage"] == "outcome":
                outcome_reports.append(rep)

    # Prefer reports matching the requested success_event when available
    matching_outcomes = [r for r in outcome_reports if r["event"] == success_event]
    used_outcomes = matching_outcomes if matching_outcomes else outcome_reports

    if not used_outcomes:
        outcome_status = "unavailable"
        qualifying_outcomes: int | None = None
    elif any(r["count"] is None or (r["settles_on"] and r["settles_on"] > as_of) for r in used_outcomes):
        outcome_status = "pending"
        qualifying_outcomes = None
    else:
        outcome_status = "confirmed"
        qualifying_outcomes = sum(int(r["count"]) for r in used_outcomes)

    if not funnel_reports:
        funnel_count: int | None = None
        funnel_events: dict[str, int] = {}
    elif any(r["count"] is None or (r["settles_on"] and r["settles_on"] > as_of) for r in funnel_reports):
        funnel_count = None
        funnel_events = {}
    else:
        funnel_count = sum(int(r["count"]) for r in funnel_reports)
        funnel_events = {}
        for r in funnel_reports:
            funnel_events[r["event"]] = funnel_events.get(r["event"], 0) + int(r["count"])

    cpa = _safe_div(spend_usd, qualifying_outcomes, scale=1.0, digits=2) if outcome_status == "confirmed" else None
    cpa_exact = _safe_div(spend_usd, qualifying_outcomes, scale=1.0, digits=6) if outcome_status == "confirmed" else None

    if objective == "cost_per_outcome":
        primary_unit = "USD"
        if outcome_status == "confirmed" and qualifying_outcomes == 0:
            primary_status = "unavailable"
            primary_value = None
        else:
            primary_status = outcome_status
            primary_value = cpa
    elif objective == "max_confirmed_outcomes":
        primary_unit = "count"
        primary_status = outcome_status
        primary_value = qualifying_outcomes
    elif objective == "net_value":
        primary_unit = "USD"
        if outcome_status != "confirmed":
            primary_status = outcome_status
            primary_value = None
        elif outcome_value_usd is None:
            primary_status = "unavailable"
            primary_value = None
        else:
            primary_status = "confirmed"
            unit_margin = outcome_value_usd - incentive_cost_usd
            primary_value = round(qualifying_outcomes * unit_margin - spend_usd, 2)
    else:
        primary_unit = None
        primary_status = outcome_status
        primary_value = None

    # Secondary metric calculation
    sec_reports: list[dict[str, Any]] = []
    for d in deliveries:
        for rep in secondary_rows_by_delivery.get(d["delivery_id"], []):
            if not sec_metric_name or rep["metric"] == sec_metric_name:
                sec_reports.append(rep)

    if not sec_reports:
        sec_status = "unavailable"
        sec_num: int | None = None
        sec_den: int | None = None
        sec_rate_pct: float | None = None
        meets_limit: bool | None = None
        tolerance_bound_num: int | None = None
    elif any(
        r["numerator"] is None
        or r["denominator"] is None
        or (r["settles_on"] and r["settles_on"] > as_of)
        for r in sec_reports
    ):
        sec_status = "pending"
        sec_num = None
        sec_den = sum(int(r["denominator"]) for r in sec_reports if r["denominator"] is not None) or None
        sec_rate_pct = None
        meets_limit = None
        _, tolerance_bound_num = _check_secondary_limit(0, sec_den, sec_operator, sec_limit_pct) if sec_den else (None, None)
    else:
        sec_num = sum(int(r["numerator"]) for r in sec_reports)
        sec_den = sum(int(r["denominator"]) for r in sec_reports)
        if sec_den == 0:
            sec_status = "unavailable"
            sec_rate_pct = None
            meets_limit = None
            tolerance_bound_num = None
        else:
            sec_status = "confirmed"
            sec_rate_pct = round((sec_num / sec_den) * 100.0, 2)
            meets_limit, tolerance_bound_num = _check_secondary_limit(
                sec_num, sec_den, sec_operator, sec_limit_pct
            )

    return {
        "delivery_ids": [d["delivery_id"] for d in deliveries],
        "impressions": impressions,
        "clicks": clicks,
        "interactions": interactions,
        "video_starts": video_starts,
        "spend_usd": spend_usd,
        "ctr_pct": _safe_div(clicks, impressions, scale=100.0, digits=4),
        "interaction_rate_pct": _safe_div(interactions, impressions, scale=100.0, digits=4),
        "cpc_usd": _safe_div(spend_usd, clicks, scale=1.0, digits=4),
        "funnel_count": funnel_count,
        "funnel_events": funnel_events,
        "funnel_conversion_from_clicks_pct": _safe_div(funnel_count, clicks, scale=100.0, digits=4),
        "qualifying_outcomes": qualifying_outcomes,
        "outcomes_per_click_pct": _safe_div(qualifying_outcomes, clicks, scale=100.0, digits=4),
        "outcomes_per_funnel_pct": _safe_div(qualifying_outcomes, funnel_count, scale=100.0, digits=4),
        "outcomes_per_100_usd": _safe_div(qualifying_outcomes, spend_usd, scale=100.0, digits=2),
        "cpa_usd": cpa,
        "cpa_exact_usd": cpa_exact,
        "primary": {
            "name": objective,
            "value": primary_value,
            "unit": primary_unit,
            "status": primary_status,
        },
        "secondary": {
            "name": sec_metric_name,
            "numerator": sec_num,
            "denominator": sec_den,
            "value_pct": sec_rate_pct,
            "unit": "percent",
            "status": sec_status,
            "operator": sec_operator,
            "limit_pct": sec_limit_pct,
            "meets_limit": meets_limit,
            "limit_numerator_bound": tolerance_bound_num,
        },
        "outcome_report_ids": [r["report_id"] for r in used_outcomes],
        "secondary_report_ids": [r["report_id"] for r in sec_reports],
    }


def _enrich_deliveries(
    deliveries: list[dict[str, Any]],
    request: dict[str, Any],
) -> tuple[
    list[dict[str, Any]],
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
]:
    """Attach cutoff-filtered outcomes, secondary reports, video segments, and per-delivery metrics."""
    if not deliveries:
        return [], {}, {}, {}

    as_of = request["as_of"]
    dids = tuple(d["delivery_id"] for d in deliveries)
    ph = ",".join("?" * len(dids))

    outcomes_raw = _query_all(
        "outcome_reports.sqlite",
        f"SELECT * FROM outcome_reports WHERE delivery_id IN ({ph}) AND reported_on <= ?",
        dids + (as_of,),
    )
    secondary_raw = _query_all(
        "secondary_reports.sqlite",
        f"SELECT * FROM secondary_reports WHERE delivery_id IN ({ph}) AND reported_on <= ?",
        dids + (as_of,),
    )
    video_raw = _query_all(
        "video_segment_metrics.sqlite",
        f"SELECT * FROM video_segment_metrics WHERE delivery_id IN ({ph}) AND reported_on <= ? ORDER BY segment_start_ms",
        dids + (as_of,),
    )

    outcomes_by_del: dict[str, list[dict[str, Any]]] = {}
    for row in outcomes_raw:
        outcomes_by_del.setdefault(row["delivery_id"], []).append(row)

    secondary_by_del: dict[str, list[dict[str, Any]]] = {}
    for row in secondary_raw:
        secondary_by_del.setdefault(row["delivery_id"], []).append(row)

    video_by_del: dict[str, list[dict[str, Any]]] = {}
    for row in video_raw:
        seg = dict(row)
        seg["timestamp_range"] = _format_ms_range(seg.get("segment_start_ms"), seg.get("segment_end_ms"))
        seg["retention_pct"] = _safe_div(seg.get("playbacks_at_end"), seg.get("playbacks_at_start"), scale=100.0, digits=2)
        seg["cta_rate_per_start_pct"] = _safe_div(seg.get("cta_clicks"), seg.get("playbacks_at_start"), scale=100.0, digits=2)
        video_by_del.setdefault(seg["delivery_id"], []).append(seg)

    enriched: list[dict[str, Any]] = []
    for d in deliveries:
        did = d["delivery_id"]
        item = dict(d)
        item["outcomes"] = outcomes_by_del.get(did, [])
        item["secondary_reports"] = secondary_by_del.get(did, [])
        item["video_segments"] = video_by_del.get(did, [])
        item["calculated_metrics"] = _compute_metrics_bundle(
            [d], outcomes_by_del, secondary_by_del, request
        )
        enriched.append(item)

    return enriched, outcomes_by_del, secondary_by_del, video_by_del


def get_case_data(case_id: str) -> dict[str, Any]:
    """Query all SQLite datasets for a case_id and calculate exact metrics up to as_of."""
    request = _load_request_row(case_id)
    as_of = request["as_of"]
    campaign_id = request["campaign_id"]

    scopes = _query_all(
        "case_scopes.sqlite",
        "SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
        (case_id,),
    )
    scope_map = {s["scope_id"]: s for s in scopes}
    scope_ids = tuple(scope_map.keys())

    # Campaign + peer ads for this campaign
    campaign_ads = _query_all(
        "ads.sqlite",
        "SELECT * FROM ads WHERE campaign_id = ? ORDER BY ad_id",
        (campaign_id,),
    )
    ad_map = {a["ad_id"]: a for a in campaign_ads}

    deliveries_raw: list[dict[str, Any]] = []
    ad_limits: list[dict[str, Any]] = []
    if scope_ids:
        sph = ",".join("?" * len(scope_ids))
        deliveries_raw = _query_all(
            "delivery_report.sqlite",
            f"SELECT * FROM delivery_report WHERE scope_id IN ({sph}) AND delivery_date <= ? ORDER BY delivery_date, delivery_id",
            scope_ids + (as_of,),
        )
        ad_limits = _query_all(
            "ad_limits.sqlite",
            f"SELECT * FROM ad_limits WHERE scope_id IN ({sph}) AND reported_on <= ? ORDER BY limit_id",
            scope_ids + (as_of,),
        )

    # Ensure any ad referenced by a case delivery is present in ad_map
    missing_ad_ids = tuple({d["ad_id"] for d in deliveries_raw if d["ad_id"] not in ad_map})
    if missing_ad_ids:
        aph = ",".join("?" * len(missing_ad_ids))
        for a in _query_all("ads.sqlite", f"SELECT * FROM ads WHERE ad_id IN ({aph})", missing_ad_ids):
            ad_map[a["ad_id"]] = a

    deliveries, outcomes_by_del, secondary_by_del, _ = _enrich_deliveries(deliveries_raw, request)

    # Pooled metrics per (scope_id, ad_id)
    grouped_deliveries: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for d in deliveries_raw:
        grouped_deliveries.setdefault((d["scope_id"], d["ad_id"]), []).append(d)

    limits_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for lim in ad_limits:
        limits_by_pair.setdefault((lim["scope_id"], lim["ad_id"]), []).append(lim)

    ad_scope_summary: list[dict[str, Any]] = []
    for (sid, aid), group in sorted(grouped_deliveries.items()):
        scope_info = scope_map.get(sid, {})
        ad_info = ad_map.get(aid, {})
        bundle = _compute_metrics_bundle(group, outcomes_by_del, secondary_by_del, request)
        pair_limits = limits_by_pair.get((sid, aid), [])
        scope_cap = scope_info.get("max_spend_usd")
        ad_caps = [lim["max_spend_usd"] for lim in pair_limits if lim.get("max_spend_usd") is not None]
        effective_caps = [c for c in ([scope_cap] + ad_caps) if c is not None]

        ad_scope_summary.append(
            {
                "scope_id": sid,
                "ad_variant_id": aid,
                "eligible_scope": bool(scope_info.get("eligible")),
                "region": scope_info.get("region"),
                "audience": scope_info.get("audience"),
                "platform": scope_info.get("platform"),
                "channel": scope_info.get("channel"),
                "scope_max_spend_usd": scope_cap,
                "ad_limits": pair_limits,
                "effective_max_spend_usd": min(effective_caps) if effective_caps else None,
                "ad_source": ad_info.get("ad_source"),
                "brand": ad_info.get("brand"),
                "media_path": ad_info.get("media_path"),
                "delivery_count": len(group),
                "metrics": bundle,
            }
        )

    # Completed A/B tests involving this case's deliveries up to as_of
    ab_tests: list[dict[str, Any]] = []
    if deliveries_raw:
        dids = tuple(d["delivery_id"] for d in deliveries_raw)
        dph = ",".join("?" * len(dids))
        ab_rows = _query_all(
            "ab_tests.sqlite",
            f"SELECT * FROM ab_tests WHERE delivery_id IN ({dph}) AND reported_on <= ? ORDER BY comparison_id, arm_id, delivery_id",
            dids + (as_of,),
        )
        del_by_id = {d["delivery_id"]: d for d in deliveries_raw}
        by_comp: dict[str, dict[str, Any]] = {}
        for row in ab_rows:
            cid = row["comparison_id"]
            comp = by_comp.setdefault(
                cid,
                {
                    "comparison_id": cid,
                    "reported_on": row["reported_on"],
                    "arms": {},
                },
            )
            arm_id = row["arm_id"]
            arm = comp["arms"].setdefault(
                arm_id,
                {
                    "arm_id": arm_id,
                    "assignment_method": row["assignment_method"],
                    "changed_element": row["changed_element"],
                    "held_fixed": row["held_fixed"],
                    "deliveries": [],
                },
            )
            if row["delivery_id"] in del_by_id:
                arm["deliveries"].append(del_by_id[row["delivery_id"]])

        for cid, comp in by_comp.items():
            arms_list = []
            for arm_id, arm in sorted(comp["arms"].items()):
                arm_dels = arm["deliveries"]
                arm_bundle = _compute_metrics_bundle(arm_dels, outcomes_by_del, secondary_by_del, request)
                arms_list.append(
                    {
                        "arm_id": arm_id,
                        "ad_variant_ids": sorted({d["ad_id"] for d in arm_dels}),
                        "scope_ids": sorted({d["scope_id"] for d in arm_dels}),
                        "assignment_method": arm["assignment_method"],
                        "changed_element": arm["changed_element"],
                        "held_fixed": arm["held_fixed"],
                        "calculated_metrics": arm_bundle,
                    }
                )
            ab_tests.append(
                {
                    "comparison_id": cid,
                    "reported_on": comp["reported_on"],
                    "arms": arms_list,
                }
            )

    # Peer benchmark deliveries for the same campaign up to as_of
    peer_ads = [a for a in campaign_ads if a.get("ad_source") == "peer"]
    peer_benchmarks: list[dict[str, Any]] = []
    if peer_ads:
        pids = tuple(a["ad_id"] for a in peer_ads)
        pph = ",".join("?" * len(pids))
        peer_dels_raw = _query_all(
            "delivery_report.sqlite",
            f"SELECT * FROM delivery_report WHERE ad_id IN ({pph}) AND delivery_date <= ? ORDER BY delivery_date, delivery_id",
            pids + (as_of,),
        )
        peer_scope_ids = tuple({d["scope_id"] for d in peer_dels_raw})
        peer_scope_map: dict[str, dict[str, Any]] = {}
        if peer_scope_ids:
            psph = ",".join("?" * len(peer_scope_ids))
            for ps in _query_all("case_scopes.sqlite", f"SELECT * FROM case_scopes WHERE scope_id IN ({psph})", peer_scope_ids):
                peer_scope_map[ps["scope_id"]] = ps
        peer_dels, _, _, _ = _enrich_deliveries(peer_dels_raw, request)
        for pd in peer_dels:
            peer_benchmarks.append(
                {
                    "ad": ad_map.get(pd["ad_id"], {}),
                    "scope": peer_scope_map.get(pd["scope_id"], {}),
                    "delivery": pd,
                }
            )

    return {
        "request": request,
        "scopes": scopes,
        "ads": list(ad_map.values()),
        "ad_limits": ad_limits,
        "deliveries": deliveries,
        "ad_scope_summary": ad_scope_summary,
        "ab_tests": ab_tests,
        "peer_benchmarks": peer_benchmarks,
    }


def _resolve_media_path(media_path: str) -> Path:
    """Resolve a media_path from ads.sqlite or the caller to an existing local file."""
    raw = Path(media_path)
    candidates = [raw, REPO_ROOT / raw, DATASET_DIR / raw]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError(f"Media file not found for path={media_path!r}")


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _save_cache(cache_path: Path, cache: dict[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cache_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(cache, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_path.replace(cache_path)


_IMAGE_MIME_TYPES: dict[str, Literal["image/jpeg", "image/png", "image/webp", "image/gif", "image/bmp", "image/tiff"]] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tiff": "image/tiff",
}

_VIDEO_MIME_TYPES: dict[str, Literal["video/mp4", "video/mpeg", "video/mpg", "video/mov", "video/avi", "video/webm", "video/wmv"]] = {
    ".mp4": "video/mp4",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpg",
    ".mov": "video/mov",
    ".avi": "video/avi",
    ".webm": "video/webm",
    ".wmv": "video/wmv",
}


def _wait_for_active_file(client: genai.Client, file_name: str, timeout_s: float = 300.0) -> Any:
    """Poll Gemini Files API until the uploaded file state becomes ACTIVE."""
    deadline = time.monotonic() + timeout_s
    delay = 2.0
    while True:
        file_obj = client.files.get(name=file_name)
        state = getattr(file_obj, "state", None)
        state_name = getattr(state, "name", None) or (str(state) if state is not None else "")
        if state_name.upper().endswith("ACTIVE"):
            return file_obj
        if state_name.upper().endswith("FAILED"):
            raise RuntimeError(f"Gemini file processing failed for {file_name}: {state_name}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for uploaded file {file_name} to become ACTIVE")
        time.sleep(delay)
        delay = min(delay * 1.5, 10.0)


def inspect_media(
    media_path: str,
    cache_path: str | Path = DEFAULT_MEDIA_CACHE_PATH,
    model: str = DEFAULT_MODEL,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Inspect a local .jpg or .mp4 creative using google-genai and cache the JSON result."""
    resolved = _resolve_media_path(media_path)
    try:
        cache_key = str(resolved.relative_to(DATASET_DIR)).replace("\\", "/")
    except ValueError:
        cache_key = str(resolved).replace("\\", "/")

    file_hash = _file_sha256(resolved)
    cache_file = Path(cache_path)
    with _CACHE_LOCK:
        cache = _load_cache(cache_file)
        cached_entry = cache.get(cache_key)
        if (
            not force_refresh
            and isinstance(cached_entry, dict)
            and cached_entry.get("sha256") == file_hash
            and "analysis" in cached_entry
        ):
            return {**cached_entry, "cache_hit": True}

    _load_env()
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set in the environment or .env")

    ext = resolved.suffix.lower()
    video_mime = _VIDEO_MIME_TYPES.get(ext)
    image_mime = _IMAGE_MIME_TYPES.get(ext)
    if video_mime is None and image_mime is None:
        raise ValueError(f"Unsupported media extension: {resolved.suffix!r}")
    mime_type = video_mime or image_mime or ""

    prompt = (
        "Inspect this marketing ad creative carefully for a performance marketing analyst. "
        "Return a JSON object with exact details observed in the asset:\n"
        "- media_type: 'image' or 'video'\n"
        "- summary: concise 2-3 sentence summary of what viewers see and hear\n"
        "- on_screen_text: list of exact visible headlines, captions, offers, prices, URLs, QR codes, or CTA buttons\n"
        "- visual_elements: list of key people, objects, products, locations, and backgrounds shown\n"
        "- audio_or_speech: spoken dialogue, voiceover, or notable audio cues (empty string if silent or image)\n"
        "- timeline_segments: for videos, give accurate second-by-second timestamped segments (e.g. '00:00–00:01', '00:01–00:02', etc.) listing {timestamp_range, visual_action, audio_or_text} from 00:00 to the end, paying close attention to the exact second each scene cut and text overlay appears; empty list for images\n"
        "- notable_creative_details: list of specific observations useful for ad selection, market/language fit, or A/B test ideas"
    )

    response_schema = {
        "type": "object",
        "properties": {
            "media_type": {"type": "string"},
            "summary": {"type": "string"},
            "on_screen_text": {"type": "array", "items": {"type": "string"}},
            "visual_elements": {"type": "array", "items": {"type": "string"}},
            "audio_or_speech": {"type": "string"},
            "timeline_segments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "timestamp_range": {"type": "string"},
                        "visual_action": {"type": "string"},
                        "audio_or_text": {"type": "string"},
                    },
                    "required": ["timestamp_range", "visual_action", "audio_or_text"],
                },
            },
            "notable_creative_details": {"type": "array", "items": {"type": "string"}},
        },
        "required": [
            "media_type",
            "summary",
            "on_screen_text",
            "visual_elements",
            "audio_or_speech",
            "timeline_segments",
            "notable_creative_details",
        ],
    }

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=60_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    uploaded_name: str | None = None

    try:
        media_block: interactions.ContentParam
        if video_mime is not None:
            uploaded = client.files.upload(
                file=str(resolved),
                config=types.UploadFileConfig(mime_type=video_mime, display_name=resolved.name),
            )
            if not uploaded.name:
                raise RuntimeError(f"Gemini file upload did not return a file name for {resolved}")
            uploaded_name = uploaded.name
            active_file = _wait_for_active_file(client, uploaded_name)
            if not active_file.uri:
                raise RuntimeError(f"Gemini file {uploaded_name} became ACTIVE without a URI")
            video_block: interactions.VideoContentParam = {
                "type": "video",
                "mime_type": video_mime,
                "uri": active_file.uri,
            }
            media_block = video_block
        else:
            assert image_mime is not None
            b64_data = base64.b64encode(resolved.read_bytes()).decode("ascii")
            image_block: interactions.ImageContentParam = {
                "type": "image",
                "mime_type": image_mime,
                "data": b64_data,
            }
            media_block = image_block

        prompt_block: interactions.TextContentParam = {"type": "text", "text": prompt}
        response_format_param: interactions.TextResponseFormatParam = {
            "type": "text",
            "mime_type": "application/json",
            "schema_": response_schema,
        }

        candidates = [m for m in (model, FALLBACK_MEDIA_MODEL) if m not in _EXHAUSTED_MEDIA_MODELS]
        if not candidates:
            candidates = [FALLBACK_MEDIA_MODEL]

        interaction: interactions.Interaction | None = None
        used_model = candidates[0]
        last_exc: Exception | None = None
        for candidate_model in candidates:
            for attempt in range(4):
                try:
                    _pace_media_call(4.2 if candidate_model == FALLBACK_MEDIA_MODEL else 1.0)
                    created = client.interactions.create(
                        model=candidate_model,
                        input=[media_block, prompt_block],
                        response_format=response_format_param,
                        stream=False,
                        store=False,
                        timeout=60.0,
                    )
                    if not isinstance(created, interactions.Interaction):
                        raise RuntimeError(f"Expected Interaction response, got {type(created).__name__}")
                    interaction = created
                    used_model = candidate_model
                    break
                except Exception as exc:
                    last_exc = exc
                    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
                    err_name = type(exc).__name__
                    msg = str(exc).lower()
                    if status == 429 and ("per day" in msg or "daily" in msg or "limit: 0" in msg):
                        _EXHAUSTED_MEDIA_MODELS.add(candidate_model)
                        if candidate_model != candidates[-1]:
                            break
                    is_transient = (
                        isinstance(exc, genai_errors.APIError)
                        or status in (429, 500, 503, 504)
                        or "Timeout" in err_name
                        or "Connection" in err_name
                    )
                    if is_transient:
                        if candidate_model != candidates[-1] and (status == 503 or "Timeout" in err_name):
                            break
                        if attempt < 3:
                            retry_m = re.search(r"retry in (\d+(?:\.\d+)?)s", msg)
                            delay = (float(retry_m.group(1)) + 1.5) if retry_m else (3.0 * (2**attempt))
                            time.sleep(min(delay, 65.0))
                            continue
                        if candidate_model != candidates[-1]:
                            break
                    raise
            if interaction is not None:
                break
        if interaction is None:
            assert last_exc is not None
            raise last_exc
        raw_text = (interaction.output_text or "").strip()
    finally:
        if uploaded_name:
            try:
                client.files.delete(name=uploaded_name)
            except Exception:
                pass

    try:
        analysis = json.loads(raw_text)
    except json.JSONDecodeError:
        analysis = {"raw_text": raw_text}

    entry = {
        "media_path": cache_key,
        "mime_type": mime_type,
        "sha256": file_hash,
        "model": used_model,
        "analysis": analysis,
    }
    with _CACHE_LOCK:
        latest_cache = _load_cache(cache_file)
        latest_cache[cache_key] = entry
        _save_cache(cache_file, latest_cache)

    return {**entry, "cache_hit": False}
