"""Evaluator for campaign plans and raw agent traces (hard Python checks + Gemini LLM-as-a-Judge)."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors, interactions, types
from pydantic import BaseModel, ConfigDict, Field

CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

import agent  # noqa: E402
import tools  # noqa: E402

REPO_ROOT = CODE_DIR.parent
DATASET_DIR = REPO_ROOT / "dataset"
TRACES_DIR = CODE_DIR / "traces"
EVAL_DIR = CODE_DIR / "evaluation"

EXPECTED_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]

JSON_COLUMNS = [
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
]

DEFAULT_JUDGE_MODEL = "gemini-4-hydrogen"
FALLBACK_JUDGE_MODEL = "gemini-3.5-flash-lite"


class JudgeEvaluation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    overall_score: int = Field(..., ge=1, le=5)
    evidence_score: int = Field(..., ge=1, le=5)
    reasoning_score: int = Field(..., ge=1, le=5)
    decision_score: int = Field(..., ge=1, le=5)
    verdict: Literal["PASS", "FAIL"]
    reason: str = Field(..., min_length=1)
    unsupported_claims: list[str]


def _load_env() -> None:
    for candidate in (REPO_ROOT / ".env", REPO_ROOT.parent / ".env"):
        if candidate.is_file():
            load_dotenv(candidate, override=False)


def check_csv_file_structure(
    output_csv_path: Path,
    requests_csv_path: Path | None = None,
) -> dict[str, Any]:
    """Check CSV header order, UTF-8/LF encoding, and case_id coverage."""
    errors: list[str] = []
    if not output_csv_path.is_file():
        return {"passed": False, "errors": [f"Output CSV not found: {output_csv_path}"], "rows": []}

    raw_bytes = output_csv_path.read_bytes()
    if b"\r\n" in raw_bytes:
        errors.append("File uses CRLF (\\r\\n) line endings instead of LF (\\n)")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return {"passed": False, "errors": [f"File is not valid UTF-8: {exc}"], "rows": []}

    lines = text.splitlines()
    reader = csv.reader(lines)
    try:
        header = next(reader)
    except StopIteration:
        return {"passed": False, "errors": ["Output CSV is empty"], "rows": []}

    if header != EXPECTED_COLUMNS:
        errors.append(f"Header mismatch: got {header}, expected {EXPECTED_COLUMNS}")

    dict_reader = csv.DictReader(lines)
    rows = [dict(r) for r in dict_reader]

    seen_ids: list[str] = [r.get("case_id", "") for r in rows]
    if len(seen_ids) != len(set(seen_ids)):
        errors.append("Duplicate case_id values found in output CSV")

    if requests_csv_path and requests_csv_path.is_file():
        with requests_csv_path.open("r", encoding="utf-8", newline="") as f:
            expected_ids = [r["case_id"] for r in csv.DictReader(f)]
        missing = [cid for cid in expected_ids if cid not in set(seen_ids)]
        extra = [cid for cid in seen_ids if cid not in set(expected_ids)]
        if missing:
            errors.append(f"Missing {len(missing)} case_ids (first 5: {missing[:5]})")
        if extra:
            errors.append(f"Unexpected {len(extra)} case_ids (first 5: {extra[:5]})")

    return {"passed": len(errors) == 0, "errors": errors, "rows": rows}


def run_hard_checks_on_row(row: dict[str, Any]) -> dict[str, Any]:
    """Run deterministic Python checks on one output CSV row against dataset truth."""
    failures: list[str] = []
    warnings: list[str] = []
    case_id = str(row.get("case_id", "")).strip()

    # 1. Exact 8 columns present
    if list(row.keys()) != EXPECTED_COLUMNS:
        missing_cols = [c for c in EXPECTED_COLUMNS if c not in row]
        extra_cols = [c for c in row if c not in EXPECTED_COLUMNS]
        failures.append(f"Column mismatch: missing={missing_cols}, extra={extra_cols}")

    if not case_id:
        failures.append("Missing case_id")
        return {"case_id": case_id, "passed": False, "failures": failures, "warnings": warnings}

    # 2. Valid single-line JSON arrays in all 5 *_json columns
    parsed_json: dict[str, list[dict[str, Any]]] = {}
    for col in JSON_COLUMNS:
        raw_val = row.get(col)
        if raw_val is None or not isinstance(raw_val, str):
            failures.append(f"{col} is missing or not a string")
            continue
        if "\n" in raw_val or "\r" in raw_val:
            failures.append(f"{col} contains multi-line JSON (newlines are forbidden)")
        try:
            loaded = json.loads(raw_val)
        except json.JSONDecodeError as exc:
            failures.append(f"{col} is invalid JSON: {exc}")
            continue
        if not isinstance(loaded, list) or not all(isinstance(item, dict) for item in loaded):
            failures.append(f"{col} must be a JSON array of objects")
            continue
        parsed_json[col] = loaded

    if not str(row.get("rationale", "")).strip():
        failures.append("rationale is empty")

    # 3. Load ground-truth case data and validate Pydantic schema + budget math + limits
    try:
        case_data = tools.get_case_data(case_id)
    except Exception as exc:
        failures.append(f"Failed to load case_data for {case_id}: {exc}")
        return {"case_id": case_id, "passed": False, "failures": failures, "warnings": warnings}

    request_info = case_data["request"]
    client_budget = request_info["budget_usd"]

    try:
        unallocated_raw = row.get("unallocated_budget_usd")
        unallocated = float(unallocated_raw) if unallocated_raw not in (None, "") else float("nan")
    except (TypeError, ValueError):
        failures.append(f"unallocated_budget_usd is not numeric: {row.get('unallocated_budget_usd')!r}")
        unallocated = float("nan")

    if len(parsed_json) == len(JSON_COLUMNS) and not failures:
        try:
            plan_payload = {
                "case_id": case_id,
                "allocations_json": parsed_json["allocations_json"],
                "unallocated_budget_usd": unallocated,
                "decision_metrics_json": parsed_json["decision_metrics_json"],
                "creative_recommendations_json": parsed_json["creative_recommendations_json"],
                "comparisons_json": parsed_json["comparisons_json"],
                "evidence_refs_json": parsed_json["evidence_refs_json"],
                "rationale": row.get("rationale", ""),
            }
            agent.CampaignPlan.model_validate(plan_payload)
        except Exception as exc:
            failures.append(f"Schema validation error: {exc}")

    # 4. Budget reconciliation: allocated_budget + unallocated_budget == client_budget
    allocs = parsed_json.get("allocations_json", [])
    allocated_sum = 0.0
    for idx, alloc in enumerate(allocs):
        amt = alloc.get("allocation_usd")
        if not isinstance(amt, (int, float)) or amt < 0:
            failures.append(f"allocations_json[{idx}].allocation_usd is invalid: {amt!r}")
        else:
            allocated_sum += float(amt)

    if client_budget is None:
        failures.append("Client budget_usd is missing in request CSV")
    elif unallocated != unallocated or unallocated < 0:  # NaN or negative
        failures.append(f"unallocated_budget_usd must be >= 0, got {unallocated!r}")
    else:
        total_budget = allocated_sum + unallocated
        if abs(total_budget - float(client_budget)) > 1e-4:
            failures.append(
                f"Budget mismatch: allocated ({allocated_sum}) + unallocated ({unallocated}) = {total_budget} != client_budget ({client_budget})"
            )

    # 5. Secondary metric limit & eligibility/cap checks on every funded ad
    summary_by_pair = {
        (item["ad_variant_id"], item["scope_id"]): item for item in case_data["ad_scope_summary"]
    }
    scope_by_id = {s["scope_id"]: s for s in case_data["scopes"]}

    scope_spend_totals: dict[str, float] = {}
    for alloc in allocs:
        aid = alloc.get("ad_variant_id")
        scope_obj = alloc.get("scope") or {}
        sid = scope_obj.get("scope_id") if isinstance(scope_obj, dict) else None
        amt = float(alloc.get("allocation_usd") or 0.0)

        if not aid or not sid:
            failures.append(f"Allocation missing ad_variant_id or scope.scope_id: {alloc}")
            continue

        if amt == 0:
            continue

        scope_spend_totals[sid] = scope_spend_totals.get(sid, 0.0) + amt
        pair = summary_by_pair.get((aid, sid))
        if pair is None:
            failures.append(f"Funded placement ({aid}, {sid}) has no delivery record in this case")
            continue

        if not pair.get("eligible_scope"):
            failures.append(f"Funded scope {sid} ({aid}) is marked ineligible")

        eff_cap = pair.get("effective_max_spend_usd")
        if eff_cap is not None and amt > float(eff_cap) + 1e-4:
            failures.append(
                f"Funded placement ({aid}, {sid}) allocation ${amt} exceeds effective cap ${eff_cap}"
            )

        sec = pair["metrics"]["secondary"]
        if sec.get("name"):
            status = sec.get("status")
            meets = sec.get("meets_limit")
            if status != "confirmed" or meets is not True:
                failures.append(
                    f"Funded placement ({aid}, {sid}) violates or lacks confirmed secondary limit check "
                    f"(metric={sec.get('name')}, status={status}, value={sec.get('value_pct')}, "
                    f"operator={sec.get('operator')}, limit={sec.get('limit_pct')}, meets_limit={meets})"
                )

    for sid, s_total in scope_spend_totals.items():
        s_info = scope_by_id.get(sid)
        if s_info and s_info.get("max_spend_usd") is not None:
            s_cap = float(s_info["max_spend_usd"])
            if s_total > s_cap + 1e-4:
                failures.append(f"Total allocation in {sid} (${s_total}) exceeds scope cap (${s_cap})")

    return {
        "case_id": case_id,
        "passed": len(failures) == 0,
        "failures": failures,
        "warnings": warnings,
    }


def _judge_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "overall_score": {"type": "integer"},
            "evidence_score": {"type": "integer"},
            "reasoning_score": {"type": "integer"},
            "decision_score": {"type": "integer"},
            "verdict": {"type": "string", "enum": ["PASS", "FAIL"]},
            "reason": {"type": "string"},
            "unsupported_claims": {"type": "array", "items": {"type": "string"}},
        },
        "required": [
            "overall_score",
            "evidence_score",
            "reasoning_score",
            "decision_score",
            "verdict",
            "reason",
            "unsupported_claims",
        ],
    }


def _compact_trace_for_judge(trace_data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract the prompts, tool calls, tool results, and final output from a raw trace."""
    if trace_data is None:
        return None
    tool_calls_summary = []
    for call in trace_data.get("tool_calls", []):
        tool_calls_summary.append(
            {
                "tool_name": call.get("tool_name"),
                "arguments": call.get("arguments"),
                "is_error": call.get("is_error"),
                "result": call.get("result"),
            }
        )
    return {
        "case_id": trace_data.get("case_id"),
        "requested_model": trace_data.get("requested_model"),
        "final_model": trace_data.get("final_model"),
        "initial_prompt": trace_data.get("initial_prompt"),
        "tool_calls": tool_calls_summary,
        "final_raw_output": trace_data.get("final_raw_output"),
    }


