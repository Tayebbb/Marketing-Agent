# Post-interview improvements — M7

## Delivered

- Central three-state policy in `agent/policy.py`, with `CLEARED`, `BLOCKED`, and `REVIEW_REQUIRED`. `Finding.permits_spend` is the eligibility gate; `orchestrator.build_plan` removes non-cleared pairs from fundability before allocation.
- Persistent SQLite review queue in `agent/review.py` with approve, reject, and request-more-evidence actions, named reviewer identity, and trace synchronization. Human approval cannot clear a `BLOCKED` finding.
- Schema-constrained requirement extraction in `agent/requirements.py`, source-bound exact-quote validation, and an opt-in local Ollama adapter. Model results only add review flags.
- Coverage reconstruction, separate independent raw-source verification, a concurrency-safe cost ledger, deterministic eligibility benchmark, mutation controls, and trace/CSV hash manifests for byte-identical offline reconstruction.
- Removed case-ID-specific answer branches from `agent/replay.py`. Test designs from fallback drafts are reused only when their matching cached `test_fit` verdict is `fits`.
- Regression suite: **191 passed**.

## Measured results

### Eligibility benchmark

The labeled benchmark has 25 examples split by policy family (11 development, 14 held out). Deterministic policy scored 100% accuracy on both splits, with zero false clearances. Held-out review rate was 71.4%, so automated coverage was only 28.6%; this small benchmark does not establish generalization.

The `qwen2.5:0.5b` local ablation made 16 calls with no errors and $0.00 cost. It reduced accuracy from 100% to 90.9% on development and 78.6% on held out, while held-out automated coverage fell to 7.1%. It over-reviewed benign cases and is not enabled by default.

### Full offline M7 replay and evaluator

The replay used 500 saved M4 traces and made no provider calls. Both verifiers passed all 500 cases. It changed 37 allocation records versus the source M4 output; seven cases differ from the saved M6 baseline. `case_638` (crop, copy, and CTA restriction) and `case_639` (full image with the wrong store address) each leave the full $150 unallocated for human review.

The offline evaluator reports **220 PASS, 280 WARN, 0 FAIL**. All 37 sample allocations and 540/540 published metric values match. Six injected mutations were caught. Coverage rebuilt from raw sources found 3,765 expected and retrieved records, of which 2,190 were confirmed, 44 pending, 467 excluded, and 0 unavailable; 26 mandatory requirements remain unresolved. These unresolved requirements are not cleared by the overall verifier pass count.

Warnings remain for semantic claim support, requested-reference coverage, test fit, unreconciled rationale numbers, and clearance. The report also identifies 119 unpriced proposals, 57 requested-reference gaps, and 24 cases with unknown clearance. The current replay and detailed per-case results are in `traces/m7-replay-policyfix/`.

### Cost and reproducibility

The historical scored M4 run reconciles to **$15.311993675** across 2,973 calls; development through that run totals **$32.474409200**. The M7 offline replay added no API cost. Its CSV was reconstructed byte-for-byte from trace final rows, SHA-256 `4debf8d6a9c9dc5c4b2bfc0c11c1b270d26b748b6edaf4148f0519cc2c610cb9`.

The local model was also exercised on a bounded case-level integration path; it left the affected funds unallocated and both verifiers passed. A fresh 500-case paid/API inference and a clean-environment install/run were not performed.

## Remaining work and risks

- `eligibility.py` still contains domain-specific phrase rules. The benchmark is small and has high review rates; unseen negations, superseded approvals, and novel restrictions need broader family-held-out data.
- The replay and evaluator still surface hundreds of semantic or evidence WARNs. These are not treated as false positives or resolved by the 0 FAIL count.
- Served-artwork access is limited to saved inspections and validated local assets; evidence availability is not universal.
- No new paid API calls were justified by the local-model results. The historical M4 costs above are not M7 costs.
- The M7 source deliverables were pushed on `m7-decision-authority` in commit `2efa0dad18f34f29728a199e3541d170160ad263`. The generated M7 run traces remain local and are not part of that commit.

## Interview questions

1. Trace how `Finding.permits_spend` reaches `allocator.allocate`; identify the exact branch that blocks a pair.
2. Why does the raw-source verifier need its own expected-coverage reconstruction rather than trusting production evidence refs?
3. What do the 3,765 expected/retrieved and 2,190 confirmed counts each mean?
4. What evidence would justify enabling a model that raises review rate but cannot clear candidates?
5. Which remaining output warnings would you address before claiming improved generalization, and what held-out test would prove the change?
