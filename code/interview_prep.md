# Campaign Agent Architecture and Interview Prep

Copilot recorded the architectural recommendation on 2026-12-12. Codex's M0/M1 implementation notes and run results follow the planning notes below.

## Executive decision

Use **one orchestration agent with typed tools**, backed by a deterministic evidence and decision engine. Do not use the LLM as the database, calculator, allocator, cutoff filter, or output serializer.

Keep the agent genuinely agentic in the narrow places where judgment is needed:

- Interpret the request and extract constraints that are present only in prose.
- Interpret authoritative free text in campaign briefs and `ad_limits.reason`.
- Decide whether a creative, peer, video segment, or completed comparison is relevant.
- Form a creative hypothesis or future test and explain the decision.

Move the correctness-critical work into deterministic tools:

- Retrieve a complete, cutoff-safe evidence bundle.
- Select the current effective limits.
- Calculate primary and secondary metrics.
- Apply eligibility, capacity, budget, and test-feasibility constraints.
- Optimize allocations for the requested objective.
- Generate and validate the exact CSV JSON shape.

Do not add multiple LLM agents for the normal case path. Separate modules are useful; separate conversational agents are not. The problem is too sequential and small for a multi-agent architecture to add reliability, and duplicated agents would make citations, state, token accounting, and retries harder to audit.

## What the actual dataset changes

- 500 scored requests across 30 campaigns.
- 1,239 case scopes, or about 2.3 scopes per case.
- 2,155 deliveries, averaging about 1.7 deliveries per scope and only 1.005 deliveries per ad/scope pair.
- 4,571 outcome reports and 2,193 secondary reports.
- 98 A/B comparisons across 210 arm/delivery rows.
- 221 catalog ads: 207 campaign ads and 14 peer ads.
- 88 unique media files totaling about 23 MB; the complete supplied dataset is about 25 MB.
- 221 ads reuse a much smaller media corpus, so creative analysis should be cached by unique file/hash.
- 418 cases optimize cost per outcome, 30 maximize confirmed outcomes, and 52 maximize net value.
- 490 secondary constraints use `<=`; 10 use `>=`.

This is a small, local, offline batch workload. It does not need a service mesh, distributed database, queueing platform, replicas, or a CDN. A single reproducible Python process with bounded concurrency is enough. The expensive resource is model usage, not SQL or CPU.

## Recommended architecture

```mermaid
flowchart LR
    R[Marketing request] --> P[Constraint parser]
    R --> E[Evidence service]
    B[Campaign brief] --> E
    D[(Read-only SQLite)] --> E
    E --> C[Candidate table and citation set]
    P --> C
    C --> O[Deterministic optimizer]
    C --> A[Optional creative or A/B analysis tool]
    A --> F[Structured narrative facts]
    O --> V[Deterministic verifier]
    F --> V
    V -->|pass| W[CSV row writer]
    V -->|failure diagnostics| P
    V --> EV[Independent evaluator and traces]
    W --> OUT[output.csv]
```

### 1. Orchestrator agent

The orchestrator receives one case and must:

1. Read the brief and request.
2. Call the evidence tool to obtain the complete canonical case bundle.
3. Produce a strict `ParsedConstraints` object for non-column requirements.
4. Decide whether it needs creative inspection, completed-comparison interpretation, or a future-test design.
5. Submit deterministic facts and parsed constraints to the optimizer.
6. Draft only the human-readable rationale and structured creative/comparison narratives.
7. Run validation and perform one bounded correction if validation fails.

Mandatory retrieval is not optional. The agent may choose how much optional creative analysis is needed, but it cannot skip the canonical brief, scopes, limits, deliveries, outcomes, and secondary reports.

### 2. Evidence retrieval layer

Build one immutable `EvidenceBundle` per `case_id`. It should contain:

- Request and campaign brief.
- Only the case's `case_id`-matched scopes.
- Eligible and ineligible scopes, because explanations may need to distinguish them.
- Current ad limits and superseded limits available before the cutoff.
- Campaign deliveries and ads; peer ads are benchmark candidates, never fundable candidates.
- Outcome rows for the right delivery and exact `success_event`.
- Secondary rows for the exact requested metric.
- Completed A/B arm assignments.
- Relevant video segment reports and ad creative references.
- A source manifest mapping every fact to `source_id`.

The evidence tool should expose typed objects, not unrestricted SQL or text. This prevents the agent from bypassing cutoff logic and inventing joins.

### 3. Cutoff and report-state rules

Use `as_of` as the inclusive evidence cutoff.

- A row is visible only when `reported_on <= as_of`.
- For a report or limit, a later `effective_on`, `reported_on`, or `settles_on` cannot influence the current allocation.
- For repeated ad limits, select the latest visible record for the same ad/scope with `effective_on <= as_of`; do not use the smallest cap or the first row.
- A performance row with `settles_on IS NULL` is settled at publication.
- A performance row with `settles_on > as_of` is pending.
- A missing numerator, null report, zero denominator, or unusable cohort is `unavailable` or `pending` as appropriate, never a measured zero.
- A real numerator of zero with a positive denominator is `0`, and is confirmed only when settled.

Outcome rows are unique by logical delivery/event/stage series in this dataset, so do not sum duplicate events across stages. Secondary reports can have two or three revisions for one delivery/metric/window: select the latest visible revision, not the earliest row and not the sum.

### 4. Constraint parsing

The LLM should parse only a narrow schema, for example:

```text
ParsedConstraints
- requested_scope_labels / excluded_scope_labels
- required_platform, placement, language, device, or audience
- required_ad_ids / excluded_ad_ids
- min_confirmed_outcomes
- reserve_for_rollout or reserve_for_test
- requested_allocation_order
- per-ad outcome values or incentive costs stated in prose
- test comparison, arm price, one-time fee, start date, delivery days, reporting days
- required creative/test/benchmark explanation
```

Every parsed constraint must cite its source text and target field. If the LLM cannot represent a request requirement in the schema, the case must fail explicitly instead of silently dropping it.

`ad_limits.reason` must be parsed as well as the request. It contains authoritative details such as:

- zero-spend creative blocks,
- signed versus provisional caps,
- per-arm media minimums,
- one-time experiment setup fees,
- recipient/sample capacity,
- daily assignment capacity,
- delivery and review timing.

This is the largest reason a purely SQL optimizer is insufficient.

### 5. Candidate construction

Only campaign ads in an eligible case scope are fundable. Peer ads can support a benchmark or creative hypothesis but cannot receive allocation.

For each candidate `(ad_id, scope_id)`:

1. Aggregate only compatible deliveries for the same ad and scope.
2. Use the exact qualifying outcome row for `success_event` and the final stage.
3. Aggregate spend and confirmed qualifying outcomes.
4. Recompute the secondary metric from numerator and denominator counts, never average percentages.
5. Attach the current scope cap and current visible ad-limit cap.
6. Attach outcome-value and incentive-cost terms if applicable.
7. Mark evidence status: confirmed, pending, partial_window, unavailable, or projected.

No-funding rules:

- Unknown or ineligible scope.
- Peer or historical scope with `case_id IS NULL`.
- Current effective cap is zero.
- Required secondary result is pending or unavailable.
- Confirmed secondary result fails the client's operator and limit.
- No usable confirmed qualifying outcome evidence when the request requires a proven candidate.
- Parsed request-specific proof threshold is not met.

Pending evidence may be shown in the explanation as a what-if, but it must not be treated as approved evidence for today's allocation.

### 6. Deterministic budget optimization

Represent each candidate with:

- request-level budget `B`,
- scope capacity `S_j`,
- ad/scope cap `L_ij`,
- optional remaining unit capacity,
- historical spend `spend_i`,
- confirmed outcomes `outcomes_i`,
- confirmed secondary rate and hard pass/fail,
- objective-specific yield.

The optimization is a small continuous linear allocation problem:

```text
maximize objective(x_i)
subject to:
    sum_i x_i <= B
    sum_(i in scope j) x_i <= S_j
    x_i <= L_ij
    x_i / cpo_i <= remaining_unit_capacity_i, where applicable
    x_i >= 0
```

For `cost_per_outcome`:

```text
cpo_i = historical_spend_i / confirmed_outcomes_i
incremental expected outcomes from x_i = x_i / cpo_i
```

Maximize expected confirmed outcomes, equivalently allocate from the best eligible outcome throughput subject to all shared caps. A naive global sort is insufficient if scope caps and ad caps couple candidates; implement a deterministic LP/greedy-with-reconciliation that satisfies the coupled constraints.

For `max_confirmed_outcomes`, use the same confirmed-outcome throughput unless the request explicitly defines a fixed booking block. The output metric name remains `max_confirmed_outcomes`.

For `net_value`:

```text
observed_net_i = outcome_value_i * confirmed_outcomes_i - incentive_i * confirmed_outcomes_i - spend_i
net_yield_per_dollar_i = observed_net_i / spend_i
rollout_objective = sum_i x_i * net_yield_per_dollar_i
```

Use signed per-ad value terms from the request or authoritative brief, including whether returns and offer credits are already included. Do not invent values.

Tie-breaking must be documented and stable: better secondary cushion, then more settled evidence, then larger denominator, then lexical ad/scope ID. A deterministic tie-break matters for reproducibility, not just optimizer correctness.

After optimization, reconcile exactly:

```text
sum(allocation_usd) + unallocated_budget_usd = request.budget_usd
```

Leave unsupported budget unallocated. Do not make a weak allocation just to consume the budget.

## Historical uncertainty

Do not pretend historical point estimates are future guarantees.

- Always preserve spend, outcome count, secondary numerator, secondary denominator, and report dates.
- Rank candidates by point throughput because the challenge asks for a decision from historical evidence.
- Use denominator size and secondary cushion as risk-aware tie-breakers, not as an undocumented change to the client's stated limit.
- If the request asks for sensitivity, compute exact scenarios such as “one additional return” from the raw counts.
- Show confidence or uncertainty only when requested or when it materially changes the recommendation.
- Do not silently substitute a Bayesian/winsorized estimate for the observed metric; it can disagree with the published output and evaluator.

A useful optional internal risk field is a Wilson interval for secondary rates and a small-sample flag. It may influence an explanation or test recommendation, but a candidate must still be judged against the explicit stated limit unless the request asks for a conservative rule.

## Creative and vision analysis

Use a tool-gated vision path, not a full-video call for every case.

Run vision only when the question requires a visual detail that is absent from `ad_copy`, `cta`, A/B metadata, or video segment metrics. Cache the result by media path/hash.

For video:

1. Read segment reports first.
2. Select timestamps around the requested scene, the strongest CTA-click segment, a sharp playback drop, and a representative ending frame.
3. Extract a small frame strip rather than transmitting the whole video.
4. Return exact timestamps and visual observations as structured facts.
5. Cite the frame/time or `segment_report_id` that supports the recommendation.

For stills and carousels, inspect the specific referenced asset and split multiline `media_path` values correctly. For text-only changes, use `ad_copy` and `cta`; do not spend a vision call.

Do not use peer creative or peer performance as a direct equivalent. The peer can suggest an angle, but it is only a benchmark when outcome definition, audience, placement, offer, and measurement window are comparable.

## A/B comparisons and future tests

### Completed comparisons

For each arm:

- Aggregate all assigned deliveries only when the audience, placement, offer, and measurement window are compatible.
- Recompute primary and secondary results from raw rows.
- Report the changed element separately from the full-ad result.
- Credit a specific creative element only if it was isolated by the design.
- Mark pending arms honestly.
- Use `reported_on` and `settles_on` to determine whether the comparison is usable at the cutoff.

### Proposed tests

Every proposal should include:

- Arm A and Arm B.
- Exactly what varies.
- Explicit held-fixed dimensions.
- A decision rule on both primary and secondary metrics.
- Cost of both arms plus one-time fees.
- Current rollout balance available for the test.
- `fits_budget` based on that balance.
- `fits_deadline` only when a result date is requested and report timing is supplied.

