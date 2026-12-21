# Implementation Plan: Are the Campaigns Working?

Owner: lead architect (Copilot). Implementer: Codex. Status: approved architecture, ready for M0+M1.

This plan is binding. If the implementer finds data that contradicts a rule here, stop and
report it with the case ID and row IDs; do not silently choose a different rule.

## 0. Ground rules

- Never modify anything under `dataset/`. Read SQLite files read-only (`file:...?mode=ro`, `uri=True`).
- `python code/main.py` writes `output.csv` at the repository root. No manual edits to the CSV, ever.
- Python 3.11+, standard library only for M0–M3 (`sqlite3`, `csv`, `json`, `decimal`, `dataclasses`,
  `re`, `argparse`, `logging`). `pytest` for tests. LLM SDK added only in M4.
- Money is integer cents internally. Convert to USD only in `serialize.py`.
- Deterministic code owns every number in the output. The LLM never writes an amount, count or rate.
- Every run writes a per-case trace (`code/traces/<run_id>/<case_id>.json`) recording tool calls,
  evidence IDs, constraints, allocator decisions and verifier results.

## 1. Module layout

```text
code/
  main.py                 CLI: --input, --output, --cases, --no-llm, --run-id
  agent/
    config.py             paths, constants, model settings
    db.py                 read-only connections + small typed query helpers
    models.py             dataclasses (interfaces below)
    evidence.py           cutoff engine: candidates, latest-visible reports, aggregation
    limits.py             effective ad-limit selection + limit-note parsing
    constraints.py        question directive parser (templates) + LLM fallback hook
    metrics.py            primary/secondary metrics, statuses, fundability
    allocator.py          objective scoring, greedy with shared scope room, exact modes
    comparisons.py        analyzed A/B summaries + proposed-test cost/deadline calculator
    creative.py           creative/segment evidence lookup; vision hook (M4)
    verify.py             deterministic plan verifier (invariants)
    serialize.py          output row + JSON cells, rounding, CSV writer
    rationale.py          templated rationale (LLM wording optional in M4)
    orchestrator.py       per-case pipeline; LLM tool loop in M4
    trace.py              trace + usage recorder
  evaluation/
    main.py               independent evaluator (imports only db/config, never agent logic)
    evaluation.md         generated: one verdict per scored case
    usage_report.md       generated from trace usage records
  tests/
    test_samples.py       37-sample regression
    test_*.py             unit tests per module
```

## 2. Interfaces (dataclasses in `agent/models.py`)

```python
Request: case_id, campaign_id, question, as_of(date), decision_deadline(date|None), budget_cents,
         objective, success_event, outcome_value_cents|None, incentive_cents|None,
         secondary_metric, secondary_operator, secondary_limit_pct(float)

Scope: scope_id, case_id, eligible(bool), max_spend_cents|None, dims(dict)

ReportPick: report_id, value|None, reported_on, settles_on, status   # latest visible by as_of
CandidateEvidence: scope_id, ad_id, delivery_ids[list], spend_cents, outcomes|None,
         outcome_status('confirmed'|'pending'|'unavailable'), outcome_report_ids[list],
         sec_num|None, sec_den|None, sec_status, secondary_report_ids[list]

EffectiveLimit: limit_id|None, max_spend_cents|None, remaining_capacity|None, reason, kind
Constraint: kind(enum), params(dict), source('question'|'limit_note'|'brief'), source_id,
         span(str), confidence('explicit'|'implied'), parser('template'|'llm')

CandidateMetrics: CandidateEvidence + primary_value, primary_status, secondary_rate_pct,
         secondary_status, meets_limit|None, cap_cents, fundable(bool), exclusion_reason|None,
         score(Fraction|None)

Allocation: scope_id, ad_id, cents
Plan: allocations[list[Allocation]], unallocated_cents, metrics[list[CandidateMetrics]],
      comparisons[list[dict]], creative_recs[list[dict]], evidence_refs[list[dict]],
      rationale(str), flags[list[str]]
VerifyResult: ok(bool), errors[list[str]], warnings[list[str]]
```

Every pipeline stage is a pure function, for example `build_candidates(req, db) -> list[CandidateEvidence]`
or `allocate(req, metrics, constraints) -> list[Allocation]`. M4 exposes those same functions as LLM tools.

