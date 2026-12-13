# Campaign allocation solution

The submitted run contains 500 campaign requests. The allocator uses settled
outcomes, the client's secondary limit, and the applicable pair and scope
caps. M6 evaluates creative eligibility before committing spend. A pair with
a blocking condition or unverified mandatory clearance receives zero.
Eligible alternatives compete under the same objective and constraints.
Any remaining balance stays unallocated.

## Reproduce the submitted CSV offline

Use Python 3.12 or later. From the extracted solution archive, run:

```text
python main.py --from-traces traces/m6-final --output output.csv
```

From the repository root, use `python code/main.py --from-traces code/traces/m6-final --output output.csv`.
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

The repository retains the original M4 traces and checkpoints for a
deterministic eligibility replay. This does not call a model:

```text
python code/main.py --repair-from-traces code/traces/m4-scored --run-id m6-recheck --output code/traces/m6-recheck.csv
```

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
from preserved evidence. M6 and M6.1 used zero additional API calls.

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