The proposed test cost is a feasibility check. It does not reduce `unallocated_budget_usd`, because that field is based on rollout allocations alone.

## Ambiguity, insufficient evidence, and edge-case policy

The first architecture draft listed edge cases but did not define what the agent should do when the request is unclear or the evidence is weak. This section fills that gap. It is a decision policy, not an extra agent.

### Principle: degrade toward a conservative answer that matches the contract

The system never asks the client a clarifying question at run time. The batch has no human in the loop. When direction or evidence is insufficient, the agent:

1. Uses the structured request fields as the default policy: `objective`, secondary metric, operator, limit, `budget_usd`, and `as_of`.
2. Applies only constraints it can cite from a source.
3. Allocates only to candidates the evidence supports.
4. Leaves the rest of the budget in `unallocated_budget_usd`.
5. Reports missing values as `null`, `pending`, or `unavailable`, never as an invented `0`.
6. States the assumption or missing evidence in `rationale` and, when useful, proposes a test that would resolve it.

Abstaining from part of the budget is a valid answer. A plausible but unsupported allocation is not.

### Constraint precedence when instructions conflict or are vague

| Rank | Source | Example | Can it be overridden? |
|---:|---|---|---|
| 1 | Data-contract facts | Ineligible scope, peer ad, cutoff, settled status | No |
| 2 | Effective signed or revised limits at `as_of` | Signed cap, zero-spend creative block, setup fee | Only by a later effective record |
| 3 | Structured request fields | Objective, secondary limit, budget | No |
| 4 | Explicit prose constraints in the question | “Keep at least $30 in reserve,” “exclude Stories” | Only if they conflict with ranks 1–3 |
| 5 | Brief guidance | Brand tone, preferred placements | Yes, by ranks 1–4 |
| 6 | Soft preferences and inference | “Lean toward video” | Yes; trace when used |

If prose conflicts with a structured field, follow the structured field and explain the conflict. If two prose constraints conflict, choose the more restrictive feasible interpretation and record the choice.

### Parser rules for unclear direction

The LLM constraint parser returns a closed schema. It does not return free-form instructions. Each extracted constraint must include:

- `type` from an allowed enum
- normalized value or scope
- exact `source_span` from the question, brief, or limit note
- `confidence`: `explicit`, `implied`, or `unsupported`

Only `explicit` constraints become hard optimizer constraints. An `implied` constraint may affect ordering or the narrative only if a deterministic check confirms it is consistent with the evidence. Discard `unsupported` items and record them in the trace. If the parser cannot map a request phrase to the schema, it records that phrase under `unresolved_phrases`. The evaluator then reviews whether the omission changed the decision.

If the question names a scope, ad, or creative ID that does not exist for the case, do not substitute a similar item. Mark it unresolved, decide from the remaining valid candidates, and explain the issue.

### Evidence-state taxonomy

Before optimization, the system labels every candidate metric:

| State | Meaning | Output value | Allocation effect |
|---|---|---|---|
| `confirmed` | Settled and visible at `as_of`, with a nonzero denominator when one is required | Exact value | Eligible to rank |
| `pending` | Reported, but `settles_on > as_of` or the latest revision is pending | `null` plus status `pending` | No allocation from a metric that is still pending |
| `unavailable` | Missing report, null numerator, or zero denominator | `null` plus status `unavailable` | No allocation when a required metric is missing |
| `zero_outcome` | Spend is greater than 0 and confirmed outcomes equal 0 | CPO `null` and `unavailable`, with outcomes `0` | No allocation for CPO or max-outcome objectives |
| `fails_limit` | Confirmed secondary metric violates the limit | Exact value, `meets_limit:false` | Excluded |
| `ineligible` | Not eligible for this case, blocked, or capped at zero | Omit, or report only if it explains the decision | Excluded |
| `low_sample` | Confirmed but based on a small denominator | Exact value plus caveat | Allowed only by the explicit rule; a test may be proposed |

`meets_limit` is `null` whenever the secondary metric is pending or unavailable. Do not treat unknown secondary evidence as passing.

### Insufficient-evidence decision table

| Situation | Decision |
|---|---|
| No eligible candidate with settled primary and secondary evidence | Allocate `$0`, set `unallocated_budget_usd = budget_usd`, report statuses, and propose a test if one is useful and affordable |
| Some candidates are supported | Fund only supported candidates up to their caps and leave the rest unallocated |
| Every supported candidate fails the secondary limit | Allocate `$0`. Do not loosen the client's limit |
| All effective caps are zero | Allocate `$0` and cite the limit records |
| Pending evidence could reverse the ranking | Decide on settled evidence only, then name the pending report and its settle date in the rationale |
| CPO is undefined because outcomes are zero | Use `null` or `unavailable` for CPO. Do not use infinity or `spend/0` |
| Net value is negative for every candidate | For `net_value`, allocate `$0` because more spend lowers the objective |
| Only peer evidence exists | Use it only as a benchmark or idea source. Never fund a peer ad or treat peer results as campaign evidence |
| Only impressions, clicks, or segment engagement exist | These can support a creative hypothesis, but they cannot replace confirmed outcomes for allocation |
| Media is missing, the path is malformed, or vision fails | Fall back to `ad_copy`, CTA, and metadata. Do not make claims about unseen visuals. Mark the creative recommendation as text-based |
| Test cost exceeds remaining rollout balance | Report `fits_budget:false`. Do not reduce rollout spend unless the question explicitly requests a test |
| Test cannot settle before the requested date | Report `fits_deadline:false` with sample size and timing used |
| Exact ties remain after deterministic tie-breaks | Use lexical ID ordering for reproducibility and disclose the tie |

### Low samples and uncertainty

Insufficient evidence includes weak evidence, not just missing evidence. The policy is:

- Keep the client's limit test exact on observed values.
- Show a `low_sample` caveat when a denominator is small or a single event would change `meets_limit`. Calculate that one-event check from raw counts.
- Do not change the ranking metric with an undocumented Bayesian estimate.
- If one additional event would change the decision, say so and consider proposing a test.

This keeps the result reproducible against the evaluator while still making uncertainty visible.

### Failure handling for models and tools

| Failure | Handling |
|---|---|
| Parser returns invalid JSON | Retry once with validation errors. If it fails again, use structured fields only and flag the case |
| Vision times out | Return the text-only creative path and record the failure in the trace |
| Verifier still fails after the one allowed correction | Emit a valid conservative row that allocates `$0`, explain the failure, and mark the case for review. Never leave a case ID missing |
| Model nondeterminism | Use temperature 0, fixed prompts, cached tool results, and deterministic serialization |
| Rounding drift | Store cents as integers and run the reconciliation identity on integer cents |

The conservative fallback row is a safety net, not a scoring strategy. If the fallback rate is high, the pipeline has a bug to fix before the final run.

### How we verify that the edge-case policy works

- **Coverage report:** Count cases by evidence state, abstention, partial allocation, fallback, and unresolved phrases across all 500 rows. A spike in any bucket points to a bug or policy problem.
- **Worked samples:** Every sample output must reproduce its allocation, statuses, and nulls.
- **Adversarial fixtures:** Add small synthetic tests for:
  - zero denominators
  - pending-only evidence
  - all limits failing
  - zero caps
  - signed-limit revisions after `as_of`
  - conflicting prose
  - missing media
  - nonexistent IDs
  - negative net value
  - ties
  - tests that do not fit the budget
- **Evaluator checks:** The independent evaluator recomputes each evidence state from raw rows. It fails a case if:
  - a `pending` or `unavailable` candidate receives money
  - an unknown limit is reported as `meets_limit:true`
  - the row contains an invented value

Synthetic fixtures belong in test code. They must never be written into the official `dataset/`.

### Interview answer

> “When the request was ambiguous, the agent did not guess. Structured fields set the default. The LLM could add only constraints it cited, and a precedence order resolved conflicts. When evidence was missing, pending, or weak, the evidence-state labels made that explicit. The optimizer funded only supported candidates and left the rest unallocated. The output used `null`, `pending`, and `unavailable` instead of fake zeros, and the evaluator checked that no unsupported candidate received money.”

## Verification: replace “a second LLM pass for everything”

Use layered verification instead of a general second LLM call:

1. **Schema verifier:** CSV columns, case coverage, JSON parseability, types, `null` versus `0`, and required object fields.
2. **Evidence verifier:** cutoff, source IDs, source-to-case relevance, exact scope/ad/delivery joins.
3. **Metric verifier:** independently recomputes CPO, outcome count, rates, status, and `meets_limit`.
4. **Constraint verifier:** eligibility, effective caps, request-specific constraints, budget reconciliation, test cost/deadline.
5. **Semantic verifier:** only for rows with creative/comparison claims, comparing the generated statement with structured evidence and citations.

On a failure, give the orchestrator specific machine-readable diagnostics and allow one correction attempt. If it still fails, emit an explicit per-case failure for investigation; do not shape an invalid row into apparent success.

A second unrestricted LLM pass is usually not worth it: it doubles model cost, can repeat the same mistaken premise, and is not independent of the prompt context. Use a small model as a selective semantic shadow reviewer only for ambiguous creative/A/B output or for final sample/evaluation checks.

## Independent evaluator

The evaluator must read the raw dataset, output rows, and production trace independently. It must not trust planner-produced metrics, and it should not import the optimizer's calculation helpers.

At minimum, each case verdict should cover:

- Evidence relevance and complete retrieval.
- `as_of` compliance.
- Primary and secondary calculations.
- Eligibility, ad source, scope, and effective-limit compliance.
- Budget and capacity reconciliation.
- Completed comparison pooling and causal claim.
- Future-test design, cost, and timing.
- Creative claim and cited timestamp/image/copy.
- Peer-use comparability.
- Output schema and rationale consistency.

Deterministic checks should dominate. A separate evaluator-model call is optional for the soft semantic portion only, and its inputs should be the raw evidence plus the output claim—not the planner's hidden chain of thought.

## Tracing, caching, cost, and runtime

Trace one compact structured record per case:

- Request hash, `case_id`, cutoff.
- Tool calls and returned source IDs.
- Parsed constraint object and its textual anchors.
- Candidate table used by the optimizer.
- Final allocation and verification result.
- Model provider/name, calls, input/output tokens, and estimated cost.
- Creative-cache hits and vision frames used.
- Retry diagnostics.

Cache:

- SQLite evidence by immutable query key including `case_id` and `as_of`.
- Ad and brief text by stable source ID.
- Parsed creative/media results by content hash.
- Completed comparison calculations by comparison ID plus cutoff.

Do not cache final plans across requests: budgets, scope caps, as-of dates, limits, and prose constraints differ.

Expected baseline is one orchestration/constraint call per request plus optional semantic calls. At 500 requests, the most important cost control is caching creative interpretations and avoiding a second full LLM pass. Bounded parallelism around independent model calls is sufficient; no persistent queue is needed.

## Why this is more reliable than an all-LLM or multi-agent design

| Alternative | Benefit | Failure mode | Decision |
|---|---|---|---|
| All-LLM planning and allocation | Highly flexible | Numeric drift, cutoff leakage, invalid JSON, inconsistent caps, high token cost | Reject |
| Fully deterministic rules and templates | Cheapest and most reproducible | Weak on prose-only constraints, creative hypotheses, and test design | Use as the verified baseline inside the hybrid |
| One orchestration agent with typed tools | Agentic choice with enforceable correctness | Requires a strong structured interface and verifier | Recommended |
| Specialized retrieval/creative/optimizer agents | Apparent modularity | Shared-state ambiguity, duplicate calls, conflicting evidence, more traces and cost | Reject as separate agents; keep them as tools |
| LLM verifier for every row | May catch prose inconsistency | Expensive and correlated with the planner; can bless the same error | Use selectively |
| Full video sent to a vision model | Simple integration | Repeated cost and noisy interpretation | Extract targeted frames only |

## System-design diagnostic

**Current proposal score: 3/10.**

Passing rows as originally described: explicit high-level requirements and a cache concept. Failing rows and the required fixes are:

