# Are the Campaigns Working?

It's budget review day at your marketing agency. One ad gets the most clicks. Another brings in more fulfilled orders. The latest results from a third market are still coming in. The clients want to know where their next dollar should go.

You're helping the agency make that call across **30 client campaigns**. A campaign has several ads, and an ad can have different versions of its copy, image, or video. Each client has a fixed budget, a result to improve, and a limit on a second metric they want to protect. A retailer might want cheaper fulfilled orders while keeping returns at or below 8%. A software company might want more qualified downloads while keeping the cost per download within its limit.

**Build an agent that recommends which ads to fund, where to run them, and how to split the budget.** It can also recommend a creative edit or a test. Leave unsupported spending unallocated and explain what would change the plan.

## What You Need to Build

- **Agent.** Build tools to retrieve the client's brief, query performance, and inspect creative details that could change the decision. Where a comparison is relevant, use the available results or propose what to test next. Turn the evidence into a campaign plan.
- **Evaluator.** Write and run evals for the whole agent. Check what evidence it retrieved, whether its comparisons support its claims, and whether the final decision stayed within the client's limits.

### What you can compare

Join the delivery report to the ad catalog using `ad_id`. The catalog’s `ad_source` identifies campaign and peer ads. Use each delivery ID to match the ad with its own performance reports. Follow the available numbers from the first interaction to the client’s qualifying outcome. Inspect the text, image, or video when a creative detail could affect what you fund or test.

| | What it means | Examples |
| --- | --- | --- |
| **Delivery dimensions** | Where, when, and to whom the ad ran | Country, region, language, age band, platform, placement, date, or device environment such as iOS, Android, or web |
| **Creative tags** | Labels for specific things people saw or heard | A person, object, or background in an image, a video's opening scene, story, or audio, or a headline, offer, or call to action in the copy |
| **Performance metrics** | What happened at each step | Impressions, clicks, click-through rate, starts, confirmed outcomes, cost per confirmed outcome, or return rate |

Use delivery dimensions to decide **where to invest**. Use creative tags to decide **what to keep or test next**. A call to action such as “Order now” is part of the creative. How many people clicked it is a metric. Judge both kinds of comparison against the client’s primary metric and secondary limit.

### When to use an A/B comparison

You might compare two openings in the same audience or compare the same ad across two eligible regions. Use an A/B comparison that holds the audience, placement, and offer fixed when you want to isolate a change in the creative. When variants differ in several ways, use the result to compare the full ads. Give a specific element credit only when the comparison isolates it.

For a language comparison, check both the language of the ad copy and the audience's language setting.

When the dataset includes a completed comparison, use both arms to explain what changed, how the two metrics moved, and whether the result changes your recommendation. When more evidence would change the decision, recommend a future A/B test. State what you’d compare, what you’d hold fixed, and which result on the primary and secondary metrics would change the plan. Base today’s allocation on the evidence available by `as_of`. The proposed test is a plan for the client to consider later.

When the request gives test prices, add the cost of both arms and any one-time fees. Compare that estimate to the budget left after the rollout you recommend. If the request gives a date for using the result, include the time needed for both delivery and reporting. The estimate belongs in the proposed comparison. `unallocated_budget_usd` is calculated from the rollout allocations alone.

### Match the creative to the placement

Some requests ask which ad can go live and what to test next. Use the campaign records and the creative viewers actually saw to justify where you’d spend the budget. If a detail in the creative changes your decision, cite the exact timestamp, image detail, or line of copy.

When a completed comparison is relevant, explain what it supports. If you recommend a follow-up test, say what you’d change, what you’d keep fixed, and what result would change your decision.

### How to use creatives and peer ads

If a video shows the product demo late, inspect the relevant segment and consider testing a cut that opens with it. Cite the timestamp in the linked video, the image detail, or the exact line of copy that informed the idea. When the request depends on which portion played, include the window’s bounds. Video segment timestamps are measured from the start of the linked original video. Segment engagement can help you choose what to test. Use qualifying outcomes from the comparison to decide whether to fund the change.

Ads from similar companies can give you ideas. For example, a peer's delivery demo might suggest an opening to test for an online retailer. Use supplied peer performance as a benchmark only when the goal, audience, and measurement window are comparable.

When a request asks for a new creative, give the client a brief they could use to make it. Describe the image or video scene, the headline or copy, and the call to action as applicable. Cite the creative details and campaign results that led to your idea.

