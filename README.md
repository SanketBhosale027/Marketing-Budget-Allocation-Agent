# Marketing Budget Allocation AI Agent

*Built for HackerRank Orchestrate - December 2026*

An AI agent built with Python and the Google GenAI SDK (`google-genai`) that recommends ad funding, placements, and budget splits across client campaigns while respecting fixed budgets and secondary metric guardrails.

## Architecture
- **Data & Media Tools (`code/tools.py`):** Queries 8 SQLite databases to compute exact performance metrics (CPA, conversion rates, secondary metric limits) in Python, and caches multimodal image/video inspections in `code/media_cache.json`.
- **Agent (`code/agent.py`):** Uses strict Pydantic schemas to guarantee valid single-line JSON output, logs full raw agent traces to `code/traces/`, and handles `503` server spikes with exponential backoff (`2s, 4s, 8s, 16s`) and automatic model fallback.
- **Hybrid Evaluator (`code/evaluate.py`):** Combines deterministic Python checks (CSV schema, budget math, guardrail compliance) with an LLM-as-a-Judge to verify evidence grounding and reasoning.

## Evaluation Results
- **Sample Run (`output.csv`):** 8/8 cases **PASS**
- **Hard Checks:** 100% pass rate (0 schema, math, or guardrail violations)
- **LLM-as-a-Judge:** 5/5 across evidence, reasoning, and decision quality (0 unsupported claims)

## How to Run
1. Install dependencies:
   ```bash
   pip install -r code/requirements.txt
   ```
2. Add your Gemini API key to a `.env` file in the root directory:
   ```env
   GEMINI_API_KEY=your_api_key_here
   ```
3. Run the evaluator on `output.csv`:
   ```bash
   python code/evaluate.py --output-csv output.csv
   ```

---

## Are the Campaigns Working?

Build an agent that tells a marketing agency where to spend its clients’ remaining campaign budgets.

Across 30 client campaigns, decide which ads to fund, where to run them, and how much to spend. Use each client’s goal, the metric they need to protect, and the evidence available at the decision date.

Inspect the copy, image, or video when it could change your recommendation. Use completed A/B comparisons to explain what the evidence supports, or propose a future test when the client needs more evidence.

Read [`problem_statement.md`](./problem_statement.md) for the complete challenge contract.

---

## Quick Start

Clone the repository and open it at the root.

```bash
git clone https://github.com/interviewstreet/hackerrank-orchestrate-december26.git
cd hackerrank-orchestrate-december26
```

Start your AI coding tool from the repository root. Follow the per-turn logging format in [`AGENTS.md`](./AGENTS.md).

Build your agent and evaluator in `code/`. Use the Python starter files or another language, and document your setup and run commands in your solution README.

- Read the supplied files in `dataset/` and use the sample requests and worked plans to check your implementation.
- Generate one campaign plan for each request in `dataset/marketing_requests.csv`. Write the generated file to `output.csv` in the repository root.
- Run your evaluator on the agent traces for the scored requests and include the results in `code.zip`.

After implementing the Python starter, run it with the command below.

```bash
python3 code/main.py
```

The blank template at [`dataset/output.csv`](./dataset/output.csv) shows the required header. Submit the `output.csv` generated at the repository root.

---

## Dataset

The supplied performance figures are synthetic. Each request is a separate client decision from the campaign archive. Use `case_id` to find the evidence for that request and `campaign_id` to find the shared brief.

| File or folder | Contents |
| --- | --- |
| [`marketing_requests.csv`](./dataset/marketing_requests.csv) | 500 scored requests with decision dates, budgets, and metric rules |
| [`sample_marketing_requests.csv`](./dataset/sample_marketing_requests.csv) | 37 sample requests |
| [`sample_output.csv`](./dataset/sample_output.csv) | 37 worked plans matched to the sample requests by `case_id` |
| [`campaign_briefs/`](./dataset/campaign_briefs/) | Goals, target audiences, success criteria, budgets, and deadlines for 30 campaigns |
| [`ads.sqlite`](./dataset/ads.sqlite) | Client and competitor ad copy, call-to-action labels, and media paths |
| [`media/`](./dataset/media/) | Creative assets referenced in the ad catalog |
| [`case_scopes.sqlite`](./dataset/case_scopes.sqlite) | Markets, audiences, placements, eligibility, and scope caps |
| [`delivery_report.sqlite`](./dataset/delivery_report.sqlite) | Ads that ran, delivery dates, impressions, engagement, and spend |
| [`outcome_reports.sqlite`](./dataset/outcome_reports.sqlite) | Funnel counts and qualifying outcomes by reporting date |
| [`secondary_reports.sqlite`](./dataset/secondary_reports.sqlite) | Secondary metric counts, denominators, and observation windows |
| [`ad_limits.sqlite`](./dataset/ad_limits.sqlite) | Ad-specific spending and fulfillment limits |
| [`ab_tests.sqlite`](./dataset/ab_tests.sqlite) | Completed A/B comparisons and the deliveries assigned to each arm |
| [`video_segment_metrics.sqlite`](./dataset/video_segment_metrics.sqlite) | Playback and CTA engagement by timestamp range for selected videos |
| [`output.csv`](./dataset/output.csv) | Blank submission template |

See the [problem statement](problem_statement.md#input) for how to use the request fields and reporting cutoff.

---

## Output

Write `output.csv` with these columns in this exact order.

```text
case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,creative_recommendations_json,comparisons_json,evidence_refs_json,rationale
```

Include exactly 500 data rows, one per scored `case_id`. Each plan gives the recommended ad variants, scopes, and amounts, plus the unallocated budget, supporting metrics and citations, and a brief rationale. Include a creative recommendation or A/B comparison where the request calls for one.

Each `_json` column holds a JSON array of objects. Use `[]` for an empty array, `null` for a pending or undefined value, and `0` for a measured zero. Use the [JSON field guide](./dataset/output_json.md) as references.

---

## Evaluation

Scoring considers whether each plan uses eligible ads and placements, reconciles to the request budget, and supports the client’s objective and secondary limit. It also considers whether the metrics, creative recommendations, comparison findings or test proposals, citations, and rationale follow from the evidence available by `as_of`.

Build and run an evaluator on your agent’s full scored run. Check how the agent retrieved evidence, reasoned about the available results, and reached its final decision. Include the following files in `code.zip`.

```text
evaluation/evaluation.md
evaluation/usage_report.md
```