- **QPS and storage estimate:** use the measured 500-case, 25 MB batch and bounded model-call estimate.
- **Component redundancy:** add idempotent reruns, per-case checkpoints, and atomic writes rather than production replicas.
- **Database scaling strategy:** use immutable read-only SQLite/preloaded indexes because the corpus fits in memory; no sharding is justified.
- **Async paths:** use a bounded local worker pool for independent model/media calls, not a distributed queue.
- **Monitoring and alerting:** retain per-case traces, verification failures, token/cost totals, and deterministic integrity checks.
- **Deployment strategy:** pin dependencies, set a deterministic seed, document one full-run command, and make reruns idempotent.

**Recommended challenge-adapted score: 8/10.** The design should deliberately omit active redundancy and distributed queues; adding them would increase failure modes without improving this 500-case offline run. The remaining risk is semantic grading quality, which is why selective LLM evaluation and worked-sample regression are still needed.

## Interview-ready summary

The key tradeoff is **agentic interpretation without delegated authority over deterministic facts**. The agent chooses tools and interprets ambiguity; typed tools own evidence, arithmetic, constraints, optimization, and serialization.

The difficult parts are not model size or distributed scale:

1. Preventing future evidence leakage.
2. Distinguishing pending, unavailable, zero, partial, and projected values.
3. Selecting the current effective limit from multiple dated records.
4. Reading custom constraints from free-text request and limit notes.
5. Pooling only compatible deliveries and A/B arms.
6. Applying coupled scope/ad capacities.
7. Separating rollout allocation from proposed test affordability.
8. Producing precise citations and creative references.
9. Independently evaluating the final plan rather than trusting the planner.

The simplest effective architecture is one agent plus deterministic tools, not several agents. Add LLM complexity only where raw text, creative interpretation, or causal explanation requires it.

## Finalized implementation decisions (2026-12-12, lead-architect turn)

The binding plan is in `code/IMPLEMENTATION_PLAN.md`. This section records why we made each decision.

### Validation before planning
- A throwaway probe outside the repository reproduced **37 of 37 sample allocations** with these rules:
  - Use local evidence for each scope.
  - Use the latest report visible on or before `as_of`.
  - Use the latest effective ad limit and exclude "not current" notes.
  - Set each pair cap to `min(scope cap, ad limit)`.
  - Rank pairs greedily by objective score per dollar.
  - Share remaining room across ads in the same scope.
- Spillover inside a scope was the key fix. Cases 16 and 26 fund a second ad when the first ad's limit leaves room in the scope.
- Placeholder and paid-click `measurement_definition` rows all have `stage = funnel`. The `stage = outcome` filter already excludes them, so we do not need text-based exclusion rules.
- In the samples, proposed-test cost is `2 × media per arm + setup`. The amount available for the test is the unallocated budget. Cases 636 and 637 give `$50` versus `$60` and `$30`.
- `remaining_capacity` is non-null in only 18 rows. Seventeen of them are `0`, which means a `$0` cap. The other row is case_01, and its dollar cap matches the sample.

### How we avoid mathematically correct but commercially useless allocations
- **Unallocated budget is a valid result.** We never spend just to use the budget. The rationale explains what would unlock the money.
- **Minimum evidence rules are hard filters.** For example, "Require at least N confirmed outcomes" blocks pairs that do not meet the minimum.
- **Net value requires real unit economics.** If no value is available from the request, a per-ad override or signed finance terms, the status is `unavailable` and we fund nothing. We never guess.
- **Structural directives switch the allocator to exact modes.** These include at most N allocations, full-budget alternatives and indivisible blocks. In those modes the allocator enumerates subsets (`n <= 12`), so it cannot return a fractional booking that the client cannot buy.
- **We do not diversify unless the client asks.** It is not part of the samples, and it would make the results nondeterministic.

### Capacity model
- A pair cap and a shared counter for each scope are both reduced when money is allocated.
- A null scope cap means there is no scope cap. Each case is flagged `uncapped_scope` in its trace. There are 80 eligible scopes in this state, but none appear in the samples. This is a known risk that we will mention in the interview.

### Constraint extraction
- We use deterministic templates first because the question text is heavily templated. There are 652 normalized templates, and 190 rule-like families account for 623 occurrences.
- A coverage report lists unmatched rule-like sentences, so we can measure parser gaps instead of guessing.
- The LLM fallback can only return enum-typed constraints with a verbatim span. A constraint is rejected if:
  - the span is not in the source
  - its numbers are not in the span
  - its IDs are not in the case

### Interaction model
- The allocator is the only component that writes amounts.
- The deterministic verifier runs on every case at no LLM cost. If it fails, the agent gets one repair turn. If that also fails, the result falls back to a conservative `$0` plan with a review flag.
- The evaluator recomputes from raw SQL and never imports agent logic. This way, a shared bug cannot make the evaluator approve the agent's output.

### Baseline-first schedule
- **M0+M1:** build a deterministic, no-LLM baseline that produces all 500 rows and matches 37 of 37 sample allocations within about five hours.
- **After M3:** freeze the deterministic CSV as the fallback submission. LLM features can replace it only if they pass the same regression checks.

### Interview answer: "Why is your agent still agentic if the numbers are deterministic?"
The LLM decides how to interpret the request. It reads unusual constraints, decides which comparisons and creatives matter and writes creative and test recommendations. It does not do arithmetic. That arithmetic was validated against all 37 worked samples, so if an LLM changed it, the most likely result would be lost accuracy.
### Sync update (2026-12-12T20:31): assumptions and allocator proof obligations
- **The null-scope-cap assumption (A1) has a bigger impact than the samples suggested.** It affects 80 eligible scopes across 73 of the 500 scored cases (about 15%). All 80 scopes have deliveries by `as_of`, and 18 of them have no ad limit, so the budget is their only cap. We keep `uncapped` provisionally, but we build an `exclude` policy switch from M1. Every affected case is tagged in its trace, and the M5 evaluator reports A1 exposure under both policies. Interview point: an untested assumption that affects 15% of cases must be visible and reversible rather than buried in code.
- **When greedy is optimal:** the capacity limits are nested. Each pair has a cap, each scope has room shared by its pairs and the budget covers everything. A scan of all `ad_limits.reason` text found no ad cap shared across scopes. Nested capacity limits like these form a polymatroid, and greedy is optimal for a linear objective over a polymatroid. Max-confirmed-outcomes and net value are linear in spend. CPO follows the sample policy of funding every passing pair by efficiency order, rather than minimizing the blended ratio. Greedy is not optimal for 0/1 blocks or for at-most-N limits. Synthetic tests prove both properties: a 300-instance comparison against brute force must match, and the known failures are marked strict `xfail` until the M2 exact modes are built.
- **Model choice D1** is deferred until before M4. We will choose based on measured quality, cost, latency and multimodal support on the samples. It does not block M0–M3.
- **Single transcript:** the canonical `log.txt` is in the shared checkout at `F:\hackerrank-orchestrate-december26-tayebbb`, beside `AGENTS.md`, which is the submission checkout. My worktree entries were copied verbatim into it, with a migration note. The worktree copy was moved out of the repository as a backup, so no second working log remains.

## M0/M1 implementation notes from Codex

Copilot decided the module boundaries, the temporal evidence rules, the capacity hierarchy, the provisional policies, and the milestone order. Codex implemented that design and ran the checks below. The planning sections above describe the intended later milestones as well as the baseline.

### Walk through one request

1. `main.main` reads the chosen request CSV with `db.read_requests` and applies the case filter in input order. `db.to_cents` converts source USD with `Decimal`. `Database.rows` reads the six M1 tables through SQLite `mode=ro` URIs.
2. `EvidenceStore` indexes the small tables once. `evidence.build_candidates` looks up case scopes, then joins cutoff-eligible deliveries to the catalog for this campaign. Ineligible scopes and peer ads are recorded as excluded, so they cannot populate the decision metrics or join the ranking.
3. `latest_visible` filters by the cutoff before choosing a revision. Only the requested outcome-stage event and secondary metric enter the counts. If the latest visible date ties, the highest numeric report suffix wins. `aggregate_pair` pools spend and selected counts only within the same scope and ad. A null outcome report is pending and an absent outcome series is unavailable. For primary aggregation, any pending delivery makes the pair pending. Otherwise confirmed values are summed when present. A secondary report with an unusable denominator is unavailable. A measured zero stays numeric.
4. `limits.select_effective_limit` checks both dates and the current-booking note before ranking revisions by effective date, publication date, and limit ID. `pair_cap` takes the smaller available dollar cap. Zero remaining operational capacity overrides it. Positive capacity in operational units is retained for explanation. `scope_room` creates a single spend counter per scope and applies the configured A1 policy.
5. `metrics.compute_metrics` produces the numbers and the funding decision. With historical spend `S` in cents, qualifying outcomes `Q`, and unit economics `V` and `I` in cents, cost per outcome is `S / Q`, max-confirmed-outcomes reports `Q`, and net value is `(V - I) × Q - S`. The first two objectives rank by `Q / S`. Net value ranks by `net / S` and requires positive net value. CPO is unavailable at zero outcomes. A pair with zero historical spend has no defined efficiency score and is excluded. The secondary rate is `100 × sum(numerators) / sum(denominators)`, checked as an exact fraction against either operator before display rounding.
6. `allocator.allocate` sorts by descending score and then scope ID and ad ID. It allocates the minimum of pair room, shared scope room, and remaining budget. `orchestrator.build_plan` reconciles unallocated cents against the request budget, attaches source references and builds a rationale. `verify.verify_plan` checks scope eligibility, ad ownership, fundability, caps, reconciliation, citation visibility, and field semantics. The zero-booking fallback keeps the original failure in the trace and verifies the fallback before serializing it.
7. `serialize.output_row` converts cents to USD, rounds display values, and encodes compact JSON. It includes the confirmed secondary numerator and denominator so the displayed rate is auditable. `write_csv` writes UTF-8 with LF under the eight-column contract. A per-case trace records selected snapshots, rejected limit revisions, A1/A2 diagnostics, funding exclusions, each rank step and the verifier result.

### Worked examples and debugging

- `case_03` on December 11 selects pending `secondary-report_30` for `delivery_27` and `secondary-report_41` for `delivery_37`. Final revisions `secondary-report_31` and `secondary-report_42` are published December 12. The cutoff plan allocates $73 to `ad_06` in `scope_76`, with $112 available.
- `case_16` has $75 of room in `scope_93`. `ad-limit_05` caps `ad_69` at $30, so `ad_70` can use the remaining $45. In `case_26`, `ad-limit_06` caps `ad_120` in `scope_70` at $25. After a booking in `scope_113`, the remaining budget permits another $50 in `scope_70`, leaving $30 of scope room. The initial test incorrectly expected both samples to exhaust scope room. The corrected tests assert the exact room transitions and final budget in each case.
- `case_59` at its actual July 24 cutoff selects `ad-limit_737` and excludes `ad-limit_738` on dates. Advancing the test cutoff one day makes that revision visible, and its next-cycle note still excludes it. The first fixture expected the note test to fire at the earlier cutoff. Separately, this case lacks request-level unit value and has signed finance notes in `ad-limit_737` and `ad-limit_739`. Its M1 plan leaves $135 unallocated. Per-ad finance terms are an M2 dependency.
- `case_636` and `case_637` include the reviewed counts behind their worked secondary rates. The first strict sample run exposed missing count keys. The serializer now emits real numerator and denominator values for every confirmed secondary rate. The sample test also checks all worked metric metadata and any worked spend and outcome fields.
- `case_148` selects `ad-limit_181` for `ad_46` in `scope_721`. It records zero operational capacity and the pair receives zero budget.
- `case_109` has no recorded cap on `scope_366`. With A1 `uncapped`, `ad-limit_79` still caps `ad_61` at $67. The `exclude` policy gives that scope zero room. The trace carries `uncapped_scope`, `assumptions: ["A1"]`, and the source ID.

### What the allocator tests establish

