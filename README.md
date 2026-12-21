# Tayeb's Marketing Decision Agent

**HackerRank Orchestrate · December 2026 · “Are the Campaigns Working?”**

This repository contains my campaign-allocation solution and the M7 decision-authority improvements. It evaluates campaign evidence as of each request's cutoff, checks creative restrictions before funding, allocates only among cleared candidates, and preserves uncertain funds for review instead of guessing.

> **Current validation:** 500 saved cases replayed offline; both verifiers passed all 500. The evaluator reports **220 PASS / 280 WARN / 0 FAIL**. The warnings and unresolved evidence gaps are real limitations, not a clean bill of health.

## What the agent does

- Reads each scored request, campaign brief, eligible scope, ad, delivery, outcome, secondary metric, limit note, comparison, and available creative evidence.
- Applies `as_of` cutoffs and settled-report semantics before treating historical results as confirmed.
- Enforces the client's primary objective, secondary limit, exact-cent budget balance, pair/scope caps, and eligibility constraints.
- Cites the evidence behind decisions and leaves funds unallocated when a mandatory restriction is unresolved.
- Evaluates completed A/B comparisons as evidence about whole arms; it does not claim an isolated creative effect unless the comparison actually isolates that variable.
- Reconstructs final CSVs from saved traces and checks both the output hash and verifier results.

## Decision flow

```mermaid
flowchart LR
    A[Request and as_of cutoff] --> B[Evidence from briefs and read-only datasets]
    B --> C[Creative and placement findings]
    L[Optional schema-constrained model extraction] -. proposes flags only .-> C
    C --> D{Central decision policy}
    D -->|CLEARED| E[Fundable candidate]
    D -->|BLOCKED| X[No spend]
    D -->|REVIEW_REQUIRED| H[Human review queue]
    H -->|Approve or reject with named reviewer| D
    E --> F[Deterministic allocator]
    F --> G[Initial verifier]
    G --> I[Independent raw-source verifier]
    I --> J[Output CSV and trace manifest]
```

### Spending authority

The model does not allocate money or clear restrictions. `Finding.permits_spend` in `code/agent/eligibility.py` is the eligibility gate, and it is true only for `CLEARED`. `orchestrator.build_plan` marks every other pair not fundable before the allocator runs. The allocator distributes the available budget only among fundable candidates.

| State | Meaning | Spending |
|---|---|---|
| `CLEARED` | Requirements are satisfied by applicable evidence | May compete for allocation |
| `BLOCKED` | Binding evidence contradicts the candidate | No spend; human approval cannot override |
| `REVIEW_REQUIRED` | Mandatory evidence is missing, conflicting, or not deterministically interpreted | No spend until reviewed |

Human decisions require a named reviewer. Approval may resolve `REVIEW_REQUIRED`, but never `BLOCKED`. In unattended runs unresolved funds remain unallocated. See [`code/DECISION_AUTHORITY.md`](code/DECISION_AUTHORITY.md).

## Evidence and safeguards

| Evidence class | What it can establish |
|---|---|
| Catalog copy | The recorded caption and CTA |
| Served artwork | What is visible in an inspected asset/frame |
| Signed clearance | Dated approval or binding placement restrictions |
| Delivery and outcome reports | Performance only when definitions, dates, and settlement status meet the request |
| Completed experiment | The reported result for its actual arms and comparison design |

The production and independent paths separately rebuild eligibility and evidence coverage from raw sources. The M7 replay found **3,765 expected/retrieved records**: 2,190 confirmed, 44 pending, 467 excluded, and 0 unavailable; 26 mandatory requirements remain unresolved. Retrieval is not the same as confirmation.

The implementation preserves exact-cent arithmetic, request cutoffs, settlement semantics, client/scope limits, uncertainty bounds, source citations, and a bounded live-agent budget. See [`problem_statement.md`](problem_statement.md) for the challenge's output contract and [`SUBMISSION.md`](SUBMISSION.md) for packaging rules.

## Reproduce and validate

Use Python 3.12 or later. From the repository root:

```powershell
python -m pip install -r code\requirements.txt
python -m pytest code\tests -q
```

### Rebuild the preserved submission

The root `output.csv` is the preserved pre-M7 submission and has intentionally not been overwritten. To reproduce it offline, provide the corresponding saved trace package:

```powershell
python code\main.py --from-traces code\traces\m6-final --output output.csv
```

### Recreate the M7 offline comparison

This replays saved M4 source traces through the current deterministic policy. It makes no paid API calls and requires the preserved trace inputs and original dataset:

```powershell
python code\main.py --repair-from-traces code\traces\m4-scored --run-id m7-replay-policyfix --output code\traces\m7-replay-policyfix\output.csv
python code\main.py --from-traces code\traces\m7-replay-policyfix --output code\traces\m7-replay-policyfix\reconstructed.csv
python code\evaluation\main.py --dataset dataset --output code\traces\m7-replay-policyfix\output.csv --traces code\traces\m7-replay-policyfix --baseline code\traces\m3-baseline\output.csv --reports code\evaluation
```

The replay generated 500 rows, both verifiers passed 500/500, and trace reconstruction matched byte-for-byte (SHA-256 `4debf8d6a9c9dc5c4b2bfc0c11c1b270d26b748b6edaf4148f0519cc2c610cb9`). The full suite passed **191 tests**. The evaluator caught all six seeded mutations, including a numerically valid allocation to a blocked ad.

The saved M7 traces are local run artifacts and are **not included in Git**. Preserve or package the required inputs separately if reproducing the M7 run. The current report files are [`code/evaluation/evaluation.md`](code/evaluation/evaluation.md), [`code/evaluation/allocation_changes.md`](code/evaluation/allocation_changes.md), and [`code/evaluation/usage_report.md`](code/evaluation/usage_report.md).

## Results and limitations

### Eligibility benchmark

The labeled benchmark has 25 examples: 11 development and 14 held out. Its small size does not establish generalization.

| Method | Dev accuracy | Held-out accuracy | Held-out review rate | Held-out automated coverage |
|---|---:|---:|---:|---:|
| Deterministic policy | 100% | 100% | 71.4% | 28.6% |
| Deterministic + local Qwen2.5 0.5B flags | 90.9% | 78.6% | 92.9% | 7.1% |

Both approaches had zero false clearances on these fixtures. The model over-reviewed benign cases and reduced accuracy and coverage, so it remains optional and does not have clearance authority.

### Cost and reproducibility

- Historical scored M4 run: **$15.311993675**, 2,973 model calls.
- Recorded development total through that run: **$32.474409200**.
- M7 offline replay: **0 additional paid API calls**.
- No fresh 500-case API inference or clean-environment installation test was performed.
- Live Responses, vision observations, and model-generated interpretations can vary. Saved traces and manifests provide byte-accurate replay for the evidence already collected.

### Known limitations

- The deterministic eligibility rules still include domain-specific wording; novel restrictions can go unrecognized. Unmatched mandatory-looking evidence should fail closed, but the phrase policy is not a general semantic classifier.
- The eligibility benchmark is small, and a high held-out review rate limits automated coverage.
- The M7 evaluator reports 280 WARNs, including semantic grounding, requested-reference, test-fit, and clearance gaps. Twenty-six mandatory findings remain unresolved and do not authorize spend.
- Served-artwork evidence depends on preserved inspections or validated local media; it is not available for every candidate.
- The M7 results are an offline replay of preserved M4 evidence, not a new full API run.

## Optional local model experiment

The bounded local adapter uses Ollama and `qwen2.5:0.5b`. Install Ollama, download the model, and make its local service available before running:

```powershell
ollama pull qwen2.5:0.5b
python code\main.py --local-requirements --ollama-model qwen2.5:0.5b --cases case_516 --output selected.csv
```

The command is opt-in. Model output can only add a review flag; it cannot clear a restriction, assign budget, or override policy. The 16-call benchmark cost $0.00 locally and did not outperform the deterministic baseline.

The human-review queue is available with `python code\main.py review --help`; its SQLite path can be configured with `REVIEW_DB`.

## Repository map

| Path | Contents |
|---|---|
| `code/agent/policy.py` | Three-state decision policy |
| `code/agent/eligibility.py` | Evidence-backed eligibility findings and spend gate |
| `code/agent/orchestrator.py` | Evidence retrieval, eligibility enforcement, allocation, and trace creation |
| `code/agent/allocator.py` | Deterministic constrained budget allocation |
| `code/agent/verify.py` | Primary allocation verifier |
| `code/agent/verify_independent.py` | Independent raw-source and allocation checks |
| `code/agent/review.py` | Persistent human-review queue |
| `code/agent/requirements.py` | Schema-constrained, source-quoted requirement proposals |
| `code/agent/llm/ledger.py` | Concurrency-safe model cost accounting |
| `code/evaluation/` | Offline evaluator, mutation controls, benchmarks, and reports |
| `code/tests/` | Regression and policy tests |
| `code/DECISION_AUTHORITY.md` | Detailed spend-authority explanation and M7 findings |
| `code/POST_INTERVIEW_IMPROVEMENTS.md` | M7 results, risks, and follow-up opportunities |
| `code/interview_prep.md` | Worked examples and implementation interview questions |

For official challenge and upload instructions, use the [December Orchestrate challenge page](https://www.hackerrank.com/contests/hackerrank-orchestrate-december26/challenges/are-the-campaigns-working) and [`SUBMISSION.md`](SUBMISSION.md).
