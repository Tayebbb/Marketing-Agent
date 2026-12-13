# Usage and cost

## Scored M4 run

| Provider | Model | Purpose | Calls | Input | Output | Cached input | Cache writes | Reasoning | Cost |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| OpenAI | gpt-6-luna | decision | 581 | 2,442,697 | 0 | 31,955 | 1,690,537 | 0 | $0.2837 |
| OpenAI | gpt-6.2-sol | orchestration | 1,978 | 4,933,486 | 488,390 | 2,062,916 | 1,717,034 | 28,954 | $11.6898 |
| OpenAI | gpt-6.2-sol | repair | 186 | 569,104 | 58,965 | 243,352 | 215,721 | 3,975 | $1.3733 |
| OpenAI | gpt-6.2-sol | vision_generic | 21 | 26,898 | 11,527 | 0 | 22,776 | 0 | $0.1805 |
| OpenAI | gpt-6.2-sol | vision_targeted | 189 | 189,091 | 80,853 | 0 | 127,886 | 3,572 | $1.2507 |
| OpenAI | gpt-6.3-astra | repair | 18 | 47,232 | 5,853 | 15,993 | 21,800 | 28 | $0.5340 |

| Model | Calls | Input | Output | Total tokens | Cost |
|---|---:|---:|---:|---:|---:|
| gpt-6-luna | 581 | 2,442,697 | 0 | 2,442,697 | $0.2837 |
| gpt-6.2-sol | 2,374 | 5,718,579 | 639,735 | 6,358,314 | $14.4943 |
| gpt-6.3-astra | 18 | 47,232 | 5,853 | 53,085 | $0.5340 |
| All models | 2,973 | 8,208,508 | 645,588 | 8,854,096 | $15.3120 |

- 500 scored requests. Mean 17,708.2 tokens and $0.03062 per scored request.
- 5 escalations, 3 fallbacks, 0 transport retries, 0 failed calls and 0 response-cache hits.
- 24 final case traces report an agent error or repair. The scored ledger includes the original 500 cases and the 26 targeted comparison rechecks.
- Median provider request latency 1,945 ms. Scored ledger creation-to-last-write interval 8.74 minutes. The ledger interval includes pauses and does not measure active compute time.
- Token-rate estimate $15.311993675. Recorded scored charges $15.311993675. Absolute difference $0.000000000. Cached input is a subset of input. Reasoning is a subset of output.

## Development reconciliation

| Run | Calls | Repriced cost | Ledger estimate |
|---|---:|---:|---:|
| decision-benchmark-20261212T171328160095Z | 142 | $0.086303 | $0.079572 |
| m4-agent-smoke | 58 | $0.687934 | $0.639790 |
| m4-api-smoke | 3 | $0.001112 | $0.001112 |
| m4-benchmark-astra | 477 | $8.881891 | $8.881891 |
| m4-benchmark-sol | 713 | $6.898374 | $6.898374 |
| m4-media-benchmark | 100 | $0.606801 | $0.606801 |
| m6-final | 2,973 | $15.311994 | $15.311994 |
| All M4 development, including scored | 4,466 | $32.474409 | $32.419534 |

The scored run was $15.31. Other M4 work was $17.16. The accumulated cost was $32.47. Earlier smoke and judge rows used the general input rate for some Responses cache writes. Repricing the recorded token categories reconciles the difference without modifying the raw logs.

## M6.1 final output

M6.1 reconstructed the final plan offline from the preserved m4-scored traces. It made 0 additional API calls and spent $0.00. The paid ledger above belongs to the archived investigation and is included once.
Cumulative development spend through M6.1 was $32.47.