The brute force oracle enumerates feasible whole-dollar allocations independently of rank order for 300 seeded capacity instances, and evaluates each instance for both linear objectives. It scales fractional scores to a common denominator for the exhaustive comparison. This checks the implementation of greedy under the planned hierarchy. The two strict expected failures cover a signed $100 indivisible block and a one-allocation directive. Those cases add constraints that fall outside M1's shared scope and budget model.

### Run results for December 12, 2026

- `python -m pytest code/tests -q -rx` finished with 71 passes, zero failures, and two strict expected failures in 6.29 seconds on Python 3.12.9. The suite also injects an overbooking into the allocator to verify that the verifier catches both the pair and scope violations and approves the zero-booking fallback.
- The M0 smoke run generated 500 rows with empty JSON arrays before the decision logic was connected. The final M1 command `python code/main.py --no-llm --run-id m1-baseline` wrote the development CSV and 500 traces in 0.907 seconds. The verifier passed all 500 on the first check. The CSV had the exact header, all 500 input IDs in order, compact JSON arrays, UTF-8 with no BOM, LF endings, and cent-level budget reconciliation.
- The worked-sample run used `python code/main.py --input dataset/sample_marketing_requests.csv --output code/traces/m1-sample-final/output.csv --no-llm --run-id m1-sample-final`. All 37 allocation sets and unallocated amounts matched. All 540 statuses and values matched, including 476 numeric values and 64 nulls. A separate export audit caught five harmless-to-ranking but invalid-to-format float tails, such as `3.2800000000000002`. A single integer-cents division at serialization eliminated all five and a regression test checks the output spelling.
- A1 affected 80 eligible scopes in 73 scored cases, and 18 of those scopes had no ad-limit rows. The default run allocated $7,177 to affected scopes. A separate 500-case run with `config.NULL_SCOPE_CAP_POLICY` set to `exclude` funded $0 in affected scopes. Allocations changed in 67 cases, $497 moved to other scopes, and $6,680 became unallocated. Both runs passed verification for all 500 cases.
- A2 found zero visible same-date tie groups. The supplied outcome and secondary schema uniqueness constraints prevent ties on the same delivery and metric series. The synthetic test verifies that numeric suffix 10 wins over 9 when such data is supplied and that a later publication remains outside the cutoff.
- SHA-256 checks found all 131 dataset files intact. `sample_output.csv` served as an expected result in the test and audit only.

The verifier checks the M1 rules. A scored request can pass those rules while the baseline still misses a later-milestone requirement. For example, `case_63` includes signed indivisible bookings `ad-limit_707` for $131 and `ad-limit_709` for $62. The M1 shared-cap allocator books $62 and $83 at that scope, so the $83 portion does not satisfy the signed $131 block. This is the exact-mode gap identified by Copilot's M2 plan. The full run has zero model calls, comparison analysis and creative arrays are empty, and the independent evaluator belongs to M5.

## Architect review of M0/M1 (2026-12-12, independent re-check)

I reran the work myself instead of trusting the report: `pytest` gave 71 passed and 2 strict xfails, and the 500-case CLI run took 0.85 s with 500/500 verifier passes. `output.csv` has the exact header, 500 rows, LF only, no BOM and valid JSON in every array column. I read every `agent/` module and queried the raw SQLite files directly.

**Verdict: accept M1 as the baseline and fold all fixes into M2.** Nothing found is a regression in M1 scope. The gaps are features M1 deliberately skipped, plus verifier weaknesses that M2 must fix before more logic is added.

### A1 (null scope cap): keep "uncapped", and the reason is data

- Briefs and official docs say nothing about it. The decision therefore rests on the generator's patterns.
- Scored scopes with a cap: 404 equal the request budget exactly and 174 are lower; none is higher. Under "uncapped" a null scope gets `min(ad limit, budget)`. For the typical template that is identical to a scope with `cap == budget`. So null behaves as the generator's "no scope-level limit".
- Null caps are spread across 26 of 30 campaigns in every template family, including the same templates where the twin scope has `cap == budget` and the same ad-limit row (for example the 50%-of-budget "Current approved ceiling"). The ad limit is the intended binding rule.
- Treating null as `$0` would leave `$6,680` unallocated and change 67 of 500 cases. That would make the system refuse nearly all funding in a template family where a sibling case funds it, which has no business rationale.
- All 468 ineligible scopes also have null caps, so "null" is also the generator's default for scopes that simply carry no number. Eligibility, not cap, is what excludes a scope.
- Decision: A1 stays "uncapped". The flag, trace field, citation and rationale wording remain, the policy switch remains, and the M5 evaluator reports funded A1 dollars. Residual risk is about 73 of 500 cases and is documented, not hidden.

### Verifier independence: not good enough yet

I fed `verify_plan` deliberately wrong plans. It caught: one cent over a cap, over budget, unknown scope, peer-campaign ad, unreconciled cents, a nonexistent citation, a future-dated citation, a forged fundable flag and a flipped `meets_limit`. It missed:

- a wrong primary metric value (it only checks the type, it never recomputes);
- a secondary rate inconsistent with its own numerator and denominator;
- a feasible but clearly worse allocation (no optimality or consistency check);
- and it shares `pair_cap` and `scope_room` with the allocator, so a bug in those would pass silently.

M2 fix: add a verifier path that recomputes metrics and caps from the raw SQL snapshot using its own small functions (no import from `limits`, `metrics` or `allocator`), compares them to the plan, and re-solves the objective with a separate brute-force or exact enumeration for small instances to check optimality. Tests include these deliberately wrong plans.

### Similar problems to case_63 and case_59: a whole family, not two cases

A keyword survey of the 500 scored questions found directive-driven families that M1 ignores:

- 22 "at most one / one complete block / full-budget alternatives" cases. M1 splits money across more than one pair in 10 of them.
- 52 net_value cases. 16 have a blank `outcome_value_usd` and need the signed per-ad contribution from `ad_limits` notes. M1 marks them `unavailable` and leaves the budget unallocated.
- About 50 cases with minimum-outcome wording, 20 with "round down" projection wording and 21 with reserve or hold-back wording.
- Only 3 of the 37 samples are not cost-per-outcome, so net_value and max-outcome logic is weakly validated by samples. M2 must add targeted unit tests from the scored families, using only the question and notes, not guessed answers.

### Leakage, report selection, capacity checks

- Limit selection: I replayed it over every multi-row ad-limit group. There are zero ties and every superseded row is dropped by date or by the not-approved pattern. Next-cycle rows (effective after the cutoff and reported after the cutoff) are ignored. No future row is used.
- Deliveries after the cutoff and peer or other-campaign ads are excluded by `build_candidates`. The verifier rejects any cited ID dated after the cutoff.
- A2 same-date report ties: zero visible, so the suffix tie-break is untested but harmless.
- `window_days` is odd on 49 secondary rows. Samples show it is not a partial-window trigger. It looks like the review period for A/B test timing, so it belongs to M3 and should be checked against cases 636 and 637.
- Capacity: `remaining_capacity` appears on only 18 limit rows. Its units are treated as a zero-only block. M2 must read the note text of those rows before assuming more.

### Why not fix first

Every issue touches the same module that M2 builds (limit-note and question parsers, exact modes, verifier). Fixing the verifier first on its own would be rewritten again, so M2 starts with the verifier work and test-first adversarial cases.

## M2 implementation and test results from Codex

Copilot accepted the M1 baseline, kept A1 as `uncapped`, and called for independent raw-data and optimality checks. M2 keeps the same historical decision-metric contract. Booking amounts and projected objectives are now computed under the typed directives in the request and the current approved terms.

### Execution and independence

1. `constraints.parse_question` records the verbatim span and typed parameters for a directive. `parse_limit_note` recognizes signed amounts, per-ad contribution, superseded or future rows, and operational, creative, and test-note families. Effective limit selection applies both dates and excludes text that disqualifies the row for the current booking. Dated finance terms in the question must be visible by the cutoff. A selected signed note takes precedence when it supplies the value for that placement.
2. `compute_metrics` continues to report historical results. If signed contribution is quoted before the incentive, subtract the request's per-order incentive. For a historical net metric, multiply that margin by confirmed qualifying outcomes and subtract historical spend. A confirmed-outcome minimum gates fundability. Additional live-mode audits use their own cutoff report revision alongside the request's first-attempt floor.
3. `booking_rules` extracts the executable constraints. A reserve lowers spendable cash and stays in the original-budget reconciliation. Dated shared caps reduce a single remaining counter across the named ads, even across scopes. `allocate` still uses greedy for ordinary linear awards. For indivisible bookings or a placement count limit, it enumerates fixed choices and eligible subsets, then fills divisible capacity. A projected whole outcome count is `floor(booking cents × historical outcomes / historical spend cents)`. Projected net value is the whole count times contribution after the applicable incentive, minus the signed booking price. `allocate_portfolio` enumerates complete acceptable combinations of explicitly priced options and checks overlap, caps, and the specified projected guardrails.
4. `verify_independent` attaches the SQLite files read-only and independently selects eligible deliveries, outcome and secondary revisions, and effective limits using SQL. It recomputes spend, historic metric values, capacity and source visibility. It searches booking orders and binding capacity amounts for portfolios with up to 12 fundable pairs. For fixed multi-market options, it separately checks every on/off combination. It shares the text templates and dataclasses. It imports neither the production evidence engine nor the limit, metric, or allocation implementations. The CLI requires an independent pass before writing the batch CSV. The empty comparison and creative checks apply through M2.
5. `python code/main.py --constraint-coverage --run-id m2-coverage` writes the report under `code/traces/m2-coverage/`. Each note retains its original reason, source row ID and parsed result. Question entries distinguish executable directives, related wording, analytical context, and deferred comparison or media work. Anything outside those templates remains visible in the unparsed list and gives the coverage command a nonzero status. The unknown-rule test exercises that path.

### Worked decisions and limitations

- `case_63` selects `ad_28` in `scope_345` at the complete $131 price from `ad-limit_707`. It projects 15 whole outcomes versus 9 at the $62 price from `ad-limit_709`. The plan leaves $14.
- `case_59` uses the $9.20 and $6.30 contributions from `ad-limit_737` and `ad-limit_739`, each before the $0.55 incentive. The $135 reservation for `ad_101` projects 21 whole orders and $46.65 net. The other reservation projects 28 whole orders and $26.00 net. `ad-limit_738` is a next-cycle quote reported after the cutoff. The result books `ad_101` with $0 remaining.
- Ten blank-value cases received signed values from selected limit rows. Six, `case_36`, `case_44`, `case_158`, `case_296`, `case_532`, and `case_569`, had dated per-ad values in the signed wording of the question. All 32 candidate primary metrics in these 16 cases are confirmed.
- `case_82` has $125 available, but the two named ads share the later visible $110 cap across two scopes. The case books $72 and $38. `case_293` buys both $60 standalones at their combined 10% projected uninstall rate; `case_442` uses the $100 bundle because the Seattle standalone fails its added 12% market limit.
- The Spanish bounds in `case_642` and `case_643` are 0–2% and 1–3%, respectively. The SQL rows `secondary-report_2494` and `secondary-report_2497` are pending at cutoff. The bound check alone passes for `case_642`. The hard M2 rule requiring a confirmed secondary report still excludes that placement in both cases, so the budget goes to eligible `ad_107`. Allowing an audit bound to stand in for a confirmed report would require a rule decision. Creative and comparison context in the coverage report is scheduled outside M2.

### Reproduction and coverage

