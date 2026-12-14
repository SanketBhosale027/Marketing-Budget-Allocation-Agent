"""Campaign planning agent using google-genai Interactions API, strict Pydantic validation, and full raw tracing."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors, interactions, types
from pydantic import BaseModel, ConfigDict, Field, model_validator

CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

import tools  # noqa: E402

REPO_ROOT = CODE_DIR.parent
DATASET_DIR = REPO_ROOT / "dataset"
TRACES_DIR = CODE_DIR / "traces"
DEFAULT_MODEL = "gemini-4-hydrogen"
FALLBACK_MODEL = "gemini-3.5-flash-lite"

_EXHAUSTED_MODELS: set[str] = set()
_MODEL_LOCK = threading.Lock()
_RATE_LOCK = threading.Lock()
_LAST_CALL_TS = 0.0


def _pace_api_call(min_interval_s: float = 4.2) -> None:
    """Space out Gemini API calls globally so parallel workers stay under 15 RPM."""
    global _LAST_CALL_TS
    with _RATE_LOCK:
        now = time.monotonic()
        wait_s = (_LAST_CALL_TS + min_interval_s) - now
        if wait_s > 0:
            time.sleep(wait_s)
        _LAST_CALL_TS = time.monotonic()


def _clean_num(val: float | int | None) -> float | int | None:
    """Convert whole-valued floats like 55.0 to int 55 for clean CSV output."""
    if val is None:
        return None
    if isinstance(val, float) and float(val).is_integer():
        return int(val)
    return val

MetricStatus = Literal["confirmed", "pending", "unavailable", "partial_window", "projected"]


class ScopeRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_id: str = Field(..., min_length=1)


class AllocationItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ad_variant_id: str = Field(..., min_length=1)
    scope: ScopeRef
    allocation_usd: float | int = Field(..., ge=0)


class PrimaryMetric(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., min_length=1)
    value: float | int | None
    unit: str | None = None
    status: MetricStatus

    @model_validator(mode="after")
    def _check_status_value(self) -> PrimaryMetric:
        if self.status in ("pending", "unavailable") and self.value is not None:
            raise ValueError(f"Primary metric with status={self.status!r} must have value=null")
        return self


class SecondaryMetric(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., min_length=1)
    value: float | int | None
    unit: str = Field(..., min_length=1)
    status: MetricStatus
    operator: Literal["<=", ">="]
    limit: float | int
    meets_limit: bool | None
    numerator: int | None = None
    denominator: int | None = None

    @model_validator(mode="after")
    def _check_limit_fields(self) -> SecondaryMetric:
        if self.status in ("pending", "unavailable"):
            if self.value is not None:
                raise ValueError(f"Secondary metric with status={self.status!r} must have value=null")
            if self.meets_limit is not None:
                raise ValueError(f"Secondary metric with status={self.status!r} must have meets_limit=null")
        elif self.status == "confirmed" and self.value is not None and self.meets_limit is None:
            raise ValueError("Confirmed secondary metric with numeric value must set meets_limit to true or false")
        return self


class DecisionMetricItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ad_variant_id: str = Field(..., min_length=1)
    scope: ScopeRef
    spend_usd: float | int | None = None
    qualifying_outcomes: int | None = None
    primary: PrimaryMetric
    secondary: SecondaryMetric | None = None


class CreativeRecommendationItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ad_variant_id: str | None
    element: str = Field(..., min_length=1)
    proposed_change: str = Field(..., min_length=1)
    reference: str | None = None
    reason: str | None = None
    source_id: str | None = None


class ComparisonItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["analyzed", "proposed"]
    comparison_id: str | None
    arms: list[str] = Field(..., min_length=2)
    varied: list[str]
    held_fixed: list[str]
    finding: str | None = None
    decision_rule: str | None = None
    estimated_cost_usd: float | int | None = None
    available_for_test_usd: float | int | None = None
    fits_budget: bool | None = None
    fits_deadline: bool | None = None

    @model_validator(mode="after")
    def _check_comparison_fields(self) -> ComparisonItem:
        if self.status == "analyzed":
            if not self.comparison_id:
                raise ValueError("Analyzed comparison must include comparison_id")
            if not self.finding:
                raise ValueError("Analyzed comparison must include finding")
            self.decision_rule = None
        else:
            if self.comparison_id is not None:
                raise ValueError("Proposed comparison must have comparison_id=null")
            if not self.decision_rule:
                raise ValueError("Proposed comparison must include decision_rule")
            self.finding = None
        return self


class EvidenceRefItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(..., min_length=1)
    detail: str = Field(..., min_length=1)


class CampaignPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: str = Field(..., min_length=1)
    allocations_json: list[AllocationItem]
    unallocated_budget_usd: float | int = Field(..., ge=0)
    decision_metrics_json: list[DecisionMetricItem]
    creative_recommendations_json: list[CreativeRecommendationItem]
    comparisons_json: list[ComparisonItem]
    evidence_refs_json: list[EvidenceRefItem]
    rationale: str = Field(..., min_length=1)

    def to_csv_row(self) -> dict[str, Any]:
        """Serialize plan into a compact output.csv row matching dataset/output_json.md."""
        allocs = [
            {
                "ad_variant_id": item.ad_variant_id,
                "scope": {"scope_id": item.scope.scope_id},
                "allocation_usd": _clean_num(item.allocation_usd),
            }
            for item in self.allocations_json
        ]

        metrics = []
        for item in self.decision_metrics_json:
            entry: dict[str, Any] = {
                "ad_variant_id": item.ad_variant_id,
                "scope": {"scope_id": item.scope.scope_id},
            }
            if item.spend_usd is not None:
                entry["spend_usd"] = _clean_num(item.spend_usd)
            if item.qualifying_outcomes is not None:
                entry["qualifying_outcomes"] = item.qualifying_outcomes
            entry["primary"] = {
                "name": item.primary.name,
                "value": item.primary.value,
                "unit": item.primary.unit,
                "status": item.primary.status,
            }
            if item.secondary is not None:
                sec: dict[str, Any] = {
                    "name": item.secondary.name,
                    "value": item.secondary.value,
                    "unit": item.secondary.unit,
                    "status": item.secondary.status,
                    "operator": item.secondary.operator,
                    "limit": _clean_num(item.secondary.limit),
                    "meets_limit": item.secondary.meets_limit,
                }
                entry["secondary"] = sec
            metrics.append(entry)

        creatives = []
        for item in self.creative_recommendations_json:
            rec: dict[str, Any] = {
                "ad_variant_id": item.ad_variant_id,
                "element": item.element,
                "proposed_change": item.proposed_change,
            }
            if item.reference is not None:
                rec["reference"] = item.reference
            if item.reason is not None:
                rec["reason"] = item.reason
            if item.source_id is not None:
                rec["source_id"] = item.source_id
            creatives.append(rec)

        comparisons = []
        for item in self.comparisons_json:
            comp: dict[str, Any] = {
                "status": item.status,
                "comparison_id": item.comparison_id,
                "arms": item.arms,
                "varied": item.varied,
                "held_fixed": item.held_fixed,
            }
            if item.finding is not None:
                comp["finding"] = item.finding
            if item.decision_rule is not None:
                comp["decision_rule"] = item.decision_rule
            if item.estimated_cost_usd is not None:
                comp["estimated_cost_usd"] = _clean_num(item.estimated_cost_usd)
            if item.available_for_test_usd is not None:
                comp["available_for_test_usd"] = _clean_num(item.available_for_test_usd)
            if item.fits_budget is not None:
                comp["fits_budget"] = item.fits_budget
            if item.fits_deadline is not None:
                comp["fits_deadline"] = item.fits_deadline
            comparisons.append(comp)

        evidence = [{"source_id": item.source_id, "detail": item.detail} for item in self.evidence_refs_json]

        return {
            "case_id": self.case_id,
            "allocations_json": json.dumps(allocs, separators=(",", ":"), ensure_ascii=False),
            "unallocated_budget_usd": _clean_num(self.unallocated_budget_usd),
            "decision_metrics_json": json.dumps(metrics, separators=(",", ":"), ensure_ascii=False),
            "creative_recommendations_json": json.dumps(creatives, separators=(",", ":"), ensure_ascii=False),
            "comparisons_json": json.dumps(comparisons, separators=(",", ":"), ensure_ascii=False),
            "evidence_refs_json": json.dumps(evidence, separators=(",", ":"), ensure_ascii=False),
            "rationale": self.rationale,
        }


def _plan_response_schema() -> dict[str, Any]:
    """Return an explicit, $ref-free JSON Schema for Gemini structured output."""
    scope_schema = {
        "type": "object",
        "properties": {"scope_id": {"type": "string"}},
        "required": ["scope_id"],
    }
    status_enum = ["confirmed", "pending", "unavailable", "partial_window", "projected"]

    return {
        "type": "object",
        "properties": {
            "case_id": {"type": "string"},
            "allocations_json": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ad_variant_id": {"type": "string"},
                        "scope": scope_schema,
                        "allocation_usd": {"type": "number"},
                    },
                    "required": ["ad_variant_id", "scope", "allocation_usd"],
                },
            },
            "unallocated_budget_usd": {"type": "number"},
            "decision_metrics_json": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ad_variant_id": {"type": "string"},
                        "scope": scope_schema,
                        "spend_usd": {"type": "number"},
                        "qualifying_outcomes": {"type": "integer"},
                        "primary": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "value": {"type": ["number", "null"]},
                                "unit": {"type": ["string", "null"]},
                                "status": {"type": "string", "enum": status_enum},
                            },
                            "required": ["name", "value", "unit", "status"],
                        },
                        "secondary": {
                            "type": ["object", "null"],
                            "properties": {
                                "name": {"type": "string"},
                                "value": {"type": ["number", "null"]},
                                "unit": {"type": "string"},
                                "status": {"type": "string", "enum": status_enum},
                                "operator": {"type": "string", "enum": ["<=", ">="]},
                                "limit": {"type": "number"},
                                "meets_limit": {"type": ["boolean", "null"]},
                                "numerator": {"type": "integer"},
                                "denominator": {"type": "integer"},
                            },
                            "required": ["name", "value", "unit", "status", "operator", "limit", "meets_limit"],
                        },
                    },
                    "required": ["ad_variant_id", "scope", "primary", "secondary"],
                },
            },
            "creative_recommendations_json": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ad_variant_id": {"type": ["string", "null"]},
                        "element": {"type": "string"},
                        "proposed_change": {"type": "string"},
                        "reference": {"type": "string"},
                        "reason": {"type": "string"},
                        "source_id": {"type": "string"},
                    },
                    "required": ["ad_variant_id", "element", "proposed_change"],
                },
            },
            "comparisons_json": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "enum": ["analyzed", "proposed"]},
                        "comparison_id": {"type": ["string", "null"]},
                        "arms": {"type": "array", "items": {"type": "string"}},
                        "varied": {"type": "array", "items": {"type": "string"}},
                        "held_fixed": {"type": "array", "items": {"type": "string"}},
                        "finding": {"type": ["string", "null"]},
                        "decision_rule": {"type": ["string", "null"]},
                        "estimated_cost_usd": {"type": ["number", "null"]},
                        "available_for_test_usd": {"type": ["number", "null"]},
                        "fits_budget": {"type": ["boolean", "null"]},
                        "fits_deadline": {"type": ["boolean", "null"]},
                    },
                    "required": ["status", "comparison_id", "arms", "varied", "held_fixed"],
                },
            },
            "evidence_refs_json": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "source_id": {"type": "string"},
                        "detail": {"type": "string"},
                    },
                    "required": ["source_id", "detail"],
                },
            },
            "rationale": {"type": "string"},
        },
        "required": [
            "case_id",
            "allocations_json",
            "unallocated_budget_usd",
            "decision_metrics_json",
            "creative_recommendations_json",
            "comparisons_json",
            "evidence_refs_json",
            "rationale",
        ],
    }


SYSTEM_INSTRUCTION = """You are a senior performance marketing analyst at an agency deciding how to allocate each client's remaining campaign budget.