## 3. Evidence rules (validated against all 37 samples)

1. Scopes are rows in `case_scopes` with `case_id = req.case_id`. Only `eligible = 1` scopes can be funded.
2. Candidate pairs are `(scope, ad)` combinations where `delivery_report` has rows in that scope with
   `delivery_date <= as_of` and the ad's `ad_source == 'campaign'`. Peer ads are never funded.
3. Do not pool evidence across scopes. Sum spend across all qualifying deliveries for a pair.
4. Pick primary outcomes per delivery from `outcome_reports` rows with `event == success_event`,
   `stage == 'outcome'` and `reported_on <= as_of`. Use the latest `reported_on` and break ties by
   the highest `report_id` numeric suffix. A null `count` means `pending`. No row means `unavailable`.
   For a pair: if any delivery is pending, the pair is pending. If no delivery has a report, the pair
   is unavailable.    Otherwise sum the counts. Placeholder and proxy rows ("Dashboard placeholder",
      paid clicks, sessions) all have `stage == 'funnel'`, so the stage filter already excludes them.
      Do not add separate text-based exclusion logic. Funnel rows are used only for
      `evidence_refs` and rationale context.
5. Pick secondary values the same way from `secondary_reports`, filtered to the request's
   `secondary_metric`. A null numerator means `pending`. A zero or missing denominator means
   `unavailable`. Otherwise `rate = 100 * sum(num) / sum(den)`.
6. Ignore any data where `reported_on > as_of`. Unit tests must cover case_03, where a pending row
   reported 12-11 is followed by a final row on 12-12 and `as_of` is 12-11.

## 4. Capacity rules (scope and ad)

- **Effective ad limit:** for each `(scope, ad)` pair, take the `ad_limits` rows with
  `effective_on <= as_of` and `reported_on <= as_of`. Drop any row whose note says it is not current.
  Phrases include "Not approved for the current booking" and "Next-cycle". Select the most recent row
  by `(effective_on, reported_on, limit_id)`. If no row qualifies, there is no ad limit.
- **`remaining_capacity`:** only 18 rows set it. When it is `0`, the cap is `$0`. When it is greater
  than 0, use `max_spend_usd` as the dollar cap and keep the units only for the trace and rationale.
- **Pair cap:** `min(scope.max_spend, effective_ad_limit.max_spend)`, ignoring missing values. If
  both are missing, the cap is the budget, and the trace must flag `uncapped_scope`.
- **Null scope cap is provisional assumption A1:** a missing scope cap is treated as unlimited.
  This affects 80 eligible scopes across **73 of the 500 scored cases**. All 80 scopes have
  deliveries by `as_of`, and 18 have no `ad_limits` rows, so their only cap is the budget. None of
  the samples test this case. To keep the assumption visible:
  - Set `NULL_SCOPE_CAP_POLICY = "uncapped"` in `config.py`. Also support
    `"exclude"`, which sets the cap to `$0`, from the start of M1.
  - Add the trace flag `uncapped_scope` and an `assumptions: ["A1"]` field to affected traces.
  - Add the evidence reference `detail` "no scope cap recorded; provisional A1".
  - Add one rationale clause.
  - In M5, the evaluator independently lists every A1 case, checks that allocations do not exceed
    the effective ad limit and budget, and reports funded A1 dollars under both policies.
- **Shared scope room:** each scope has one remaining-room counter shared by all of its ads.
  Each allocation reduces both the pair cap and the scope room.
- **Fundable:** `primary_status == confirmed`, `secondary_status == confirmed`,
  `meets_limit == True`, `outcomes > 0`, `cap > 0`, the pair is not excluded by a constraint and,
  for `net_value`, `net > 0`. A pending or unavailable secondary value is never fundable.

## 5. Objective optimization (business-sane, not just math-optimal)

Base algorithm: greedy by score per dollar with exact Fraction arithmetic. Sort by
`(-score, scope_id, ad_id)` and allocate `min(pair cap left, scope room left, budget left)`. This
reproduces all 37 sample allocations. Score definitions:

| Objective | Score (higher is better) | Reported primary value |
|---|---|---|
| `cost_per_outcome` | `outcomes / spend` (equivalently lowest CPO) | `spend / outcomes` (USD, 2 dp) |
| `max_confirmed_outcomes` | `outcomes / spend` | `outcomes` (count) |
| `net_value` | `((value - incentive) * outcomes - spend) / spend` | `(value - incentive) * outcomes - spend` (USD) |

Guards against useless allocations:

1. **Budget can stay unallocated.** Do not spend money just to use it. Unallocated budget is valid
   whenever no fundable pair has room. The rationale must explain what would unlock it, such as a
   pending report settling or a raised cap.
2. **Respect evidence minimums.** Directives such as "Require at least N confirmed outcomes before
   funding" make pairs with `outcomes < N` unfundable. Record the reason as
   `below_min_outcomes`.
3. **Net value needs real unit economics.** If no value per outcome is available from the request,
   a per-ad override or signed finance terms, mark net value as `unavailable` and fund nothing.
   Never guess the value.
4. **Follow structural directives exactly:**
   - `at_most_n_allocations`, such as "Use at most one…": choose the best-scoring subset by exact
     enumeration, then fill it greedily.
   - `full_budget_alternatives` or `indivisible_block`, such as "Book at most one complete block at
     its signed amount" or "No partial placement": each block is either `$0` or its exact signed
     price. Enumerate feasible block subsets (n ≤ 12, so brute force is fine), choose the highest
     objective total that fits budget and caps, and fill remaining room greedily only when
     the note permits it.
   - `projection_floor`: projected whole outcomes use
     `floor(price × historical outcomes / spend)`. Apply the threshold in the question.
   - `per_ad_value_override`: per-ad values from the question or signed finance notes replace
     `outcome_value_usd` for that ad. Subtract the incentive only when the note says
     "before the per-order incentive".
5. **Max-outcomes ties:** do not spread money for the sake of diversification. Determinism beats
   unrequested hedging. Diversify only when a directive asks for it.

## 6. Constraint extraction and validation

Sources, in precedence order: hard data (eligibility, caps, settled reports) > signed limit notes >
question directives > brief defaults. If two sources conflict, apply the more restrictive one and
add the flag `constraint_conflict`.

- **Limit notes (`limits.py`):** regex families. Each match produces a `Constraint` with
  `source_id = limit_id`. Families include:
  - `not_current`
  - `future_window`
  - `indivisible_block(amount)`
  - `finance_terms(value_per_outcome, before_incentive)`
  - `test_spec(media_per_arm, setup_fee, recipients, review_days, slot_date)`
  - `creative_restriction`
  - `backup_capacity`
  - `operational_capacity`
  - `cap_only`
  - `unknown`
- **Questions (`constraints.py`):** split the question into sentences, normalize numbers, IDs and
  dates into placeholders, then match about 30 templates covering the 190 rule-like families.
  Output types are:
  - `min_confirmed_outcomes`
  - `at_most_n_allocations`
  - `full_budget_alternatives`
  - `indivisible_block`
  - `per_ad_value_override`
  - `projection_floor`
  - `test_request(per_arm, setup_fee, deadline)`
  - `creative_followup_if_zero`
  - `peer_idea_request`
  - `secondary_floor`
  - `exclude(ad|scope)`
  - `reserve(amount)`
  - `report_field(name)`
- **Coverage report:** `python code/main.py --constraint-coverage` writes every unmatched sentence
  that contains a rule keyword, such as "at least", "at most", "only", "require", "reserve",
  "book", "$", "%", "do not", "unless" or "if". Keep improving templates until the rule-like
  unmatched count reaches 0 or each remaining sentence is reviewed as non-binding.
- **LLM fallback (M4):** use it only for unmatched rule-like sentences. Output must be strict JSON
  with the enum `kind`, typed `params` and a verbatim `span` from the source.
  Validation rejects a constraint when:
  - the span is not a substring of the source
  - the numbers in `params` are absent from the span
  - an ad or scope ID does not exist in the case
  - the kind is outside the enum

  Rejected constraints are not used and produce the flag `unparsed_constraint`.

## 7. Comparisons and creative