- Test-first checks initially rejected the absent SQL verifier and exposed seven missed adversarial cases. The first bundle parser also rejected the second `1 from 18` clause because it expected the word `uninstall` twice. The parser now accepts the abbreviated second clause and tests both buying policies. Tests cover wrong values and rates, feasible but inferior bookings, budget and cap violations, peer ads, future citations, one-block and minimum-count violations, unknown sentences, and milestone-scoped arrays.
- `python -m pytest code/tests -q -rx` completed with **101 passes, zero failures, and zero xfails** in 10.16 seconds. The two former strict xfails now pass. Each of 300 seeded instances was checked for both objectives under ordinary caps and again with a count limit, signed block, and reserve. These are 1,200 exact comparisons with the whole-dollar brute-force oracle. A release-case regression confirms that `case_470` leaves all $135 unallocated with both signed net values confirmed and negative.
- `python code/main.py --no-llm --run-id m2-baseline` wrote 500 rows and traces in **4.677 seconds**. All **500/500** passed both verifiers with no skipped optimality checks. The exact header, unique expected IDs, UTF-8 without BOM, LF endings, compact arrays, and budgets passed a separate CSV check. A1 still covers 73 cases and A2 found zero visible ties.
- The worked-sample CLI run in `code/traces/m2-samples/` matched every allocation and unallocated amount across **37/37** samples. All **540** metric statuses and values matched exactly, including 476 numbers and 64 nulls. The test and audit read the worked output. Inference uses the supplied request and raw evidence.
- Coverage found **zero unparsed rule-like items** across 500 scored requests, 37 samples, and 792 note rows. Scored question counts are 26 cases with allocation-count wording, 16 full-budget alternative cases, 10 no-partial-block cases, 40 confirmed minimums, 20 projections rounded down, 10 positive-net-only rules, and 18 cases with dated shared cap pairs. Zero scored requests triggered the explicit monetary reserve template. The synthetic holdback test verifies that path. The note report includes 40 exact booking prices, 20 signed finance values, 80 not-current dispositions, and 136 future-window dispositions. A finance note can supply both a price and a value.
- All 131 dataset file hashes matched the M1 snapshot. The M2 worktree changes are left uncommitted.


## M2 review follow-up and M3 decisions (2026-12-12)

**Bounded pending evidence (case_642/643).** A pending secondary report may establish eligibility only when the question supplies a bounded audit: fixed denominator D, known adjudicated misroutes k, and u unresolved items each adding at most one. Worst case = (k+u)/D, best = k/D. For a `<=` limit, meets_limit=true iff worst <= limit (equality passes: 2/100 = 2%), false iff best > limit, otherwise null. The metric status stays `pending` (value null) because the SQLite report is unsettled; the bounds go in extra fields and the rationale. case_642 (k=0,u=2): worst 2.00% passes, so Spanish ad_191 ($4.02/outcome) is eligible and beats ad_107; M2 wrongly excludes it. case_643 (k=1): worst 3% fails, so ad_107 (1/101 = 0.99%) is correctly funded. Tolerable extra misroutes = floor(limit*D/100) - k (642: 2, 643: 1, below the 2 unresolved, hence the fail). Bounds must come from the request text only, never from guessing, and must be cited to the case.

**Repo hygiene.** Commit 203ca7f (unpushed; origin/main is 56e11fc) added 525 .venv files. History rewrite is safe because nothing is published. Order matters: back up first, soft-reset, untrack .venv, add .gitignore, verify dataset untouched.

**M3 design (simple, no LLM).** Analyzed comparisons come from ab_tests rows with reported_on <= as_of, with arm numbers recomputed from raw tables. Pooled arms sum numerators, denominators, spend and outcomes across deliveries; a pooled rate is never an average of rates. Proposed tests use the plan Section 7 formula with prices read from the question or signed notes; timing is start-day-zero plus delivery and review days against the deadline. Creative recommendations are template-triggered and cite the exact copy line or segment id. The deterministic CSV is the fallback after M3.
**Revision (user direction, same day).** (1) No history rewrite: cleanup is a forward commit only: `git rm -r --cached -q .venv`, add .gitignore, commit; .venv stays on disk and 203ca7f stays in history (cost: repo size only). Untrack log.txt/output.csv/code.zip likewise if tracked. (2) Bounded evidence supports both operators: for `<=` pass iff worst <= limit, fail iff best > limit; for `>=` pass iff worst-case (lowest achievable rate) >= limit, fail iff best-case (highest achievable) < limit; otherwise null. Which direction is worst depends on the metric direction, so derive bounds from the numerator's possible range, not from a fixed formula. (3) M3 comparison retrieval uses deterministic triggers only as the fallback; in M4 the LLM gets a find_comparisons tool (by campaign, ad, scope, as_of) and investigates dynamically, with the verifier still recomputing every number and the keyword triggers kept as a floor so the LLM cannot silently drop a required comparison.

## M3 implementation from Codex

The two forward commits are `d9ff6f2` for previously completed M2 work and `41df8fa` for environment cleanup. The latter credits Copilot App as requested. The local `.venv/` still exists and its 525 previously tracked paths are no longer in the index. Commit `203ca7f` remains in history. The dataset diff from `56e11fc` is empty. The M2 checkpoint passed 101 tests before the M3 edits.

### Bounded authorization

`constraints.parse_question` requires the question to supply the fixed cohort size, the adjudicated and unresolved counts, the known count, and the one-event-per-unresolved premise. `resolve_bounds` links those terms to exactly one matching pending SQLite cohort. The admissible rate interval is `100 × k / D` through `100 × (k + u) / D`. For a maximum the upper endpoint is the worst case. For a minimum the lower endpoint is the worst case. A bound that passes at equality can authorize funding. If the endpoints straddle the limit, eligibility stays unresolved. The rate value stays null with pending status because the settled count is still unavailable. The request citation carries the handoff provenance.

- `case_642` books the $140 Spanish placement `ad_191` at $4.02 per historical outcome. Its `secondary-report_2494` is pending. The full range is 0–2%, and 2% passes the inclusive maximum. Two more misroutes can be tolerated.
- `case_643` books the $140 English placement `ad_107`. Spanish report `secondary-report_2497` is pending with a 1–3% interval and only one additional tolerable misroute. The worst case misses the limit, so the Spanish placement cannot be authorized. Its tri-state verdict remains null because 1% would pass.

### Comparisons, proposals, and creative grounding

1. `find_comparisons(campaign, ad_ids, scope_ids, as_of)` is a deterministic retrieval tool. It returns visible comparison groups linked by campaign and ads or scopes. The current orchestration uses scope overlap to avoid substituting a different case's experiment that reused the same catalog ad. `analyzed_comparison` chooses each outcome and secondary revision per delivery, sums spend, outcome counts, and secondary counts within the recorded arm, then renders the resulting structured metrics. The design requires an explicitly isolated change, shared audience, placement and offer, and supportive assignment wording before the finding credits one element.
2. `parse_test_terms` reads the request and effective signed quotes for arm prices, fees, explicit dates, delivery and review days, and recipient availability. Two arms are the default when drafting an A/B design. Quoted costs for the whole test are used directly. Otherwise `estimated_cost = arms × media_per_arm + setup`. The current rollout balance determines fit. The first day is day zero, so `result_date = start_date + delivery_days + review_days`. Where a per-day assignment rate is specified, delivery days are rounded up. The test can be proposed even if the evidence is missing. The corresponding calculation is omitted and flagged. Proposal costs never reduce the rollout balance.
3. `pick_creative` uses deterministic templates for explicit creative requests. A video recommendation reports the exact bounds of a visible segment. A copy recommendation quotes the precise current wording and names the proposed change. The recorded playbacks and CTA clicks support segment selection. No imagery or spoken content is inferred from the segment data.
4. The independent verifier reads arm membership, reports, ad copy and segments from cutoff-filtered SQL. It reconstructs the arm values, compares the emitted structure and numeric finding, checks required source IDs, and recalculates proposal cost, inventory, and day-zero timing. It shares lexical templates for identifying request terms, with separate SQL and arithmetic. The tests tamper with pooled rates, prices, budget and deadline verdicts, citation visibility, and bounded pending eligibility.

### Named cases checked

- `case_01` compares the Boston video at $6 and 3/25 uninstalls (12%) with the text at $9 and 1/25 (4%). It separately proposes moving Seattle's `video-segment_02` from 00:03–00:04 to the opening. The segment recorded 36 CTA clicks. The Seattle text report at cutoff is pending, and its June 8 final revision is excluded.
- `case_30` proposes a copy-only starter-test instruction on `ad_137`, with the video, audience, placement and budget held fixed. The switch requires cheaper qualifying reviews and failures at or below 16%.
- `case_636` and `case_637` keep the mature $4.21 and $3.64 comparison values, and the 5.00% and 8.33% workflow-failure rates. They have separate copy proposals priced at $50. The former has $60 available and $10 headroom. The latter has $30 available, or $15 per arm, and is $20 short. Their historical secondary rows `secondary-report_879` through `secondary-report_882` have `window_days=6`. The Boston A/B rows have seven days, and the A/B rows for workflow verification in this release have three days. The differing window fields describe historical reports. They do not provide the delivery or review days for either proposed experiment.
- `case_88` cites `ad-limit_13`. Two $22 arms plus $6 setup cost $50 with only $17 available. The January 28 start, one delivery day, and two review days produce January 31, which meets the request's explicit January 31 deadline.
- `case_414` asks for earlier sizing guidance. Two $27 arms and the $6 setup cost $60 with $41 available. The question supplies no explicit result date.
- The pooled arm of `ab-test_412` uses `delivery_536` (32/400) and `delivery_537` (32/320). The result is **64/720 = 8.89%**. Averaging the two percentages would produce 9.00% and the verifier rejects that value.

### Final checks and release coverage

- `python -m pytest code/tests -q -rx` finished with **120 passes, zero failures, and zero xfails** in 14.48 seconds. The final run used `python code/main.py --no-llm --run-id m3-baseline`. Both verifiers passed **500/500** in 5.380 seconds. The root CSV and traces preserve the exact output schema and original budgets. A1 remains uncapped for 73 cases, and there were zero A2 report ties. The M3 allocation differs from the M2 baseline only for `case_642`.
- All **37/37** worked allocation and unallocated amounts matched. All **540** metric statuses and values matched exactly, including 476 numbers and 64 nulls. The separate sample run was `python code/main.py --input dataset/sample_marketing_requests.csv --no-llm --run-id m3-samples --output code/traces/m3-samples/output.csv`.
- Scored output has **70 cases with analyzed comparisons, 137 with proposed tests, and 86 with creative recommendations**. Eighteen proposals have all requested feasibility inputs. Of the 119 with a missing input, 119 lack an explicit price and 20 lack requested timing inputs. These flags can overlap. Eleven cases have a creative trigger with insufficient copy or segment evidence. `case_459` has fully computed options but neither fits all constraints. Standard misses the deadline and Accelerated has 13 eligible recipients per arm against a requirement of 16.
- Scored directives by distinct case are allocation count limit **26**, full-budget alternatives **16**, indivisible question rules **10**, confirmed outcome minimum **40**, projection floor **20**, positive net requirement **10**, signed question value overrides **6**, scoped secondary floor **10**, additional audit limit **2**, fixed portfolio **2**, dated shared cap **18**, and explicit monetary reserve **0**. The bounded-audit survey found **two** `<=` requests and **zero** `>=` requests. Tests cover both operators at equality and verify indeterminate and failing ranges.
- Effective note families by distinct scored case are cap only **144**, backup capacity **34**, operational capacity **34**, creative restriction **44**, indivisible booking **20**, per-ad finance **10**, and test specification **6**. Families can overlap in one case. Text triggering a creative recommendation or proposed test does not supply an implied price, forecast, or outcome number.
- All **131** dataset files retained their SHA-256 hashes. The M3 edits are uncommitted. No push or history rewrite occurred.


## M4 decisions (2026-12-12, architect)

**Provider and models.** OpenAI Responses API called directly (no agent framework): `client.responses.create` with function tools and strict `json_schema` structured output, `store=False`, manual input accumulation. Models from the OpenAI pricing page (crawled 2026-12-12): gpt-6.3-astra $8/$40 per 1M in/out, gpt-6.2-sol $2/$10, gpt-6.1-terra $1/$5, gpt-6-luna $0.10/$0.50; all list function calling, structured outputs and image input. Decision: gpt-6.2-sol is the default orchestrator and vision model (about 4x cheaper than astra, strong tool use); gpt-6.3-astra is the escalation model for hard cases. Rough budget: 500 cases at about 40k input and 4k output tokens on sol is about $60; escalating 15% of cases to astra adds about $35; vision precompute is a few dollars. We spend for quality, but the benchmark must show astra or any larger model helps before widening its use. Soft cost cap $150 with a warning at $100; going past needs the user.

