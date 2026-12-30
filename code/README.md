# Campaign allocation solution

The preserved submission contains 500 campaign requests. The M7 decision
policy evaluates creative eligibility before allocation: only `CLEARED`
pairs can receive funds; `BLOCKED` and unresolved `REVIEW_REQUIRED` pairs
receive zero. Eligible alternatives compete under the client's objective,
settled outcomes, secondary limit, and applicable pair and scope caps.
Remaining balances stay unallocated.

## Reproduce the submitted CSV offline

Use Python 3.12 or later. The preserved submission CSV can be rebuilt from
the packaged M6.1 traces:

```text
python main.py --from-traces traces/m6-final --output output.csv
```

From the repository root, use `python code/main.py --from-traces code/traces/m6-final --output output.csv`.
This reproduces the preserved submission, not the later M7 comparison run.
The replay needs neither an API key nor a dataset. It checks the manifest,
trace identity, both saved verifier results, and the final CSV hash. It
preserves the request order, JSON encoding, and LF line endings.

## Run the evaluator

Place the original kickoff `dataset/` beside the extracted solution
directory. The package includes the frozen M3 reference rows and saved sample
traces for evaluation.

```text
python evaluation/main.py --dataset ../dataset --output output.csv --traces traces/m6-final --baseline traces/m3-baseline/reference.csv
python evaluation/conformance.py --input ../dataset/marketing_requests.csv --output output.csv --traces traces/m6-final
```

The evaluator reruns independent read-only SQL checks, compares the shipped
metric projection with the traced sources, checks creative and test grounding,
and reuses semantic judgments only when the reviewed material matches what
shipped. It writes one verdict per case, a usage report, and an offline
mutation check using copies of a real row. Confirmed missing data, advisory
semantic concerns, and approval gaps can produce warnings. Leave
`--semantic-gaps` off for offline use.

## Run selected cases

The M7 offline comparison used the preserved M4 source traces and made no new
provider calls. To repeat it, retain the M4 traces and the input dataset:

```text
python code/main.py --repair-from-traces code/traces/m4-scored --run-id m7-replay-policyfix --output code/traces/m7-replay-policyfix/output.csv
python code/main.py --from-traces code/traces/m7-replay-policyfix --output code/traces/m7-replay-policyfix/reconstructed.csv
python code/evaluation/main.py --dataset dataset --output code/traces/m7-replay-policyfix/output.csv --traces code/traces/m7-replay-policyfix --baseline code/traces/m3-baseline/output.csv --reports code/evaluation
```

The M7 replay passed both verifiers for 500/500 cases and reconstructed
byte-for-byte. The evaluator reports 220 PASS, 280 WARN, and 0 FAIL. Twenty-six
mandatory evidence findings remain unresolved and therefore do not authorize
spend. See `DECISION_AUTHORITY.md`, `evaluation/evaluation.md`, and
`evaluation/allocation_changes.md` for evidence, allocation changes, and
remaining limitations. Generated M7 traces are local run artifacts and are
not part of the pushed source commit.

For a new live investigation, install `requirements.txt`, set
`OPENAI_API_KEY` in the environment, and ensure `ffmpeg` is on PATH for
visual checks. Place the supplied dataset beside the extracted archive.

```text
python -m pip install -r requirements.txt
python main.py --mode agent --cases case_71 --budget-usd 5 --output selected.csv
```

Live mode accepts up to 25 selected cases. Sol retrieves case-local evidence
and drafts findings, with Astra available for escalation. The final
allocation comes from the deterministic allocator after eligibility review.
For legacy M3 reproduction, use `--mode baseline`. Live responses,
observations and token charges can vary. The submitted result was rebuilt
from preserved evidence. M6, M6.1 and the M7 offline replay used zero
additional paid API calls. The scored M4 run cost $15.311993675; cumulative
development cost through that run was $32.474409200. M7 did not perform a
fresh 500-case API inference.

The opt-in local requirement experiment uses Ollama and
`qwen2.5:0.5b`:

```text
python main.py --local-requirements --ollama-model qwen2.5:0.5b --cases case_516 --output selected.csv
```

The 25-example benchmark found lower held-out accuracy and automated coverage
with local model flags than with deterministic policy. Keep it opt-in and do
not treat model output as clearance or spend authority.

## How evidence is used

Catalog copy, served artwork observations, and dated signed clearance have
distinct citation types. The latest applicable note controls. With segment
records, only cached frames inside the cutoff-valid delivery windows qualify
for review. Without segment records, cached frames are still inspectable as
evidence of the asset's content. They cannot establish when that content was
delivered, or establish clearance without the applicable client's evidence.
Opening-edit recommendations tied to delivery still require a segment record.
The eligibility lexicon is specific to the scored dataset. It matches known
phrases in briefs and signed notes, plus a manually reviewed gallery. It can
miss unfamiliar wording and details outside the sampled frames. Recognized
mandatory requirements with insufficient evidence withhold spend, while an
unfamiliar restriction may go unrecognized entirely. Review the rules and
evidence before applying the allocator to a new campaign dataset.
The independent verifier reloads case data from SQLite, reapplies the
creative rules, and checks allocation, comparisons, and proposal arithmetic.
Completed comparisons use cutoff-safe arm records. Findings distinguish
whole-arm observations from isolated creative changes. Test proposals
preserve the requested variable, call out missing quotes, and never draw
from the rollout balance.

See [evaluation.md](evaluation/evaluation.md) for verdicts,
[usage_report.md](evaluation/usage_report.md) for paid usage, and
[allocation_changes.md](evaluation/allocation_changes.md) for the allocation
comparisons and independent verifier results.

## Browse a run

An optional read-only web view of the saved M7 traces lives in `../frontend`. It uses `server.py` and the packages in `requirements-ui.txt`, and it is not needed to reproduce or evaluate the submission. See [the frontend README](../frontend/README.md).