- **Analyzed:** use `ab_tests` rows with `reported_on <= as_of` that involve candidate ads or
  scopes. Recompute both arms' primary and secondary values with the Section 3 rules. Credit a
  specific element only when `changed_element` is the only difference and `held_fixed` covers the
  audience, placement and offer. Include `arms`, `varied`, `held_fixed` and `finding`, where the
  finding contains numbers computed in code.
- **Proposed:** add a proposal only when the question asks for a test or a deciding report is still
  pending. Use `estimated_cost_usd = arms × media_per_arm + setup_fee` and
  `available_for_test_usd = unallocated_budget_usd`. Set
  `fits_budget = estimated_cost_usd <= available_for_test_usd`. Add `fits_deadline` only when the
  question gives a date. Compute timing from the start date, which is day zero, plus delivery days
  and review days, then compare it with the deadline. Add requested fields such as
  `per_arm_affordable_usd` or `shortfall_usd` only when the question asks for them. Proposed costs
  never change the allocations or unallocated budget.
- **Creative:** recommendations cite the exact copy line, image detail or video timestamp from
  `ads` or `video_segment_metrics` with `source_id`. Before M4, generate them deterministically only
  for explicit template triggers, such as a follow-up test only when the settled count is zero.
  From M4, the LLM drafts them from retrieved creative facts. Vision is used only when the question
  or limit note refers to a visual detail. Cache vision results by media path and frame set.

## 8. Agent, allocator, verifier and evaluator interaction

```mermaid
flowchart LR
  R[Request] --> O[Orchestrator]
  O -->|tools| E[evidence/limits/metrics]
  O -->|tools| C[constraints: templates, then LLM fallback]
  O -->|tools| X[comparisons/creative]
  E --> A[allocator]
  C --> A
  A --> V[verify.py]
  X --> V
  V -->|errors: one repair turn| O
  V --> S[serialize -> output.csv + trace]
  S --> EV[evaluation/main.py independent recompute]
```

- The orchestrator decides which optional tools to call, such as comparisons, creative tools,
  vision and LLM constraint fallback. Evidence, metrics, allocator, verifier and serializer calls
  are mandatory.
- The allocator is the only component that writes amounts.
- `verify.py` checks plan invariants on every case at no LLM cost:
  - `sum + unallocated == budget`
  - every allocated pair is eligible, is a campaign ad and is fundable
  - allocations stay within pair caps and scope room
  - every cited ID exists and was visible by `as_of`
  - schema types are valid
  - proposed-test arithmetic is correct

  If verification fails, allow one LLM repair turn. If it fails again, emit a conservative
  `$0` allocation plan and flag the case for review.
- The evaluator reimplements the retrieval and metric rules from raw SQL independently. It does not
  import `agent/*` except `db.py`. It reads `output.csv` and the traces, then grades
  **Evidence / Reasoning / Decision** per case as `PASS`, `WARN` or `FAIL` with reasons and trace
  steps. It runs semantic LLM checks only for creative or comparison claims, using a sampled or
  flagged set to control cost.

## 9. Milestones