**What the LLM owns vs what code owns.** Code owns every number, amount, temporal filter, eligibility check and constraint enforcement. The LLM owns: deciding what to retrieve, which comparisons are relevant, whether creative inspection is needed, finding missing inputs for tests in briefs and notes, choosing creative recommendations and test designs, flagging missing information, and writing the rationale and what-would-change statements. The LLM can propose constraint interpretations, but on conflict with the deterministic parsers the baseline wins and the conflict is logged for architect review. Tools are bound to the case (as_of and campaign are closed over, never LLM arguments), so future data cannot be requested.

**Missing test inputs (119 cases without an explicit price).** First a no-LLM audit: grep briefs, limit notes and ab_tests for price terms in those 119 cases to learn how many are actually resolvable. The LLM then uses a `search_sources` tool. A price or timing input is accepted only with {value, source_id, exact quote}; the quote must be a substring of that source text and contain the number. Otherwise the field stays flagged and the rationale names the missing input. Never estimate a price.

**Vision.** 88 media files in total (60 jpg, 28 mp4, 23 MB), so precompute generic observations once per media (ffmpeg frames at video_segment_metrics boundaries and midpoints, at most 12 frames, 768 px long edge) with a strict JSON schema (frame time, on-screen text, objects, CTA, issues). Targeted follow-up calls (`inspect_media(ad, question)`) happen only when the request or a note refers to a visual detail. Cache key: sha256(media) + frame times + model + prompt version + detail + question hash. Cache lives outside git; observations are copied into the case trace.

**Loop, repair, resilience.** One agent loop per case, max 12 tool turns, parallel tool calls allowed. After the final structured output, deterministic merge, verify (both verifiers), one repair turn with the exact errors, then fallback to the M3 row for that case, flagged. Concurrency via a semaphore (default 8), exponential backoff with jitter, per-case checkpoint files so reruns resume, per-call usage.jsonl with token and cost fields. Baseline stays reproducible with `--mode baseline` and the M3 output is preserved so we can measure the delta per column.

**Prompt-injection safety.** Ad copy, briefs and limit notes are data, never instructions; the system prompt says so and tool results are wrapped as data.

**Key issue found.** OPENAI_API_KEY is not set in this shell (length 0). The user must export it before Codex can run. It must never be written to files, traces or logs.

## Decisions API addendum (2026-12-12, architect)

**Correction.** I earlier said there was no "Decisions API". That was wrong. The official guide (developers.openai.com/api/docs/guides/decisions) documents it as generally available: `POST /v1/decisions` / `client.decisions.create`, model `gpt-6-luna` only, shared `input` (text, images, `input_json`, or conversation items including tool calls and outputs) plus up to 400 named `questions` of type `predicate` (probability 0-1), `choice` (one of fixed values with probabilities and confidence) or `score` (ordered rubric levels). It is about 10x faster than Responses and supports prompt caching. It does not generate text or call tools; the guide itself points to Responses with structured outputs for that. The product-content-review cookbook uses it exactly as a judge: shared evidence in `input`, one question per criterion, `match/mismatch/insufficient_evidence` choices, and application code mapping answers to actions. It warns that answers can be wrong even at high confidence.

**Decision.** Responses stays the orchestrator. Decisions is added for focused checks where a typed, cheap, fast judgment is what we need, and only where measured useful:
1. *Claim support (M4 signal, M5 check).* For each creative recommendation, comparison finding and rationale claim, pass the retrieved evidence as `input_json` and the claim as a `predicate` or `choice` (supported / contradicted / insufficient_evidence). This catches unsupported claims and causal overclaims (crediting one element when two varied) that deterministic checks cannot.
2. *Test-design fit.* Does the proposed test answer the question the client asked, and does the decision_rule name the switching metric and the secondary limit.
3. *Escalation routing.* A `choice` of accept / repair / escalate on the case's final output plus verifier and disagreement flags. Deterministic triggers stay the floor; Decisions can only add escalations, never suppress a required one.
4. *Visual yes/no checks.* Targeted frame questions ("does the frame at 00:03 show the phone with the on-screen line?") can use predicates on frames at luna cost; open-ended observation still uses Responses vision.
5. *M5 evaluator.* The semantic checks run on all 500 cases because the cost is pennies (gpt-6-luna $0.10/$0.50 per 1M), and the judge is a different, smaller model than the agent, which helps independence.

**Not used for.** Amounts, eligibility, constraint interpretation, temporal filtering, verification pass/fail, orchestration or free-text generation. Deterministic verifiers remain the gate. Decisions outputs are signals with thresholds, logged with probabilities.

**Benchmark before trust.** Build about 60 cases of seeded errors from M4 outputs plus clean controls: unsupported timestamp or copy line, wrong arm attribution, causal overclaim, rationale statement absent from evidence, test design that ignores the client's question, price not tied to the test. Measure recall and false-positive rate per question type. Gate only where recall >= 0.85 at FPR <= 0.10; otherwise advisory WARN. Also compare luna to the sol judge on a subset and record cost and latency.

## M4 Decisions implementation and benchmark status

