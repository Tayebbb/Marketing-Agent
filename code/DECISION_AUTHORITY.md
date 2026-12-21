# M7 decision authority

## Spend authority

Spend is permitted only when `Finding.permits_spend` is true (`agent/eligibility.py`), which requires the central decision state to be `CLEARED`.

| Step | Function | Authority |
|---|---|---|
| 1 | `eligibility.eligible` | Evaluates deterministic evidence rules and returns a finding; it does not allocate money. |
| 2 | `policy.restriction_signals` / `policy.is_eligibility_restriction` | Finds requirement-like source language and filters request-only metric or follow-up-test instructions. |
| 3 | `eligibility.assess` → `policy.decide` | Combines the finding, source-bound model flags and human resolution. `BLOCKED` returns immediately; unmatched mandatory signals and unknown mandatory findings remain `REVIEW_REQUIRED`. |
| 4 | `Finding.permits_spend` | The single eligibility property consumed by allocation and verifiers. A model flag can lower authority, never raise it. |
| 5 | `orchestrator.build_plan` | Sets `CandidateMetrics.fundable=False` for every pair whose finding does not permit spend. |
| 6 | `allocator.allocate` / `allocator.allocate_portfolio` | Selects among the already fundable metrics; it cannot clear an eligibility finding. |
| 7 | `verify.verify_plan` / `verify_independent.verify_independent` | Re-check the allocation. The independent path rebuilds expected evidence and clearance from raw SQLite sources. |

`review.resolve` requires a named reviewer. Approval can resolve `REVIEW_REQUIRED` only; it cannot override `BLOCKED`. In unattended runs, unresolved mandatory restrictions leave the affected budget unallocated. Queue operations are available through `python main.py review ...`; the SQLite path can be overridden with `REVIEW_DB`.

## Latest offline validation

`--repair-from-traces` replayed all 500 saved M4 cases with current M7 policy and no provider calls. Both verifiers passed 500/500. There were 37 allocation changes relative to the source M4 output; comparison against the saved M6 baseline identifies seven changed cases: `case_138`, `case_171`, `case_407`, `case_426`, `case_581`, `case_638`, and `case_639`. In the two address/crop cases, `case_638` (top-76% crop and unchanged copy/CTA) and `case_639` (full image has the wrong address), all $150 remains unallocated pending review.

The offline evaluator reports 220 PASS, 280 WARN, and 0 FAIL. The 37-case regression sample matched 37/37 allocation records and 540/540 metric values. All six seeded evaluator mutations were caught. Coverage aggregation found 3,765 expected and retrieved evidence records: 2,190 confirmed, 44 pending, 467 excluded, 0 unavailable, and 26 unresolved mandatory requirements. The latter remain review items rather than funded candidates.

The held-out eligibility benchmark has only 14 examples: deterministic policy accuracy is 100%, with 71.4% review rate and 28.6% automated coverage. The local `qwen2.5:0.5b` ablation used 16 calls at $0.00; it reduced held-out accuracy to 78.6% and automated coverage to 7.1%. Keep it opt-in; it did not demonstrate a benefit over deterministic policy.

## Limitations

- The deterministic rule tables in `eligibility.py` still contain campaign/domain wording and require broader unseen-family validation. Case-ID-specific answer branches have been removed from `replay.py`, but this is not yet a general semantic policy engine.
- The 26 unresolved mandatory evidence pairs and 280 WARN cases are not cleared by the passing verifier totals. The evaluator still reports semantic-claim support, requested-reference, test-fit, and clearance gaps; inspect `traces/m7-replay-policyfix/evaluation/evaluation.md`.
- The 25-example benchmark is too small to establish generalization. The local model worsened held-out accuracy and coverage.
- This was an offline replay of preserved M4 evidence, not a fresh 500-case API inference. No new paid API run or clean-environment installation test was performed.
- Historical usage reconciliation attributes $15.311993675 to the scored M4 run and $32.474409200 to development through that run. The current replay added $0.00.
- No commit or push was made.

## Interview checks

1. Which property gates allocation, and why can `policy.decide` never change `BLOCKED` to `CLEARED`?
2. In `case_638`, which request evidence made the crop mandatory, and why is the budget held rather than split between candidates?
3. What is the distinction between 3,765 retrieved evidence records and 2,190 confirmed records?
4. Why is the local model disabled by default after its held-out benchmark?