| ID | Scope | Exit criteria |
|---|---|---|
| **M0** | Scaffolding: module skeletons, `db.py`, `models.py`, CLI, trace writer, CSV writer with exact header, pytest setup | `python code/main.py --no-llm` writes 500 rows with valid empty arrays; header exact; LF; UTF-8 |
| **M1** | Deterministic baseline: Sections 3–5 (no constraints beyond eligibility/limits), decision_metrics for every eligible campaign pair with deliveries, evidence_refs, templated rationale, `verify.py` | 37/37 sample allocations and unallocated match exactly; decision_metrics statuses/values match samples (±0.01); verify passes 500/500; synthetic allocator tests 1–8 pass, 9 xfail(strict); A1 case count reported; runtime < 60 s |
| **M2** | Independent verifier (own recompute from SQL, optimality check, adversarial tests), limit-note + question template parsers, exact enumeration modes (one-block, indivisible, full-budget alternatives), per-ad values (16 net_value cases), min outcomes, projection floor, reserves, coverage report | Samples still 37/37; coverage report: 0 unreviewed rule-like sentences; unit tests per family |
| **M3** | M2 carry-over fixes (bounded-pending eligibility, repo hygiene) + comparisons (analyzed + proposed calculator, pooling, remaining test budget, deadline feasibility), deterministic creative triggers, evidence refs for them | case_01/636/637/642/643 correct; sample comparison/creative fields match structurally; arithmetic tests pass; verifier recomputes every comparison number |
| **M4** | OpenAI Responses-API agent loop (function calling + strict structured output), case-bound tools over the deterministic modules, dynamic comparison and evidence investigation, missing-test-input resolution with quote-verified sources, vision (precomputed per-media observations plus targeted follow-ups, cached), model benchmark and selective escalation, concurrency, per-case checkpoints, per-call usage log, `--mode baseline\|agent` with baseline preserved | Samples still 37/37 and 540 metrics (LLM cannot change numbers); 500/500 both verifiers; every cited id traced to a tool result; per-column delta report vs M3 baseline; usage.jsonl complete; fallback-to-baseline count reported; pytest uses a fake client (no network) |
| **M5** | Offline-first evaluator (`code/evaluation/`): three axes per case (evidence, reasoning, decision), built only from `output.csv`, M4 traces, M3 baseline, cached Decisions judgments and the independent verifier; **zero API calls by default**. Delta-vs-M3 analysis, fallback review, tool-evidence coverage, creative/test grounding audit, A1 report, SUBMISSION.md conformance check, `evaluation.md` (one verdict per scored case) and `usage_report.md` generated from `usage.jsonl`. Optional `--semantic-gaps` makes new luna Decisions calls only for cases with no cached judgment where a deterministic trigger fires, capped at 60 calls; selective single-case agent reruns only for cases the audit proves defective, merged with preserved results and re-verified | One verdict per scored case with reason and relevant steps; evaluator agrees with agent on 37 samples; usage_report totals reconcile to usage.jsonl; delta-vs-M3 table; 3 fallback cases explained; seeded-error evaluator test (evaluator FAILs injected defects); no API calls in default run |
| **M6** | Eligibility-before-allocation fix, typed evidence kinds, targeted reruns (<=25 cases, <=$5), evaluator re-run, README, `code.zip`/`chat_transcript.zip` staging. See "M6 decisions" below | 0 funded holds; 0 evaluator FAIL on scored cases; offline rebuild of output.csv from traces is byte-identical; package checks pass |

Target timing from kickoff: M0+M1 ≤ 5 h, M2 ≤ 9 h, M3 ≤ 12 h, M4 ≤ 17 h, M5 ≤ 20 h, M6 ≤ 24 h.
**Freeze rule:** after M3, the submission-ready deterministic CSV is the fallback. Later milestones
may only replace it if they pass the same regression checks.

### Assumption register and deferred decisions

| ID | Assumption or decision | Status | Independent check |
|---|---|---|---|
| A1 | Null eligible scope cap means no scope cap | Decided 2026-12-12 after review: keep. 404 capped scopes equal the budget, so null behaves like cap=budget; `exclude` would idle $6,680 in 67 cases. Affects 73 scored cases | Policy switch; M5 evaluator A1 report |
| A2 | Ties in outcome reports use the highest numeric `report_id` suffix | Provisional; not tested by samples | M1 trace counts same-date ties; review if more than 0 |
| A3 | Greedy is optimal for nested linear capacity limits | Proven for this case; checked by synthetic test 8 | M2 reruns the test with exact modes |
| D1 | LLM runtime model for M4 | Decided 2026-12-12: provider OpenAI, Responses API. Orchestrator and vision default `gpt-6.2-sol` ($2/$10 per 1M); escalation `gpt-6.3-astra` ($8/$40); bulk or cheap extraction `gpt-6.1-terra`/`gpt-6-luna` only if a benchmark shows no loss. All support function calling, structured outputs and image input per the OpenAI models page. Final choice confirmed by an M4 benchmark on the 37 samples plus a hard slice; prices pinned in config | M4 benchmark table in interview_prep |
| D2 | OpenAI Decisions API (`POST /v1/decisions`, `client.decisions.create`, only `gpt-6-luna`, $0.10/$0.50 per 1M) | Decided 2026-12-12: use as a focused semantic-check layer next to Responses, never as orchestrator, allocator or verifier replacement. Uses: (a) M4 claim-support and escalation-routing signals, (b) M5 evaluator semantic checks on all cases, (c) cheap yes/no visual checks on frames. Adopted per use only where the seeded-error benchmark meets thresholds; otherwise advisory | Seeded-error benchmark in M4 (recall >= 0.85 at false-positive rate <= 0.10 to be a gate; below that it stays a WARN) |