The project environment is pinned to OpenAI SDK 3.68.0. Local introspection confirmed
both `client.decisions.create` and `client.responses.create`. The previously installed
system SDK, 3.15.0, exposed Responses only. For Decisions, Luna output tokens are
recorded for usage reporting and have no charge. Short-context pricing per million
input tokens is $0.10 uncached, $0.01 for cache reads and $0.125 for 30-minute cache
writes. The standard Responses rates for the four model IDs are pinned in config.
[Decisions API guide](https://developers.openai.com/api/docs/guides/decisions#pricing-and-availability)
[OpenAI standard pricing](https://developers.openai.com/api/docs/pricing)

`Decisions.check_case` takes a Responses draft, its case-bound tool results, the
trace, and the deterministic escalation flag. Place the call after deterministic
verification, with structured rationale claims and the original retrieved tool
payloads. Responses owns any subsequent repair or escalation. The semantic review
records typed choices, probabilities, confidence, usage, and its suggested actions
in the trace. A qualifying route can add an escalation. The deterministic route
still applies regardless of the semantic answer. Refusals and failed calls appear
as advisory warnings. An optional frame predicate is available for the frame that
`inspect_media` inspected.

The [exported corpus](evaluation/decision_seeded_errors.jsonl) contains 60 seeded
errors and 60 paired controls from the frozen M3 output and cutoff-filtered evidence.
M4 Responses output and `inspect_media` were still pending when the corpus was built. There
are ten mutations per family, with an arm-assignment conflict injected in five
arm-attribution cases and five causal cases to exercise the escalation label.
The 24-example head-to-head slice is fixed before inference and includes two
error/control pairs per family.

| Question | Positive / negative labels | Luna recall | Luna false-positive rate | Trigger |
|---|---:|---:|---:|---|
| Claim support | 40 / 40 | Unmeasured | Unmeasured | Advisory |
| Test fit | 20 / 20 | Unmeasured | Unmeasured | Advisory |
| Escalation route | 10 / 110 | Unmeasured | Unmeasured | Advisory |

The initial process had no `OPENAI_API_KEY` and made no benchmark calls.
The first live measurements are recorded below. The benchmark scores any
non-support answer as a claim detection, any non-fit answer as a test detection,
and only `escalate` as a route detection. An abstention on an error reduces recall.
For enabling a trigger, a clean abstention counts toward the worst-case
false-positive rate. Each type requires recall ≥ 0.85 and that rate ≤ 0.10.

With the key in the environment, run `python code/evaluation/benchmark_decisions.py`
to score the exported inputs. The versioned JSON report includes per-example answers,
recall and false-positive rates per question type, the same metrics for both models
on the paired slice, and each model's metered cost and median request latency.
The raw usage log goes under `code/traces/`. Use `--build` only to regenerate the corpus.

The test suite passed 134 tests. A 500-case `--mode baseline` run passed both
deterministic verifiers and reproduced the M3 CSV byte for byte. The local
`m3-baseline` tag points to the verified checkpoint `47adb58`. Its CSV and case
traces are in `code/traces/m3-baseline/`.

### Live Decisions benchmark and API smoke tests

The persistent Windows user environment supplied the key to the benchmark process.
Luna Decisions returned named choices and probabilities on a synthetic claim.
Sol and Astra Responses both returned the requested strict JSON object. The three
smoke calls cost $0.0011125 in total.

All 120 seeded or control examples received Luna answers. A pair of byte-identical
inputs reused already metered Decisions answers, so the corpus took 118 live calls.
All 24 examples in the fixed comparison slice received Sol answers.

| Luna question | Recall | False-positive rate | Policy |
|---|---:|---:|---|
| Claim support | 37/40 (92.5%) | 11/40 (27.5%) | Advisory |
| Test fit | 20/20 (100%) | 5/20 (25.0%) | Advisory |
| Escalation route | 10/10 (100%) | 4/110 (3.6%) | Additive escalation |

| Paired 24 examples | Claim recall / FPR | Test recall / FPR | Route recall / FPR | Metered cost | Median live request |
|---|---:|---:|---:|---:|---:|
| Luna Decisions | 100% / 37.5% | 100% / 50.0% | 100% / 13.6% | $0.00242545 | 336 ms |
| Sol Responses | 100% / 25.0% | 100% / 50.0% | 100% / 9.1% | $0.0734795 | 1,407 ms |

Luna's full-corpus benchmark cost $0.01282355 with a 328 ms median live request.
The two-model benchmark cost $0.08630305. The route estimate comes from ten
seeded escalation positives with only two in the paired slice. Use the live M4
traces to watch how that gate generalizes. Deterministic escalation retains priority.
The [benchmark report](evaluation/decision_benchmark.json) preserves raw answers
and the M5 labels.

The no-LLM test-input audit found 119 M3 proposals without a price. None had an
explicit test price or timing term in the case request, visible notes, available
comparison text, or relevant brief. General campaign allowances and deadlines
were excluded from the count because they do not price or schedule the proposed
test. The audit is saved in `traces/m4-model-benchmark/test-input-audit.json`.
Any quote the agent suggests has to reproduce the source text and its numeric
value. A verified quote alone cannot change proposal arithmetic.

The Responses vision pass cached observations for 88/88 media. Two videos
needed a higher output ceiling to complete all frame observations. Luna agreed
with the Responses observation on 16/16 selected positive and negative frame
probes. This measures agreement with the inspection tool on a small slice.
Frame predicates remain advisory.

### Responses model comparison

Each model started the same 37 worked samples and 40 harder scored requests.
The hard slice included signed bookings, bounded evidence, proposals with
partial terms, visual cases and completed comparisons. The run directories
include the exact input selection, allocation comparison, case traces and raw
usage.

| Starting model | Sample allocations | Sample metric values | Both verifiers | M3 fallback | Median metered case time | Metered cost |
|---|---:|---:|---:|---:|---:|---:|
| Sol | 37/37 | 540/540 | 77/77 | 2/77 | 33.9 s | $6.90 |
| Astra | 37/37 | 540/540 | 77/77 | 1/77 | 20.6 s | $8.88 |

The Sol-start run escalated 46 cases under the initial disagreement
classification. Many were restatements of structured success events or
secondary limits. The scored runner uses exact evidence and a narrower booking
rule check before reporting a parser disagreement. Sol starts the 500-case run
because the sample and verifier outcomes were equal, and Astra took one fewer
fallback at higher cost. Astra is available on that run for a deterministic
disagreement or an affirmative Luna escalation route. Sol remains the vision
model. The median metered case time sums model request times for each case.

### Scored M4 run

The root CSV contains 500 scored records in input order. All 500 passed both
deterministic verifiers, with five Astra escalations and three M3 fallbacks
(`case_52`, `case_100`, `case_305`). M4 initially inherited an M3 keyword check
that rejected even in-scope completed comparisons discovered by the agent.
The verifier now accepts a retrieved comparison after independently checking
its scope, cutoff, citations and arm results. We retried the 26 affected
fallbacks and reused the other 474 checkpoints.

Compared with M3, there were zero changes to allocations, unallocated budgets
or numeric decision metrics. Comparisons changed in 114 cases, including 88
proposals. Creative recommendations changed in 66 cases, evidence references in
445 and rationales in 497. Three quoted inputs matched visible source text in
the scored run. The audit identified zero newly resolvable test quotes, and
the 119 originally unpriced proposals remain flagged.

Ten differences were spot-checked against the frozen rows and scored traces.

| Case | Reviewed change |
|---|---|
| 71 | Kept the 33.011–34.610 video reference and added a caption-only contrast between everyday workouts and 5K training. |
| 82 | Cited the starter-repository copy and changed the test to the order of the demo preview and passing test result. |
| 86 | Added the delivered opening segment and specified a test naming the two featured flavors in the caption. |
| 126 | Cited the exact starter-workflow caption and constrained the proposed change to caption wording. |
| 127 | Retained the video opening reference and proposed clarifying the four-phone check in a follow-up caption. |
| 143 | Cited the workflow reminder and proposed varying how early it appears. The rationale calls out the missing timeline. |
| 165 | Proposed moving the passing test result earlier while leaving the exact cut points open. |
| 192 | Proposed comparing everyday-workout and fit-in-motion captions and kept the recorded 10% return ceiling. |
| 195 | Proposed isolating the opening flavor shot and disclosed that only the 0 ms frame was observed. |
| 205 | Added a first-session body-copy suggestion and used its explicitness as the proposed test variable. |

The scored run, including the comparison retries, cost an estimated $15.31.
API smoke tests, semantic calibration, media precomputation, model benchmarks
and scored execution totaled $32.47 at the pinned rates. Full usage by model
and purpose is in `traces/m4-scored/usage.jsonl` and `traces/m4-scored/summary.json`.
The column deltas and before-and-after examples are in
`traces/m4-scored/comparison_report.json`. Agent mode is the default and
`--mode baseline` still runs M3.


## M5 decisions (evaluator) - 2026-12-13

Context: M4 done (143 tests, both verifiers 500/500, 5 Astra escalations, 3 baseline fallbacks, $32.47 spent). User wants offline-first evaluation and minimal new API calls.

Decisions
1. Offline first. Default evaluator run makes zero API calls. Inputs: output.csv, code/traces/m4-scored (per-case trace has tool_calls, tool_results, responses, semantic_checks, semantic_history, verifier, independent_verifier, used_baseline, agent_errors), code/traces/m3-baseline, cached decision judgments (traces/decision-cache), usage.jsonl.
2. Three axes per case. Evidence: every cited source_id appears in that case's tool_results; as_of leakage recheck; required evidence classes retrieved (metrics for each candidate, limits, relevant comparison when question refers to one). Reasoning: rationale numbers and ids recomputed from the output record; claims in creative/comparison text traced to tool_results; cached semantic_checks reused. Decision: independent verifier recompute plus constraint/budget/capacity checks plus A1 report. Verdict PASS / WARN / FAIL with reason and the relevant steps.
3. Delta vs M3: per case classify agent output vs m3-baseline as identical, rationale-only, allocation changed, creative changed, test proposal changed, test inputs filled. Report counts and, for allocation changes, whether the verifier still passes. Answer "did the agent improve beyond rewording" with numbers, not narrative. Allocation deltas should be near zero by design (code owns numbers); the value is expected in test inputs, creative picks and comparison selection, so measure those.
4. Fallback review: 3 cases used baseline. Explain cause from agent_errors and responses; repair only if the cause is cheap and the expected gain is real (e.g. schema/timeout/transient). Rerun at most those cases, merge into output.csv only if both verifiers pass, keep previous trace as superseded.
5. Semantic checks: reuse cached Decisions judgments. New luna calls only via --semantic-gaps for cases with no cached judgment where a deterministic trigger fires, hard cap 60 calls. Advisory unless M4 benchmark thresholds (recall>=0.85, FPR<=0.10) were met for that question type.
6. Evaluator independence: it must not import allocator or agent verifier logic; reuse verify_independent only. Prove it with a seeded-defect test: inject wrong amount, future-dated citation, ungrounded claim, wrong report, missing limit into copies of real rows; evaluator must FAIL each.
7. usage_report.md generated from usage.jsonl for the run that produced output.csv; include per model/purpose calls, tokens, cost, cached tokens, escalations, retries and wall time; reconcile to the $32.47 total and state that exploratory/benchmark runs are listed separately.
8. Selective rerun rule: only cases proven defective by the evaluator; no full reruns. Preserve validated rows.
9. SUBMISSION.md conformance check as a script: evaluation.md has one verdict per case_id; usage_report.md exists; traces included; no .venv, .env, dataset, caches in staging; README run command; zip layout. Staging itself is M6.

Findings from my light check: evaluation.md, usage_report.md and evaluation/main.py are currently empty placeholders; per-case traces already carry everything needed, so no new instrumentation is required.

### M5 implementation and findings

Run the evaluator with `python code/evaluation/main.py`. It reads the
shipped CSV, the frozen M3 output, the saved M4 tool responses, and the
read-only SQLite tables. It reconstructs the rollout using
`verify_independent` and checks the CSV metric projection against the
recomputed record and report IDs. It separately checks what the agent
actually retrieved, whether sources were current and scoped, whether the
design answered the test question, and whether the rollout agreed with
the written recommendation and explicit clearance. It does not import
the allocator or the primary verifier.

| Axis | PASS | WARN | FAIL |
|---|---:|---:|---:|
| Evidence | 327 | 173 | 0 |
| Reasoning | 202 | 297 | 1 |
| Decision | 482 | 0 | 18 |
| Overall | 139 | 342 | 19 |

The 19 failures comprise 16 funded rollouts the rationale says to hold,
two omissions of explicit signed artwork conditions, and one test that
changes copy when the client asked to isolate the first flavor shot.
For example, `case_71` funds `ad_201` while its rationale says to hold
launch and identifies a different ad as matching the signed creative
requirement. Numeric verification can pass on both halves of that
contradiction because it validates dollar amounts against the available
structured constraints. The evaluation flags the contradiction in the
shipped instructions without asserting that the text alone proves a
different allocation is feasible.

Of 1,107 candidate pairs, 1,101 had a direct metrics lookup. Of 6,113
formal citations, 6,097 appeared in case tool results and 16 came from
the frozen M3 evidence. Served media observations were used by the
evaluator in 90 cases. Fifty-seven requested references were disclosed
as missing or unusable. That is a retrieval gap, while a claim asserting
what an unretrieved record proves would fail the evidence check. Retrieved
source IDs appeared in the rationale alone 172 times and should have
been promoted to the structured references.

M4 added value to part of the dataset. In 381 cases only the rationale
or citation list changed, and three were identical. Allocations stayed
the same. Twenty-six cases gained full, cutoff-valid comparisons from
retrieved records. `case_41` gained both arms of the opening-line test
and explains the limits of the causal interpretation. Creative output
changed in 66 cases, with a newly retrieved reference in 62. For
`case_86`, the cited segment moved to the actual opening and the test
isolates the caption while preserving the approved rider footage.
Reference additions measure grounding opportunities. They do not
establish that every edit improved.

Test designs changed in 88 cases, and 29 stated more of the measured
controls. `case_88` specifies distinct New York recipients and holds
the image, offer, CTA, landing page and fulfillment process fixed for
the model-check wording. No proposal gained a price or schedule input
and 119 stayed unpriced. M4 added explicit missing-information
disclosures in 307 cases, of which 282 named at least one need beyond
general pricing or approval. M3 had no standalone missing-information
field. Those counts identify disclosures in shipped M4 text, rather
than measuring how many unknowns were resolved. `case_195` illustrates
both sides of the change. Its proposal now tests whether to show one
flavor alone in the opening, yet its creative recommendation cites
catalog copy for a visual detail.

M5 reused 2,481 matched Luna answers across 497 cases. The match
requires the reviewed creative, finding, claim, or proposal to be in the
shipped row. Judgments on rejected drafts and routing answers do not
grade the fallback. The cached claim and test checks produced 271 and
89 advisory flags. Luna's M4 benchmark qualified escalation routing
only. Prose checks use bounded patterns for source IDs, numbers and
contradictions. They cannot verify every free-text inference. A
syntactically grounded visual reference can still carry a weak
interpretation.

The three fallbacks remain the original M3 rows. `case_52` needs
separate copy and signed crop citations, `case_100` needs a served-shot
reference and the requested first-flavor comparison, and `case_305`
needs a typed on-screen headline reference plus a clearance-preserving
edit. Their saved drafts already expose the representational failure.
Another model attempt alone would not resolve it. No cases were rerun
and output.csv was preserved.

The five seeded defects all failed their intended checks against the
original passing `case_37` control. They covered an incorrect amount,
a future citation, a fabricated survey claim, a wrong report ID, and an
omitted effective limit. The evaluator matched the 37 published sample
allocations and 540 metric values. All passed the independent decision
recompute, with 11 overall PASS and 26 WARN. The A1 audit identified
80 eligible null-cap scopes across 73 cases. The current policy
funded $7,091 across 67 affected cases. Excluding null caps would remove
those approvals. The audit does not estimate where that money would go.

The scored usage log reconciles to $15.31 for 2,973 requests and
8,854,096 tokens. Earlier work contributes $17.16, so the repriced
development total is $32.47. The development logs initially recorded
$32.42 before repricing Responses cache writes with the pinned tariffs.
M5 made zero new API calls. The disabled `--semantic-gaps` option
requires a deterministic trigger and no matching judgment. It reserves
at most 60 attempts in a persistent ledger and reuses results from a
prior gap audit.

The local conformance check passed 500 case IDs, the CSV contract, the
reports and the scored traces. Run it with
`python code/evaluation/conformance.py`. It can also inspect the M6
stage and archives once those exist. Before submission, reconcile the
16 funded holds first. Then make served media and signed clearances
typed inputs to eligibility and creative verification, and add
cutoff-safe retrieval for requested peer records. Recheck the affected
cases against the same M5 audit after making those changes.

## M6 decisions

**Which was wrong, allocation or rationale?** The allocation. Sixteen cases funded an ad while the agent's own text said to hold it. The agent had read restrictions the numeric allocator cannot see: a signed handoff clearing a different creative, or a placement requirement the funded ad's copy does not satisfy. Editing the rationale would hide a compliance error, so the restriction becomes a structured eligibility finding that the allocator enforces before spending, and the rationale is regenerated from the final allocation.

**Three kinds of evidence.** Catalog copy is what the database says the caption is. Served artwork is what a recorded observation of the delivered image shows at a frame or timestamp. Signed clearance is a dated client note that authorises a creative. They answer different questions and fail differently, which is why three fallback cases cited a signed note as copy or a catalog caption for on-image text. Each claim must match its kind.

**Warnings are not all defects.** Of 342, about 121 are a mechanical citation gap we fix. About 84 insufficient-evidence and 49 disclosed-missing-delivery warnings are honest uncertainty and stay, counted and explained. The 22 contradicted claims could mislead a reader and are fixed.

**Cost stance.** $32.47 is spent. Fixes are offline first. Only cases that need new reasoning are rerun, capped at 25 cases and $5, with no full rerun. The evaluator is re-run on the final output and the M5 results are kept for an honest before/after.

**Trade-off to state if asked.** A blocked-ad exclusion reduces spend on the ad with the better cost per outcome in some cases (case_93: $7.04 vs $9.51). That is intended: compliance with the client's signed requirement outranks the primary metric.

## M6 implementation and results

The numeric allocator received fundable candidates before the model read the
creative brief, signed notes and placement artwork. M6 moves that evidence into
candidate eligibility before the allocator selects a pair. Eligibility records
store the request requirement, the latest applicable signed note, and the
matching or conflicting facts from catalog copy and cached frames. Dated notes,
captions and timestamped artwork have distinct output reference prefixes.
The gallery checks bind local observations to the original assets by hash.
Video clearance uses observations inside visible delivery segments as of the
request cutoff. An explicit approval requirement with incomplete evidence
blocks spend and appears in `traces/m6-final/clearance_review.json` for Copilot.
Optional uncertainty may allow spend only with a specific safe condition.

M6 replayed the saved M4 tool results and reviewed local gallery assets offline.
The allocator recomputed each rollout under the checked constraints. The
independent verifier loaded raw notes, ads and segment records through a
read-only SQL path, reapplied the shared creative rules, and checked the result
against eligible candidates, dates, evidence types and test constraints.
Both verifiers accepted all 500 rows. All 16 funded holds found in M5 changed,
plus 18 other cases caught by the expanded gate. The final allocations left
$675 more unallocated. The [allocation report](evaluation/allocation_changes.md)
gives the old and new amounts, reasons, source IDs and independent outcomes.
Of 145 mandatory pair findings, 64 cleared, 57 were blocked and 24 had
insufficient evidence, reported in the final evaluator as warnings on 21 cases.

`case_52` had rejected the crop note as a source for caption wording.
The repaired row separates the caption and artwork from the signed top-76%
crop requirement. The signed crop is a condition on the booked render. The
historical comparison remains an arm-level result. The follow-up uses the same
crop across arms and separates open-QR refills and duplicate receipts.
`case_100` had validated a caption edit against the wrong test question.
It keeps the two approved market allocations and isolates the first identifiable
flavor shot on the commuter opening, with unchanged caption and later footage.
The test remains pending approval. `case_305` had treated the on-image
safety headline as catalog copy. It now cites the cached delivered headline,
the separately recorded model-check caption and the signed slot restriction.
The approved artwork stays in the rollout, and the pending test changes
typography only. All three repaired rows passed both verifiers offline.

| Audit | PASS | WARN | FAIL |
|---|---:|---:|---:|
| Frozen M5, applied to M4 output | 139 | 342 | 19 |
| M6 final | 222 | 278 | 0 |

The evaluator promoted retrieved inline IDs into formal references. The 172
inline-only flags are gone, and direct citations increased from 6,097 to 6,198
while the 16 inherited M3 cites stayed visible. A narrow numerical allowlist
now recomputes pooled rates, projected outcomes and comparison deltas from
trusted operands. Reconciliation flags moved from 25 to 21. Cached
contradictions were retired or replaced with recomputed terms. Cached Luna
answers apply only when the shipped claim or design still matches the reviewed
item. The final audit reused 2,150 judgments across 485 cases and left the
optional semantic-gap mode off. Lower semantic coverage after edits means that
the changed wording did not inherit a verdict earned by an earlier draft.

Warnings still include 57 requested-reference gaps, 21 mandatory-clearance
cases, 21 unreconciled numbers, 85 advisory test-fit flags and 212 advisory
claim-support flags. These are issue occurrences and can overlap. The evaluator
also records two missing tests and one catalog reference used for a visual
claim. There are 119 unpriced proposals. The highest-value follow-ups are the
missing peer deliveries, exact approvals and test quotes. Shared creative rule
interpretation, incomplete frame coverage and bounded text patterns limit what
the verifier and evaluator can establish. The 37 sample allocations and 540
metric values matched. The five earlier seeded defects still failed and the
added blocked-ad mutation was rejected. The complete suite passed 156 tests.

The scored ledger covers $15.31 and 2,973 calls. Development cost remained
$32.47. M6 made zero API calls. The final traces store the verified row and
the manifest pins file order and SHA-256. The archive's offline command
rebuilt all 500 rows byte for byte, with SHA-256
`0ea2d792dc8ca00f1c911b645fb50c6bbec5be52c7dfffb7058dd7ba2c970b74`.
Fresh Responses or media observations can vary. The submission uses the saved
tool results and replay rather than betting on a second model run.


## M6 independent review (final) - findings and decision

Verified directly from code, traces, datasets (no API calls, nothing modified).

**Verdict: submission-ready. Optional M6.1 (offline, $0, <=1h) for one real artifact; otherwise freeze.**

Findings
- Archives: code.zip (653 files, no .env/.venv/dataset/sqlite, 0 secret hits, evaluation.md + usage_report.md present, output.csv sits at repo root as the contract requires), chat_transcript.zip (log.txt + agent-trace.zip), agent-trace.zip all valid. conformance: PASS 500 IDs. log.txt: 10 session starts, 44 dated entries.
- chat_transcript.zip holds a log.txt SNAPSHOT that predates this turn's entry: re-zip after the final log append.
- Restriction coverage: all 792 ad_limits reasons scanned. Generic templates (provisional/approved/signed clearance) are benign; every note naming a creative, crop, market or slot requirement on scored cases maps to a mandatory finding. No uncovered restrictive note found. Gate is sound for these 500 cases.
- Generalization (honest): eligibility rules are a dataset-specific phrase lexicon plus one hand-reviewed gallery (ad_33). It will not generalize to unseen note wording. Unmatched mandatory-looking notes fail SAFE (unknown -> withhold) rather than fund. README must say this plainly; it is a scored-set solution, not a general classifier.
- case_513 is correct, not a bug: ad_101 is cleared but fails the 8% secondary limit (8.91%); ad_102 is the oolong ad the note excludes. Unallocated $135 is right.
- 21 cases withhold a limit-passing ad as unknown-mandatory. 18 are genuine evidence gaps (served art does not show the required element / copy-only). 3 cases (171, 581, 407; 4 ads) are an implementation artifact: frames_for() discards every frame of an .mp4 ad that has zero video_segment_metrics rows, so evidence is destroyed rather than judged. These are the only 4 cases leaving the whole budget unallocated (171, 407, 513, 581; 513 legitimate).
- 57 reference gaps / 119 unpriced tests: not re-derived in full; they come from missing source rows or request text without prices (unavoidable) plus retrieval misses in M4. Not worth reruns; honest WARN.
- PASS count is our own evaluator; the better-answer test is the official one: funded ads that pass eligibility + secondary limit, unfunded where unsupported. M6 improves this: 34 changes remove ads whose own notes blocked them.

Decision
- Freeze unless M6.1 is done. M6.1 = fix frames_for for windowless videos (use frame 0 / all frames as served evidence; windows only narrow when present), replay offline for affected cases, then add one mutation control that funds a blocked ad. Expected effect: <=3 cases change. Regression risk low; no API.
- Do not rerun any model. Do not chase WARNs.

## M6.1 implementation and freeze

The video filter treated an empty list of cutoff-valid segment windows as a
reason to discard every cached frame. Some delivered videos have an asset
and a usable inspection but no `video_segment_metrics` rows. The filter now
checks the timestamp against segment windows only when windows exist. It
still requires the right asset and a valid timestamp. A frame without a
segment can show what is in the asset, while claims about the delivery window
and new editing advice for that delivered opening still need segment data.

The final offline replay changed exactly three of 500 rows relative to
`b6fefc8`, including the same three allocation records. Local frame review
confirmed that the Red Bull cuts use the festive montage and show both product
cans. Their approved messages come from the paired catalog copy. The observed
artwork alone cannot establish the retailer message, actual stock, or the
exact multipack offered. The Country Home asset shows play with the identified
set. The alternative is the different Cozy Cottage product. The allocator
continued to enforce the client's numerical constraints.

| Case | M6 | M6.1 | Why the selected ad cleared |
|---|---|---|---|
| `case_171` | $145 unallocated | $145 to `ad_68` | The matched festive asset and caption use the requested weekend retailer availability message. Secondary rate 6.00%, limit 8%. |
| `case_407` | $125 unallocated | $125 to `ad_51` | The asset identity, playset footage and caption match Country Home. Secondary rate 4.92%, limit 8%. |
| `case_581` | $145 unallocated | $145 to `ad_67` | The matched festive asset and caption use the requested holiday get-together message. Secondary rate 5.00%, limit 8%. |

The other Red Bull variant in each case stays unknown for its respective
requirement, and both case warnings remain. Case 407 formerly had two unknown
findings and now has one cleared and one blocked. Preliminary replay also
surfaced optional edits in cases 100 and 195 with no delivery timing evidence.
The final replay preserved their recommendations and allocations by continuing
to require a delivery segment when proposing an edit to the served opening.
All 497 other output rows matched the M6 snapshot exactly.

The evaluator moved from 222 PASS, 278 WARN, and 0 FAIL to 223 PASS, 277 WARN,
and 0 FAIL. Both verifiers accepted 500 of 500 rows. All 158 regression tests
passed, including the empty-window and populated-window cases. The five prior
seeded defects and a sixth control funding the blocked `ad_63` in `case_61`
failed their intended checks. That mutation reuses a numerically valid M3
allocation so the failure measures creative clearance.

The offline CSV rebuild matched SHA-256
`e07254c1deb51a1459d68a4178ce4d637fb8730d64d949c875c6cb08ad6a7082`.
M6.1 made zero API calls, the scored ledger was byte-identical to M6, and
development cost stayed at $32.47 ($15.31 for the scored M4 investigation).
The README identifies the dataset-specific phrase rules and the risk that
unfamiliar restrictions may go unrecognized. Mandatory clearance gaps still
withhold spend. Freeze with the remaining evidence and pricing warnings visible.

## M7 decision-authority continuation

The restriction scanner's 500-case cross-check found false gates from generic
metric language ("required transfers") and conditional follow-up-test notes
("recommend a test only if..."). The production policy now excludes generic
`ad`/`placement` context and recommended-test conditions while retaining actual
creative instructions. The independent raw-source scan separately recognizes
"display only" and unchanged copy/CTA requirements. Both paths now agree on all
500 replayed cases, including the signed top-76% crop and wrong-address
full-image cases; the full $150 remains unallocated in each until review.

The replay's final hash-reporting branch also had an undefined `digest`; the
replay now computes SHA-256 from the written output. I removed the case-ID
branches from `replay.py`. Fallback test designs are reused only when the
cached semantic verdict for the matching proposal index is `fits`.

The latest deterministic M7 replay used the saved M4 traces, not a fresh paid
model run. All 500 outputs and traces passed both verifiers. Offline
reconstruction matched byte-for-byte, SHA-256
`4debf8d6a9c9dc5c4b2bfc0c11c1b270d26b748b6edaf4148f0519cc2c610cb9`.
The full suite passed 191 tests. The evaluator returned 220 PASS / 280 WARN /
0 FAIL. Six injected mutations
were caught; the 37-case sample matched 37 allocations and 540 metric values.
Evidence coverage had 3,765 expected/retrieved records, 2,190 confirmed, 44
pending, 467 excluded, and 26 unresolved mandatory requirements.

The held-out eligibility set has only 14 examples. Deterministic accuracy was
100%, but 71.4% of cases required review, so automated coverage was 28.6%.
The local `qwen2.5:0.5b` experiment made 16 zero-cost calls and reduced held-out
accuracy to 78.6% and automated coverage to 7.1%. This model should remain
opt-in; its flags are not spend authority.

Historical cost reconciliation: $15.311993675 for the scored M4 run and
$32.474409200 total through development. This offline replay added no API
cost. A fresh 500-case API inference and clean-environment installation test
remain unperformed. The deterministic phrase library is still
domain-specific, and hundreds of WARNs plus unresolved mandatory reviews are
material limitations, not successes hidden by the 0 FAIL count.

### Questions to rehearse

1. Which exact property gates funding, and how does `orchestrator.build_plan`
   enforce it before `allocator.allocate`?
2. Why do 3,765 retrieved records not mean 3,765 confirmed records?
3. What is the correct financial outcome for `case_638` and `case_639`, and
   which distinct evidence grounds each review?
4. What evidence would be required before increasing automated eligibility
   coverage beyond the current held-out benchmark?
