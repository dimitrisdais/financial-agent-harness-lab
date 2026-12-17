# Scoring

How answers are judged correct, which references count, and what the optimizer uses to decide. The scorer is [`scripts/score.py`](../scripts/score.py) with the matcher in [`scripts/numerical_match.py`](../scripts/numerical_match.py).

## Contents

1. [Principles](#1-principles)
2. [Commands](#2-commands)
3. [Reference modes](#3-reference-modes)
4. [What the optimizer counts](#4-what-the-optimizer-counts)
5. [How an answer is matched](#5-how-an-answer-is-matched)
6. [Lenient rules and their risks](#6-lenient-rules-and-their-risks)
7. [Representation clarifications](#7-representation-clarifications)
8. [Changing the scorer](#8-changing-the-scorer)

## 1. Principles

- **Deterministic and offline.** The same answers and references always give the same verdict. No model judges answers.
- **Frozen inputs.** The scorer checks the SHA-256 of `data/train.jsonl` and `data/validation.jsonl` and the review schema of every record before scoring.
- **Complete selections.** A run package needs exactly one answer per selected question. A missing or extra answer is an error, not a miss. An incomplete package is not scored.
- **One policy.** The result is written to the package's `scores.json` under the policy name `scoring-v1`, with correct counts per split for both reference modes.

## 2. Commands

```powershell
.\.venv\Scripts\python.exe -B scripts\score.py --verify-data                    # dataset checksums and schema
.\.venv\Scripts\python.exe -B scripts\score.py --run <run folder>               # score a run package
.\.venv\Scripts\python.exe -B scripts\score.py --run <run folder> --check       # verify stored scores, write nothing
.\.venv\Scripts\python.exe -B scripts\score.py --run <run folder> --details     # per-question verdicts as JSON
```

Campaign and standalone runs are scored automatically when they finish; these commands are for checking or re-scoring.

## 3. Reference modes

Every question is scored twice.

| Mode | Accepted answers |
|---|---|
| Original | The unchanged published answer (`qa.answer`). |
| Reviewed | Depends on the review status. **Verified**: the reviewed answer, with its unit, plus any documented alternatives. **Open**: the documented alternatives only. **Mechanical-only**: the published answer, kept for continuity; it is not vouched for as financially correct. |

The review statuses in the shipped dataset:

| Split | Verified (unchanged / corrected) | Open | Mechanical-only | Total |
|---|---:|---:|---:|---:|
| Train | 52 (42 / 10) | 4 | 4 | 60 |
| Validation | 54 (45 / 9) | 3 | 3 | 60 |

"Corrected" means the review found the published answer wrong and replaced it. The definitions of each status are on the [dataset card](https://huggingface.co/datasets/dimitrisdais/multihiertt-reviewed-subset).

## 4. What the optimizer counts

Promotion decisions count **verified questions only**: the 52 on Train. Open and mechanical-only questions have no reference reliable enough to optimize towards.

- **Full evaluation.** The controller takes the mean verified-correct count across all complete full Train runs of the candidate, and the same for the incumbent. The candidate is promoted if the gain is at least `min_promotion_gain`; it is rejected if the gain is zero or negative; anything between is inconclusive. Both sides need enough full runs (`min_full_runs`, `baseline_replicates`).
- **Screening evaluation.** A matched subset of questions is re-run for the candidate and the incumbent. Verified gains and losses give a net change; a net of at least `min_screening_gain` advances the candidate to full runs. The report also shows how many verified questions flipped between the fresh baseline and its historical run, as a measure of run-to-run noise.
- **Reported, not decisive.** Reviewed and original totals, and the per-status breakdown, are reported for every run but do not decide promotion.
- **Validation** never enters these decisions. It is scored separately, after the fact (see [WORKFLOW](WORKFLOW.md#13-standalone-runs-and-validation)).

The code is in [`optimizer/evaluation.py`](../src/financial_agent_harness_lab/optimizer/evaluation.py).

## 5. How an answer is matched

### Parsing

An answer must be a single number, optionally with:

- a sign, or parentheses for a negative (`(4.2)` is −4.2);
- a currency (`$`, `€`, `£`, `USD`, `EUR`, `GBP`, `CAD`, `dollars`);
- a scale word (`thousand`, `million`, `billion`, `k`, `M`, `B`);
- a unit (`%`, `percent`, ratio, `x`, MW, MWh, miles, shares, mph and a few others);
- a `Final answer:` prefix, a trailing period, a direction phrase (`decreased by 3%` is −3%), or a period qualifier (`(2018-2019)`);
- an equivalent second display in parentheses, such as `0.125 (12.5%)`. Both must agree after rounding.

Anything else is **invalid** and scores as a miss. The reason is recorded: `not_one_numeric_answer` (e.g. `5 or 6`), `missing_prediction`, `conflicting_units`, `conflicting_scales`, `conflicting_direction`, `conflicting_numeric_answers`, `unknown_or_conflicting_unit`, `invalid_period_qualifier`, `numeric_range`.

`UNRESOLVED` is an **abstention**: the solver declined to answer. It scores as a miss and is labelled `abstained`.

### Units and scale

- Units must be compatible. A currency amount cannot match a reference in MW.
- Scale is converted only when both sides state it: `$1.2 billion` matches `1200` million.
- Scale is never inferred: a bare `1200` does not match `1.2` billion.
- When the reference has no unit, the prediction's number is compared as written: `$1.2 million` does not match a bare `1200000`.

### Tolerance and rounding

Arithmetic is exact decimal; rounding is half-to-even.

| Rule | Threshold | Applies to |
|---|---|---|
| Absolute tolerance | 0.0005 | Ratios and percentages (in ratio units: 0.05 percentage points) |
| Absolute tolerance | 0.01 | Quantities, including bare numbers |
| Display rounding | up to 0.005 | Ratios, when the reference rounds to the answer's precision |
| Display rounding | up to 0.5 | Quantities of magnitude 1 or more, when the reference rounds to the answer's precision |
| Reference rounding | up to 0.05 | A more precise answer that rounds to a reference with decimals |
| Exact | — | Counts (`count`, `shares`) |

### Examples

Computed with the actual matcher. "Label" is what the per-question verdict records.

| Answer | Reference | Result | Label |
|---|---|---|---|
| `12.5%` | 12.5 percent | correct | exact |
| `12.54%` | 12.5 percent | correct | rounding |
| `12%` | 12.5 percent | correct | display_rounding |
| `13%` | 12.5 percent | miss | no_numeric_match |
| `12.6%` | 12.5 percent | miss | no_numeric_match |
| `1235` | 1234.6 | correct | display_rounding |
| `12.46` | 12.5 | miss | no_numeric_match |
| `$1.2 billion` | 1200 million | correct | explicit_unit_conversion |
| `41` | 40 count | miss | no_numeric_match |
| `decreased by 3%` | −3 percent | correct | exact |
| `5 or 6` | 5 | miss | invalid (`not_one_numeric_answer`) |
| `UNRESOLVED` | any | miss | abstained |

`12%` matches 12.5% because 12.5 rounds half-to-even to 12; `13%` does not.

## 6. Lenient rules and their risks

Some rules exist for comparability with the published benchmark. They are benchmark conventions, not rules of financial correctness.

| Rule | Example | Risk |
|---|---|---|
| A bare number may be read as a percentage (×100 or ÷100) | `12.5` matches a bare 0.125 (`percent_conversion`) | An answer off by a factor of 100 can score as correct. |
| Opposite signs match | `-4.2` matches 4.2 (`sign_ignored`) | A wrong direction (a decrease reported as an increase) can score as correct. |
| Bare decimals get the quantity tolerance | `0.13` matches a bare 0.125 (`rounding`) | A ratio without a unit is matched within 0.01, not 0.0005. |

Every correct verdict records the rules that were applied (`transformations`). Use `--details` to find the questions where one of these rules decided the score.

## 7. Representation clarifications

A run's `results.jsonl` may give, next to the raw answer, a `scoring_answer` with a `representation_note`. It is used only if the raw answer misses, it is checked by the same matcher, and the note is required. No shipped or archived run uses it; the mechanism is kept for completeness.

## 8. Changing the scorer

- Changing the matcher or the references is evaluation maintenance, done by a person. Test each change with examples that must match and examples that must not.
- The optimizer cannot change its own acceptance criteria: it may only change solver prompts and task instructions (see [ARCHITECTURE](ARCHITECTURE.md)).
- Every run package stores a snapshot of the scorer it was scored with, so a later change does not silently rewrite old results. Re-score with `--check` to see whether a change would alter them.