## 10. Output serialization rules

- Header: `case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,creative_recommendations_json,comparisons_json,evidence_refs_json,rationale`.
- Write compact JSON with `separators=(",", ":")` and `ensure_ascii=False`. Use the `csv` module
  with `lineterminator="\n"` and UTF-8 encoding without a BOM.
- Write money as a number with up to two decimal places, and write whole dollars as integers.
  Round rates to two decimal places.
- Use `null` for unknown values and `0` for measured zero.
- In `decision_metrics_json`, include one item per eligible campaign `(scope, ad)` pair with
  delivered evidence by `as_of`, ordered by `scope_id`, then `ad_id`. Include `spend_usd` and
  `qualifying_outcomes` only when they are known.
- In `evidence_refs_json`, cite:
  - the case ID for the budget and limit
  - each scope used
  - outcome and secondary report IDs used
  - the effective ad-limit IDs
  - comparison, segment and ad IDs cited

  Each reference includes `source_id` and a one-line `detail` generated from values.

## 11. Testing

- `tests/test_samples.py`: run the pipeline on all 37 sample requests and compare allocations and
  unallocated amounts exactly. Compare metric values within `0.01` and statuses exactly.
- Add unit tests for:
  - cutoff revision handling (case_03)
  - spillover across ads in one scope (cases 16 and 26)
  - not-current limit exclusion
  - `remaining_capacity == 0`
  - null scope caps
  - net value with per-ad overrides
  - indivisible enumeration
  - test-cost arithmetic (cases 636 and 637)
- `tests/test_allocator_synthetic.py` (M1). Build hand-made `CandidateMetrics` inputs without a
  database. Capacity is nested: pair cap, then shared scope room, then budget. No ad-limit note
  restricts capacity across scopes; a check of all `ad_limits.reason` text found none. For linear
  objectives, greedy by score per dollar is therefore optimal. The tests check that claim directly
  and record where it stops holding.
  1. Spillover: scope room `$100`. Ad A has the better score and cap `$60`; ad B has cap `$80`.
     Expect A `$60` and B `$40`.
  2. Shared room blocks a worse ad: two ads in one scope fill the room, so the lower-scoring ad
     gets only the remainder.
  3. Budget binds before caps: the budget is spent in score order, and the last pair is partially
     funded.
  4. Tie-breaking: equal scores are ordered by `(scope_id, ad_id)`, and the result is identical
     across 10 shuffled input orders.
  5. Cents edge case: caps that are not whole dollars, such as `$33.33`, still satisfy
     `sum + unallocated == budget` exactly.
  6. Null scope cap A1 under both policies: `uncapped` limits funding by the ad limit or budget;
     `exclude` gives `$0`.
  7. `remaining_capacity == 0` gives a `$0` cap even when `max_spend_usd > 0`.
  8. Optimality property: generate 300 random instances with a fixed seed. Each has at most 3 scopes,
     4 pairs, whole-dollar caps up to `$50` and a budget up to `$120`. Compare greedy with brute
     force over whole-dollar allocations for `max_confirmed_outcomes` and `net_value`.
     Greedy must equal the brute-force optimum.
  9. Known greedy failures, marked with
     `pytest.mark.xfail(strict=True, reason="M2 exact mode")`:
     - Indivisible block: budget `$100`. Block A costs exactly `$100` at 2 outcomes per dollar.
       Divisible B has cap `$60` at 3 outcomes per dollar. The optimum is A, with 200 outcomes.
       Greedy chooses B, with 180 outcomes.
     - At most one allocation: greedy splits money across two pairs.

    In M2, these tests must pass without `xfail`. Run the optimality property again with exact modes
    enabled.
- Property checks across all 500 scored cases:
  - reconciliation
  - caps
  - eligibility
  - no peer ads
  - no IDs reported after `as_of`

## M6 decisions (decided 2026-12-13 after M5: 139 PASS / 342 WARN / 19 FAIL, $32.47 spent)

