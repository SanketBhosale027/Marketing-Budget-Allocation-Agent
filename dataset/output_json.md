# JSON fields in output.csv

Each `_json` cell contains an array of objects. Use `[]` for an empty list and `null` for a value you can't report. Use `0` for a measured zero.

## allocations_json

For each placement you’d fund, give the ad variant ID, the scope, and the amount in USD.

```json
[
  {"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_110"}, "allocation_usd": 55}
]
```

## decision_metrics_json

For each ad and placement that affects your decision, report the metric to optimize (`primary`) and the metric with a limit (`secondary`). Give both a `name`, `value`, `unit`, and `status`.

- `confirmed` means the result has settled by the cutoff.
- `pending` means the result is still expected.
- `unavailable` means there’s no usable value at the cutoff, for example when a report is missing or a denominator is zero.
- `partial_window` means the value covers part of the measurement window.
- `projected` means the value comes from a forecast.

For the secondary metric, give the `operator` and `limit`. Set `meets_limit` to `true` for a pass, `false` for a fail, or `null` if the evidence can’t establish either.

```json
[
  {
    "ad_variant_id": "ad_12",
    "scope": {"scope_id": "scope_110"},
    "primary": {"name": "cost_per_outcome", "value": 9, "unit": "USD", "status": "confirmed"},
    "secondary": {
      "name": "seven_day_uninstall_rate",
      "value": 4,
      "unit": "percent",
      "status": "confirmed",
      "operator": "<=",
      "limit": 10,
      "meets_limit": true
    }
  }
]
```

## creative_recommendations_json

Name the ad and the part you’d change or keep in `element`. Use `proposed_change` to say what you’d do. Use a `null` ad ID for a new idea with no base variant. When a timestamp, image detail, or line of copy matters, put it in `reference` and cite the source in `evidence_refs_json`.

```json
[
  {
    "ad_variant_id": "ad_13",
    "element": "video opening",
    "proposed_change": "Open with the Order ahead in the app phone shot.",
    "reference": "00:03–00:04"
  }
]
```

## comparisons_json

- `arms` lists the versions being compared.
- `varied` lists what differs between them.
- `held_fixed` lists what stays the same, such as the audience, offer, or spend per arm.

Use lists of strings for all three.

For a completed test, set `status` to `analyzed` and use the recorded comparison and arm IDs. In `finding`, explain what the test showed. Report the primary and secondary results for each arm, which arms met the secondary limit, and which results are pending. Include spend and qualifying outcomes for cost per outcome, or the counts behind a rate, when needed to check the result.

If an arm spans several deliveries, identify the deliveries and report the combined result when the evidence supports pooling them.

For a proposed test, set `status` to `proposed`, use a `null` comparison ID and short arm names, and put the result that would make you switch in `decision_rule`.

The Starbucks worked sample reports a completed Boston test and proposes a Seattle test.

```json
[
  {
    "status": "analyzed",
    "comparison_id": "ab-test_01",
    "arms": ["arm_01", "arm_02"],
    "varied": ["video attached versus text only"],
    "held_fixed": ["copy", "CTA", "offer", "audience", "placement", "spend"],
    "finding": "Video was cheaper at $6 per fulfilled order, but 12% uninstalls missed the 10% limit. Text passed at 4% and cost $9 per order."
  },
  {
    "status": "proposed",
    "comparison_id": null,
    "arms": ["current opening", "order ahead shown first"],
    "varied": ["opening scene"],
    "held_fixed": ["Seattle audience", "copy", "CTA", "offer", "placement"],
    "decision_rule": "Switch if the edit lowers cost per fulfilled first order and seven-day uninstalls stay at or below 10% after both arms settle."
  }
]
```

If the request gives prices, include `estimated_cost_usd` for both arms and any fees, `available_for_test_usd` for the budget left after rollout, and `fits_budget` for whether the test fits. Include `fits_deadline` only when the request gives a deadline for the test result. It tells whether the result can settle in time. Include sample sizes and timing when they affect feasibility.

## evidence_refs_json

Use `source_id` for the record you relied on and `detail` for the claim it supports.

```json
[
  {"source_id": "secondary-report_02", "detail": "Boston text had one uninstall across 25 reviewed installs."}
]
```