def run_llm_judge(
    row: dict[str, Any],
    trace_path: Path | None = None,
    model: str = DEFAULT_JUDGE_MODEL,
    fallback_model: str | None = FALLBACK_JUDGE_MODEL,
) -> dict[str, Any]:
    """Use Gemini as an LLM-as-a-Judge to score (1-5) evidence support of the trace and final plan."""
    _load_env()
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set in environment or .env")

    case_id = str(row["case_id"])
    case_data = tools.get_case_data(case_id)
    brief = tools.get_campaign_brief(case_data["request"]["campaign_id"])

    trace_data: dict[str, Any] | None = None
    if trace_path and trace_path.is_file():
        trace_data = json.loads(trace_path.read_text(encoding="utf-8"))

    judge_prompt = (
        "You are a strict evaluation auditor reviewing an AI marketing agency agent's trace and final plan.\n"
        "Score 1 to 5 (5 = completely grounded & accurate, 1 = fabricated/unsupported/contradicts evidence) on:\n"
        "- evidence_score: Did the agent retrieve the relevant brief, scopes, reports, and media up to as_of?\n"
        "- reasoning_score: Are all metrics, creative details/timestamps, A/B findings, and proposed tests actually supported by the retrieved evidence?\n"
        "- decision_score: Do the allocations, unallocated budget, and rationale follow the client's objective, eligibility, caps, and secondary limit?\n"
        "- overall_score (1-5): Overall score for whether the recommendations and claims are genuinely supported by the retrieved evidence.\n"
        "- verdict: 'PASS' if overall_score >= 4 and no major unsupported claims, else 'FAIL'.\n\n"
        f"Ground-Truth Case Data (up to as_of):\n{json.dumps(case_data, ensure_ascii=False)}\n\n"
        f"Campaign Brief:\n{brief['content']}\n\n"
        f"Agent Raw Trace (prompts, tool calls, tool results, final answer):\n"
        f"{json.dumps(_compact_trace_for_judge(trace_data), ensure_ascii=False) if trace_data else 'No trace file provided; evaluate plan directly against ground truth.'}\n\n"
        f"Submitted Plan Row:\n{json.dumps(row, indent=2, ensure_ascii=False)}"
    )

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=60_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )

    response_format_param: interactions.TextResponseFormatParam = {
        "type": "text",
        "mime_type": "application/json",
        "schema_": _judge_schema(),
    }

    candidates = [model]
    if fallback_model and fallback_model != model:
        candidates.append(fallback_model)

    last_exc: Exception | None = None
    backoff_seconds = (2.0, 4.0, 8.0, 16.0)
    for candidate in candidates:
        for attempt in range(len(backoff_seconds) + 1):
            try:
                created = client.interactions.create(
                    model=candidate,
                    input=judge_prompt,
                    response_format=response_format_param,
                    generation_config={"thinking_level": "medium"},
                    stream=False,
                    store=False,
                    timeout=60.0,
                )
                if not isinstance(created, interactions.Interaction):
                    raise RuntimeError(f"Expected Interaction, got {type(created).__name__}")
                raw_text = (created.output_text or "").strip()
                parsed = JudgeEvaluation.model_validate_json(raw_text)
                return {"judge_model": candidate, **parsed.model_dump()}
            except Exception as exc:
                last_exc = exc
                status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
                err_name = type(exc).__name__
                msg = str(exc).lower()
                if status == 429 and ("per day" in msg or "daily" in msg or "limit: 0" in msg) and candidate != candidates[-1]:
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
                    if not is_503_or_internal and candidate != candidates[-1] and "Timeout" in err_name:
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
                    if candidate != candidates[-1]:
                        break
                raise
    assert last_exc is not None
    raise last_exc