Workflow:
1. Review the retrieved `case_data`, `campaign_brief`, and any `media_inspections` (calling tools if additional data is needed).
2. Base allocations ONLY on evidence available by `as_of` in eligible scopes (`eligible_scope == true`), respecting every `scope_max_spend_usd`, `ad_limits`, `effective_max_spend_usd`, `budget_usd`, and the client's `secondary_metric` limit (`meets_limit == true`).
3. Never allocate budget to an ineligible scope, an ad failing the secondary limit, or a pending variant whose secondary limit is still `null` when a compliant confirmed option exists (or leave unsupported spend in `unallocated_budget_usd`).
4. Ensure `sum(allocation_usd) + unallocated_budget_usd == budget_usd`.
5. Follow `dataset/output_json.md` strictly:
   - Every `_json` field is a JSON array (`[]` if none).
   - Use `null` for pending/unavailable metric `value` or `meets_limit`; never substitute `0` for a pending count. Use `0` only for a confirmed zero.
   - In `decision_metrics_json`, report `primary` and `secondary` for each relevant ad and scope; do not put `numerator` or `denominator` inside `secondary`. When `objective` is `net_value` and per-ad contribution or reservation terms are provided in `question` (and effective on or before `as_of`), compute the exact `net_value` in `primary` (`value` and `status="confirmed"`) instead of leaving `primary.status="unavailable"`.
   - In `comparisons_json`: completed tests use `status="analyzed"`, the recorded `comparison_id`, recorded `arm_id`s (e.g. `arm_01`, `arm_02`), `finding` (with primary/secondary results and counts), and `decision_rule=null`; future tests use `status="proposed"`, `comparison_id=null`, short arm names, `finding=null`, and `decision_rule` (remember multi-day metrics settle after their `window_days`, not within a short `decision_deadline`). Set `estimated_cost_usd`, `available_for_test_usd`, and `fits_budget` ONLY when the request specifies test prices (otherwise `null`); set `fits_deadline` ONLY when the request specifies a deadline for the test result (otherwise `null`).
   - In `creative_recommendations_json`: use `ad_variant_id=null` only for a brand-new creative with no base ad. Put ONLY the exact short reference in `reference` (e.g. `00:03–00:04`, exact copy phrase, or concise visual detail) and cite the supporting `source_id` (e.g. `video-segment_02` or `ad_XX`).
   - In `evidence_refs_json`: cite the specific `outcome-report_*` and `secondary-report_*` IDs behind each metric alongside `case_*`, `scope_*`, `ad-limit_*`, `ab-test_*`, `video-segment_*`, and key `delivery_*` IDs.
   - In `rationale`: concisely explain the allocation, why non-compliant/pending/ineligible options were excluded (including settlement dates when relevant), and any proposed creative edit or A/B test."""


TOOL_DECLARATIONS: list[interactions.ToolParam] = [
    {
        "type": "function",
        "name": "get_campaign_brief",
        "description": "Read the campaign brief markdown file for a given campaign_id.",
        "parameters": {
            "type": "object",
            "properties": {
                "campaign_id": {
                    "type": "string",
                    "description": "The campaign ID, e.g. 'campaign_03'.",
                }
            },
            "required": ["campaign_id"],
        },
    },
    {
        "type": "function",
        "name": "get_case_data",
        "description": "Query all SQLite datasets for a case_id up to as_of and compute exact delivery, funnel, outcome, CPA, secondary metric, limit checks, A/B test, video segment, and peer benchmark data.",
        "parameters": {
            "type": "object",
            "properties": {
                "case_id": {
                    "type": "string",
                    "description": "The request case ID, e.g. 'case_01' or 'case_100'.",
                }
            },
            "required": ["case_id"],
        },
    },
    {
        "type": "function",
        "name": "inspect_media",
        "description": "Inspect a local .jpg or .mp4 ad creative using Gemini multimodal analysis (cached locally in JSON so repeat calls are instant).",
        "parameters": {
            "type": "object",
            "properties": {
                "media_path": {
                    "type": "string",
                    "description": "Media path from ads.sqlite, e.g. 'media/att/bring-your-phone-still-1448495016928983.jpg'.",
                }
            },
            "required": ["media_path"],
        },
    },
]


def _load_env() -> None:
    for candidate in (REPO_ROOT / ".env", REPO_ROOT.parent / ".env"):
        if candidate.is_file():
            load_dotenv(candidate, override=False)


def _execute_tool(name: str, arguments: dict[str, Any]) -> tuple[Any, bool]:
    """Dispatch a tool call to code/tools.py and return (result, is_error)."""
    try:
        if name == "get_campaign_brief":
            return tools.get_campaign_brief(str(arguments["campaign_id"])), False
        if name == "get_case_data":
            return tools.get_case_data(str(arguments["case_id"])), False
        if name == "inspect_media":
            return tools.inspect_media(str(arguments["media_path"])), False
        return {"error": f"Unknown tool: {name}"}, True
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}, True


def _call_interactions_with_retry(
    client: genai.Client,
    model: str,
    fallback_model: str | None = FALLBACK_MODEL,
    **kwargs: Any,
) -> tuple[interactions.Interaction, str]:
    """Call client.interactions.create with short retries and automatic fallback on daily 429/503/timeout."""
    with _MODEL_LOCK:
        candidates = [m for m in (model, fallback_model) if m and m not in _EXHAUSTED_MODELS]
    if not candidates:
        candidates = [fallback_model or model]
    candidates = list(dict.fromkeys(candidates))

    last_exc: Exception | None = None
    backoff_seconds = (2.0, 4.0, 8.0, 16.0)
    for candidate_model in candidates:
        for attempt in range(len(backoff_seconds) + 1):
            try:
                _pace_api_call(4.2 if candidate_model == FALLBACK_MODEL else 1.0)
                created = client.interactions.create(model=candidate_model, timeout=45.0, **kwargs)
                if not isinstance(created, interactions.Interaction):
                    raise RuntimeError(f"Expected Interaction, got {type(created).__name__}")
                return created, candidate_model
            except Exception as exc:
                last_exc = exc
                status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
                err_name = type(exc).__name__
                msg = str(exc).lower()
                print(
                    f"[agent] API error on {candidate_model} (attempt {attempt + 1}): {err_name}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                if status == 429 and ("per day" in msg or "daily" in msg or "limit: 0" in msg):
                    with _MODEL_LOCK:
                        _EXHAUSTED_MODELS.add(candidate_model)
                    if candidate_model != candidates[-1]:
                        break
                is_503_or_internal = (
                    status == 503
                    or "InternalServerError" in err_name
                    or "service_unavailable" in msg
                )
                is_transient = (
                    is_503_or_internal
                    or isinstance(exc, genai_errors.APIError)
                    or status in (429, 500, 504)
                    or "Timeout" in err_name
                    or "Connection" in err_name
                )
                if is_transient:
                    if not is_503_or_internal and candidate_model != candidates[-1] and "Timeout" in err_name:
                        break
                    if attempt < len(backoff_seconds):
                        if status == 429:
                            retry_m = re.search(r"retry in (\d+(?:\.\d+)?)s", msg)
                            delay = (float(retry_m.group(1)) + 1.5) if retry_m else backoff_seconds[attempt]
                            delay = min(delay, 65.0)
                        else:
                            delay = backoff_seconds[attempt]
                        time.sleep(delay)
                        continue
                    if candidate_model != candidates[-1]:
                        break
                raise
    assert last_exc is not None
    raise last_exc


def _dump_interaction(interaction: interactions.Interaction) -> dict[str, Any]:
    return json.loads(interaction.model_dump_json())


def _extract_usage(interaction: interactions.Interaction) -> dict[str, int]:
    usage = getattr(interaction, "usage", None)
    if usage is None:
        return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    in_tok = (getattr(usage, "total_input_tokens", 0) or 0)
    out_tok = (getattr(usage, "total_output_tokens", 0) or 0)
    tot_tok = (getattr(usage, "total_tokens", 0) or (in_tok + out_tok))
    return {"input_tokens": in_tok, "output_tokens": out_tok, "total_tokens": tot_tok}


def _validate_plan(raw_text: str, request_row: dict[str, str]) -> CampaignPlan:
    """Validate raw JSON text against CampaignPlan and the request's budget/case_id."""
    plan = CampaignPlan.model_validate_json(raw_text)
    if plan.case_id != request_row["case_id"]:
        raise ValueError(f"case_id mismatch: got {plan.case_id!r}, expected {request_row['case_id']!r}")

    budget = float(request_row["budget_usd"])
    allocated = sum(float(a.allocation_usd) for a in plan.allocations_json)
    total = allocated + float(plan.unallocated_budget_usd)
    if abs(total - budget) > 1e-4:
        raise ValueError(
            f"Budget reconciliation failed: allocated ({allocated}) + unallocated ({plan.unallocated_budget_usd}) = {total} != budget_usd ({budget})"
        )
    return plan