## Files Provided

| File | Contents |
| --- | --- |
| [`marketing_requests.csv`](dataset/marketing_requests.csv) | 500 scored marketing requests |
| [`sample_marketing_requests.csv`](dataset/sample_marketing_requests.csv) | 37 sample marketing requests |
| [`sample_output.csv`](dataset/sample_output.csv) | One worked plan per sample question, using the `output.csv` columns |
| [`output.csv`](dataset/output.csv) | Submission header |
| [Campaign briefs](dataset/campaign_briefs/) | Campaign goal, target audience, qualifying outcome, budget and deadline |
| [`case_scopes.sqlite`](dataset/case_scopes.sqlite) | Client and peer markets, audiences, and placements. Client scopes carry eligibility and spend limits. |
| [`ad_limits.sqlite`](dataset/ad_limits.sqlite) | Ad-specific spend or fulfillment limits |
| [`ads.sqlite`](dataset/ads.sqlite) and [`media/`](dataset/media/) | Client and competitor creatives, with the relevant client campaign ID and media paths |
| [`delivery_report.sqlite`](dataset/delivery_report.sqlite) | Client and peer ad IDs, impressions, engagement, and spend by delivery segment |
| [`outcome_reports.sqlite`](dataset/outcome_reports.sqlite) | Client and peer funnel and outcome snapshots, publication dates, and measurement definitions |
| [`secondary_reports.sqlite`](dataset/secondary_reports.sqlite) | Client and peer secondary metrics with underlying counts and review windows |
| [`ab_tests.sqlite`](dataset/ab_tests.sqlite) | Completed comparison designs and the delivery records assigned to each arm |
| [`video_segment_metrics.sqlite`](dataset/video_segment_metrics.sqlite) | Timestamp ranges and engagement counts for selected video deliveries |


## Input

Write one plan per row in `marketing_requests.csv`. Use `case_id` to find the case scopes, `scope_id` to find their deliveries, and `campaign_id` to find the shared brief.

## Required Output

### `output.csv`

| Column | Meaning |
| --- | --- |
| `case_id` | The ID of the scored request in `marketing_requests.csv`. |
| `allocations_json` | The ad ID, scope ID, and USD amount for each funded placement. |
| `unallocated_budget_usd` | The budget left after the recommended allocations. |
| `decision_metrics_json` | The primary and secondary metrics that support the plan, including their status and the secondary limit check. |
| `creative_recommendations_json` | What to keep, edit, or make, with the creative element and the evidence behind the recommendation. |
| `comparisons_json` | Completed test findings or proposed A/B designs. State the arms, what changes, and what stays fixed. |
| `evidence_refs_json` | Source IDs for the reports, comparisons, or creatives used, with a note on what each source supports. |
| `rationale` | A brief explanation of how the plan fits the client's goal, budget, and secondary metric limit. |

Write each `_json` cell as an array of objects. Use `[]` when there are no entries. Add forecasts, uncertainty bounds, or test feasibility fields when the request calls for them. The [JSON field guide](dataset/output_json.md) gives one example per column.

### `evaluation.md` inside `code.zip`

Write & run the evaluator on your agent for the provided marketing requests. Use the sample requests and worked plans to develop your checks. Review each case from evidence retrieval to the recommendation:

- **Evidence.** Did the agent retrieve the relevant brief and records from the correct scope and use the evidence available at the cutoff?
- **Reasoning.** Are the metrics calculated from the right records? Do the creative claims follow from the evidence? Where the agent proposes a test, does the design answer the client's question and address cost and timing when specified?
- **Decision.** Does the final plan follow the client's objective and respect eligibility, budget, and the secondary metric limit?

In `evaluation/evaluation.md`, give one verdict per scored `case_id`.

### Token Usage and Cost Analysis

Include a single token usage report at `evaluation/usage_report.md` inside `code.zip`. Use the final full-dataset run that produced your submitted `output.csv`.

- List the model providers and model names used, the number of model calls, and the input and output token counts.
- Report total tokens and average tokens per request, plus estimated total cost and estimated cost per request. Use the number of requests in the run for the per-request averages.
- If you use multiple models, include per-model breakdowns and overall totals in the same file.

Keep API keys, credentials, and sensitive configuration values out of all submission files.

You’re encouraged to improve evidence retrieval, multimodal interpretation, reconstruction of budgets and spend limits, plan generation, deterministic verification, batching, caching, and token efficiency.