def evaluate_case(
    row: dict[str, Any],
    trace_dir: Path = TRACES_DIR,
    use_llm_judge: bool = True,
    judge_model: str = DEFAULT_JUDGE_MODEL,
) -> dict[str, Any]:
    """Run both hard Python checks and optional Gemini LLM-as-a-Judge on one case."""
    case_id = str(row.get("case_id", ""))
    hard = run_hard_checks_on_row(row)
    trace_path = trace_dir / f"{case_id}.json"

    judge: dict[str, Any] | None = None
    if use_llm_judge:
        judge = run_llm_judge(row, trace_path=trace_path if trace_path.is_file() else None, model=judge_model)

    overall_pass = hard["passed"] and (judge is None or (judge["verdict"] == "PASS" and judge["overall_score"] >= 4))
    return {
        "case_id": case_id,
        "overall_verdict": "PASS" if overall_pass else "FAIL",
        "hard_checks": hard,
        "llm_judge": judge,
        "trace_found": trace_path.is_file(),
    }


def write_evaluation_markdown(results: list[dict[str, Any]], out_path: Path) -> None:
    """Write per-case evaluation verdicts to evaluation/evaluation.md."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    passed = sum(1 for r in results if r["overall_verdict"] == "PASS")
    lines = [
        "# Campaign Agent Evaluation Report",
        "",
        f"- **Total cases evaluated:** {len(results)}",
        f"- **Passed:** {passed}",
        f"- **Failed:** {len(results) - passed}",
        "",
        "| case_id | Verdict | Hard Checks | Judge Score (1-5) | Reason |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in results:
        hard_str = "PASS" if r["hard_checks"]["passed"] else "FAIL: " + "; ".join(r["hard_checks"]["failures"])
        judge = r.get("llm_judge")
        if judge:
            score_str = f"{judge['overall_score']}/5 (E:{judge['evidence_score']}, R:{judge['reasoning_score']}, D:{judge['decision_score']})"
            reason_str = judge["reason"].replace("|", "/").replace("\n", " ")
        else:
            score_str = "N/A (skipped)"
            reason_str = hard_str.replace("|", "/").replace("\n", " ")
        lines.append(f"| {r['case_id']} | {r['overall_verdict']} | {hard_str.replace('|', '/')} | {score_str} | {reason_str} |")

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate agent output CSV and traces.")
    parser.add_argument("--output-csv", type=Path, default=None, help="Path to generated output CSV to evaluate.")
    parser.add_argument("--requests-csv", type=Path, default=None, help="Optional requests CSV to verify case_id coverage.")
    parser.add_argument("--case-id", default=None, help="Evaluate a single case_id (from --output-csv or code/traces/<case_id>.json).")
    parser.add_argument("--trace-dir", type=Path, default=TRACES_DIR, help="Directory containing <case_id>.json traces.")
    parser.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL, help="Gemini model for LLM-as-a-Judge.")
    parser.add_argument("--skip-llm", action="store_true", help="Run only deterministic hard Python checks.")
    parser.add_argument("--write-report", type=Path, default=None, help="Optional path to write evaluation.md report.")
    args = parser.parse_args()

    results: list[dict[str, Any]] = []
    if args.output_csv is not None:
        csv_check = check_csv_file_structure(args.output_csv, requests_csv_path=args.requests_csv)
        rows = csv_check["rows"]
        if args.case_id:
            rows = [r for r in rows if r.get("case_id") == args.case_id]
        for row in rows:
            results.append(
                evaluate_case(
                    row,
                    trace_dir=args.trace_dir,
                    use_llm_judge=not args.skip_llm,
                    judge_model=args.judge_model,
                )
            )
        summary = {"csv_structure": {"passed": csv_check["passed"], "errors": csv_check["errors"]}, "cases": results}
    elif args.case_id:
        trace_path = args.trace_dir / f"{args.case_id}.json"
        if not trace_path.is_file():
            raise FileNotFoundError(f"Neither --output-csv nor trace file {trace_path} was provided/found")
        trace_data = json.loads(trace_path.read_text(encoding="utf-8"))
        row = trace_data["csv_row"]
        results.append(
            evaluate_case(
                row,
                trace_dir=args.trace_dir,
                use_llm_judge=not args.skip_llm,
                judge_model=args.judge_model,
            )
        )
        summary = {"cases": results}
    else:
        raise ValueError("Provide --output-csv or --case-id")

    if args.write_report is not None:
        write_evaluation_markdown(results, args.write_report)

    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
