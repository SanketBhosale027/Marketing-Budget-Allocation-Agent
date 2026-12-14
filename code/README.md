# Campaign Allocation Agent & Evaluator

Solution for **HackerRank Orchestrate — December 2026 ("Are the Campaigns Working?")**.

## Setup

1. Python 3.11+ with the dependencies in `requirements.txt`:

```bash
pip install -r code/requirements.txt
```

2. Set `GEMINI_API_KEY` in `.env` at the repository root (or in your shell environment).

## Reproduce `output.csv`

Run from the repository root:

```bash
python code/main.py
```

- Reads all 500 scored requests from `dataset/marketing_requests.csv`.
- Reuses valid cached media analyses in `code/media_cache.json` and completed per-case raw traces in `code/traces/<case_id>.json` (pass `--force` to regenerate all cases).
- Writes `output.csv` at the repository root (UTF-8, LF line endings, compact single-line JSON arrays) and `code/evaluation/usage_report.md`.

## Reproduce Evaluation Reports

```bash
python code/evaluation/main.py
```

- Runs deterministic hard Python checks (8-column header, single-line JSON arrays, Pydantic schema validation, budget reconciliation, scope eligibility, spend caps, and secondary metric limits) plus Gemini LLM-as-a-Judge scoring over each case's raw trace.
- Writes `code/evaluation/evaluation.md` with one verdict per `case_id`.

## Architecture

- **`code/tools.py`**: Deterministic retrieval & calculation (`get_campaign_brief`, `get_case_data` across all 8 `.sqlite` databases up to `as_of` with exact CPA/conversion/secondary limit math) plus cached multimodal inspection (`inspect_media` for `.jpg` and `.mp4` assets via `google-genai`).
- **`code/agent.py`**: Calls `tools.py`, enforces strict Pydantic validation (`CampaignPlan`) matching `dataset/output_json.md`, uses `gemini-4-hydrogen` with automatic fallback to `gemini-3.5-flash-lite` on Free Tier rate limits/503s, and logs full raw traces to `code/traces/<case_id>.json`.
- **`code/evaluate.py` & `code/evaluation/main.py`**: Hard Python checks + LLM-as-a-Judge (`JudgeEvaluation`).
- **A/B Comparisons & Nondeterminism**: Completed A/B tests (`ab_tests.sqlite`) are pooled by arm up to `as_of` and reported with `status="analyzed"`; future test proposals use `status="proposed"`. LLM narrative fields (`rationale`, phrasing of `finding`/`decision_rule`) may vary slightly across runs, while all retrieved metrics and budget/limit constraints are computed deterministically in Python and validated by Pydantic.