def load_request_row(case_id: str, csv_path: Path | None = None) -> dict[str, str]:
    """Load one request row by case_id from marketing_requests.csv (or sample_marketing_requests.csv)."""
    candidates = [csv_path] if csv_path else [DATASET_DIR / "marketing_requests.csv", DATASET_DIR / "sample_marketing_requests.csv"]
    for path in candidates:
        if path is None or not path.is_file():
            continue
        with path.open("r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                if row.get("case_id") == case_id:
                    return dict(row)
    raise KeyError(f"case_id={case_id!r} not found")


def run_case(
    request_row: dict[str, str],
    model: str = DEFAULT_MODEL,
    fallback_model: str | None = FALLBACK_MODEL,
    trace_dir: str | Path = TRACES_DIR,
    max_tool_turns: int = 12,
    prefetch_evidence: bool = True,
) -> CampaignPlan:
    """Run the campaign planning agent for one marketing_requests.csv row and save raw trace."""
    _load_env()
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set in environment or .env")

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=60_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    case_id = request_row["case_id"]
    campaign_id = request_row["campaign_id"]

    turns_trace: list[dict[str, Any]] = []
    tool_calls_trace: list[dict[str, Any]] = []
    total_input_tokens = 0
    total_output_tokens = 0
    total_tokens = 0
    model_calls = 0
    by_model: dict[str, dict[str, int]] = {}

    def _record_turn(phase: str, model_used: str, interaction: interactions.Interaction) -> None:
        nonlocal total_input_tokens, total_output_tokens, total_tokens, model_calls
        usage = _extract_usage(interaction)
        total_input_tokens += usage["input_tokens"]
        total_output_tokens += usage["output_tokens"]
        total_tokens += usage["total_tokens"]
        model_calls += 1
        m_stats = by_model.setdefault(model_used, {"model_calls": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0})
        m_stats["model_calls"] += 1
        m_stats["input_tokens"] += usage["input_tokens"]
        m_stats["output_tokens"] += usage["output_tokens"]
        m_stats["total_tokens"] += usage["total_tokens"]
        turns_trace.append(
            {
                "turn_index": len(turns_trace),
                "phase": phase,
                "model": model_used,
                "interaction_id": interaction.id,
                "status": interaction.status,
                "usage": usage,
                "raw_interaction": _dump_interaction(interaction),
            }
        )

    def _run_and_record_tool(call_id: str, name: str, args: dict[str, Any]) -> tuple[Any, bool]:
        t0 = time.monotonic()
        result_obj, is_error = _execute_tool(name, args)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        tool_calls_trace.append(
            {
                "call_id": call_id,
                "tool_name": name,
                "arguments": args,
                "is_error": is_error,
                "duration_ms": elapsed_ms,
                "result": result_obj,
            }
        )
        return result_obj, is_error

    response_format_param: interactions.TextResponseFormatParam = {
        "type": "text",
        "mime_type": "application/json",
        "schema_": _plan_response_schema(),
    }

    if prefetch_evidence:
        case_data, _ = _run_and_record_tool("prefetch_case_data", "get_case_data", {"case_id": case_id})
        brief_data, _ = _run_and_record_tool("prefetch_campaign_brief", "get_campaign_brief", {"campaign_id": campaign_id})

        relevant_ad_ids = {d["ad_id"] for d in case_data.get("deliveries", [])}
        relevant_ad_ids.update(pb["ad"]["ad_id"] for pb in case_data.get("peer_benchmarks", []) if pb.get("ad", {}).get("ad_id"))
        media_paths = sorted(
            {
                ad["media_path"]
                for ad in case_data.get("ads", [])
                if ad.get("media_path") and (ad["ad_id"] in relevant_ad_ids or not relevant_ad_ids)
            }
        )
        media_inspections: dict[str, Any] = {}
        for idx, mpath in enumerate(media_paths):
            mres, merr = _run_and_record_tool(f"prefetch_media_{idx}", "inspect_media", {"media_path": mpath})
            if not merr:
                media_inspections[mpath] = mres.get("analysis", mres)

        initial_prompt = (
            "Produce ONLY the final JSON campaign allocation plan for this marketing request row.\n\n"
            f"Request Row:\n{json.dumps(request_row, indent=2, ensure_ascii=False)}\n\n"
            f"Campaign Brief (from get_campaign_brief):\n{brief_data['content']}\n\n"
            f"Case Data (from get_case_data):\n{json.dumps(case_data, ensure_ascii=False)}\n\n"
            f"Media Inspections (from inspect_media):\n{json.dumps(media_inspections, ensure_ascii=False)}\n\n"
            f"Output ONLY a valid JSON object matching the schema with case_id={case_id!r} and "
            f"sum(allocation_usd) + unallocated_budget_usd == {request_row['budget_usd']}."
        )

        plan: CampaignPlan | None = None
        last_error: str | None = None
        final_raw_output = ""
        active_model = model
        prev_id: str | None = None

        for _repair_attempt in range(3):
            prompt_text = initial_prompt
            if last_error:
                prompt_text = (
                    f"Your previous JSON failed validation with this error:\n{last_error}\n\n"
                    "Fix the JSON and output ONLY a valid JSON object matching the schema."
                )
            req_kwargs: dict[str, Any] = {
                "system_instruction": SYSTEM_INSTRUCTION,
                "input": prompt_text,
                "response_format": response_format_param,
                "generation_config": {"thinking_level": "medium"},
                "stream": False,
                "store": True,
            }
            if prev_id is not None:
                req_kwargs["previous_interaction_id"] = prev_id

            interaction, active_model = _call_interactions_with_retry(
                client,
                model=active_model if prev_id else model,
                fallback_model=fallback_model,
                **req_kwargs,
            )
            prev_id = interaction.id
            _record_turn("structured_output", active_model, interaction)
            final_raw_output = (interaction.output_text or "").strip()

            try:
                plan = _validate_plan(final_raw_output, request_row)
                break
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                print(f"[agent] Validation failed for {case_id}: {last_error}", file=sys.stderr, flush=True)

        if plan is None:
            raise ValueError(f"Failed to produce valid CampaignPlan for {case_id}: {last_error}")
    else:
        initial_prompt = (
            "Produce the campaign allocation plan for this marketing request row.\n\n"
            f"Request Row:\n{json.dumps(request_row, indent=2, ensure_ascii=False)}\n\n"
            "First gather all needed evidence using your tools (`get_case_data`, `get_campaign_brief`, "
            "and `inspect_media` whenever creative visuals/video/copy/timestamps matter). "
            "When you have gathered all evidence, provide your complete analysis."
        )

        interaction, active_model = _call_interactions_with_retry(
            client,
            model=model,
            fallback_model=fallback_model,
            system_instruction=SYSTEM_INSTRUCTION,
            input=initial_prompt,
            tools=TOOL_DECLARATIONS,
            generation_config={"thinking_level": "medium"},
            stream=False,
            store=True,
        )
        _record_turn("tool_loop", active_model, interaction)

        for _turn_num in range(1, max_tool_turns + 1):
            steps = interaction.steps or []
            fn_calls = [s for s in steps if isinstance(s, interactions.FunctionCallStep)]
            if not fn_calls:
                break

            tool_result_steps: list[interactions.FunctionResultStepParam] = []
            for call in fn_calls:
                args = dict(call.arguments or {})
                result_obj, is_error = _run_and_record_tool(call.id, call.name, args)
                tool_result_steps.append(
                    {
                        "type": "function_result",
                        "call_id": call.id,
                        "name": call.name,
                        "result": json.dumps(result_obj, ensure_ascii=False),
                        "is_error": is_error,
                    }
                )

            interaction, active_model = _call_interactions_with_retry(
                client,
                model=active_model,
                fallback_model=fallback_model,
                system_instruction=SYSTEM_INSTRUCTION,
                previous_interaction_id=interaction.id,
                input=tool_result_steps,
                tools=TOOL_DECLARATIONS,
                generation_config={"thinking_level": "medium"},
                stream=False,
                store=True,
            )
            _record_turn("tool_loop", active_model, interaction)

        finalize_prompt = (
            f"Now output ONLY the final JSON object for case_id={case_id!r} conforming strictly to the schema "
            "and dataset/output_json.md rules. Double-check that allocations sum + unallocated_budget_usd == "
            f"{request_row['budget_usd']} and that pending/unavailable values use JSON null."
        )

        plan = None
        last_error = None
        final_raw_output = ""

        for _repair_attempt in range(3):
            prompt_text = finalize_prompt
            if last_error:
                prompt_text = (
                    f"Your previous JSON failed validation with this error:\n{last_error}\n\n"
                    "Fix the JSON and output ONLY a valid JSON object matching the schema."
                )

            interaction, active_model = _call_interactions_with_retry(
                client,
                model=active_model,
                fallback_model=fallback_model,
                system_instruction=SYSTEM_INSTRUCTION,
                previous_interaction_id=interaction.id,
                input=prompt_text,
                response_format=response_format_param,
                generation_config={"thinking_level": "medium"},
                stream=False,
                store=True,
            )
            _record_turn("structured_output", active_model, interaction)
            final_raw_output = (interaction.output_text or "").strip()

            try:
                plan = _validate_plan(final_raw_output, request_row)
                break
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"

        if plan is None:
            raise ValueError(f"Failed to produce valid CampaignPlan for {case_id}: {last_error}")

    trace_payload = {
        "case_id": case_id,
        "campaign_id": campaign_id,
        "requested_model": model,
        "final_model": active_model,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "request_row": request_row,
        "system_instruction": SYSTEM_INSTRUCTION,
        "initial_prompt": initial_prompt,
        "tool_declarations": TOOL_DECLARATIONS,
        "turns": turns_trace,
        "tool_calls": tool_calls_trace,
        "final_raw_output": final_raw_output,
        "validated_plan": plan.model_dump(),
        "csv_row": plan.to_csv_row(),
        "total_usage": {
            "model_calls": model_calls,
            "input_tokens": total_input_tokens,
            "output_tokens": total_output_tokens,
            "total_tokens": total_tokens,
            "by_model": by_model,
        },
    }

    out_dir = Path(trace_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    trace_path = out_dir / f"{case_id}.json"
    trace_path.write_text(json.dumps(trace_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return plan


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the campaign agent for one case_id.")
    parser.add_argument("--case-id", required=True, help="Case ID to process (e.g. case_01 or case_100).")
    parser.add_argument("--csv", type=Path, default=None, help="Optional path to requests CSV.")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Gemini model name.")
    args = parser.parse_args()

    row = load_request_row(args.case_id, csv_path=args.csv)
    plan = run_case(row, model=args.model)
    print(json.dumps(plan.model_dump(), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