1. **The allocation is wrong, not the rationale.** In all 16 funded-hold cases the agent read a real client restriction (signed handoff clearing only one creative, a placement-approval requirement the ad's copy fails). The deterministic allocator never saw it because it lives in `ad_limits.reason`, the brief or the served image, not in numeric fields. Rewriting rationales to agree would ship a non-compliant allocation.
2. **Eligibility before allocation.** Add an ad-level eligibility finding (`blocked`, `cleared`, `unknown`) per (scope, ad) with typed evidence. The allocator excludes `blocked` pairs and reallocates, or leaves budget unallocated if none remain. `unknown` funds with an explicit conditional. "Hold" wording is allowed only for a pair with $0 allocated. Later `effective_on` signed notes supersede earlier ones. The verifier checks allocation vs findings; the rationale is regenerated from the final allocation.
3. **Three evidence kinds, never interchangeable:** `catalog_copy` (caption text in ads.sqlite), `served_artwork` (a recorded media observation with frame or timestamp), `signed_clearance` (an ad_limits reason with a date). A claim about on-image text needs `served_artwork`; a clearance needs `signed_clearance`. The output contract has no kind field, so the kind is carried in the `detail` prefix and in the trace, and checked by the verifier.
4. **Test-variable fidelity.** When the request names the variable (case_100: first flavor shot), a proposal's `varied` list must be exactly that variable and the rest held fixed. Copy-only designs are rejected.
5. **Fallbacks 52, 100, 305** are fixed by 3 and 4 and rerun; baseline fallback is retained if repair fails again.
6. **Warning triage.** Fix: 121 retrieved-but-uncited IDs (deterministic evidence_refs builder), numeric-value whitelist for derived amounts, 22 `contradicted` claims. Accept and document as honest uncertainty: 84 `insufficient_evidence`, 49 disclosed missing deliveries. Needs-repair proposals (49) are triaged offline; only claims that bear on the funded decision are rerun.
7. **Spend discipline.** Offline first: lexical gate over all 500 cases for blocking language in ad_limits/brief against the funded ad, then rerun only affected cases (the 16 + 3 + any gate or contradiction hits), capped at 25 cases and $5. No full rerun. Report M6 spend separately; the total reconciles to $32.47 plus M6.
8. **Reproducibility.** `main.py --from-traces` rebuilds output.csv offline from preserved traces, byte-identical; model nondeterminism and unpinned reruns are documented in README. The evaluator is re-run on the final output; the M5 report is kept as a baseline snapshot so before/after is honest.


## M6.1 (optional, offline, 0 API)
Fix eligibility.frames_for: do not drop all frames of an .mp4 ad with no video_segment_metrics rows; windows only narrow when present. Replay offline (agent/replay.py), re-verify, expect <=3 cases (171, 407, 581) to change and explain every diff in allocation_changes.md. Add a 'funds a blocked ad' mutation control to the evaluator. README: state the lexicon is dataset-specific. Acceptance: all tests pass, 500/500 independent verifier, conformance PASS, 0 API calls, no other allocation changes. Then rebuild all three zips (chat_transcript.zip must contain final log.txt).

## M7 completion update (2026-12-21)

M7 was completed on branch `m7-decision-authority`. The deterministic 500-case
replay from saved M4 traces passed both verifiers for every case and rebuilt
byte-for-byte. The regression suite passed 191 tests. The evaluator reports
220 PASS / 280 WARN / 0 FAIL, with 26 unresolved mandatory requirements
withheld from spend. The local Ollama ablation did not improve held-out
accuracy or automated coverage over deterministic policy, so it remains
opt-in. No fresh 500-case API inference or clean-environment installation run
was performed. Historical cost reconciliation is documented in
`evaluation/usage_report.md`; the actual submitted root `output.csv` and
participant dataset were intentionally preserved.

The M7 source commit is
`2efa0dad18f34f29728a199e3541d170160ad263`. The generated M7 run traces are
local, ignored artifacts rather than versioned files. Remaining limitations
include domain-specific eligibility rules, a small held-out benchmark, and
hundreds of evaluator warnings; a passing verifier is not proof those
limitations are resolved.
