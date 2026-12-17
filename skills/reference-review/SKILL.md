---
name: reference-review
description: Review the reference answers of MultiHiertt-style financial questions against their source tables and text, and produce `review` annotations in the format of the MultiHiertt Reviewed Subset. Works in three passes. Pass A solves each question blind, without the published answer. Pass B reveals the published answer and program and reconciles the two. Pass C consolidates the result into one reviews JSON file that a deterministic helper checks and merges into the dataset. Use when asked to review, audit, check or annotate benchmark reference answers or ground-truth labels, to find label errors or ambiguous questions, or to build a reviewed version of a dataset split. Not for solving questions in an experiment run, and not for changing the scorer.
---

# Reference review

Benchmark reference answers can be wrong, ambiguous, or arithmetically reproducible but financially meaningless. This skill reviews each reference against its source evidence. It produces one `review` object per question, in the format used by the [MultiHiertt Reviewed Subset](https://huggingface.co/datasets/dimitrisdais/multihiertt-reviewed-subset).

The agent proposes. A human makes the final decision for every record.

## Inputs

A JSON Lines dataset file with one MultiHiertt record per line. Each record has `uid`, `paragraphs`, `tables` (HTML) and `qa` (`question`, `answer`, `program`, `table_evidence`, `text_evidence`, `question_type`).

All commands run from the repository root. The helper makes no model calls.

## Working folder

Prepare the packets first. Review 10–15 questions per batch.

```powershell
.\.venv\Scripts\python.exe -B skills\reference-review\scripts\review_packets.py prepare --data data\train.jsonl --limit 15 --out review_work
```

This writes two files to the working folder:

| File | Content | Used in |
|---|---|---|
| `blind.json` | `uid`, `question`, `paragraphs`, `tables`: exactly what the solver sees | Pass A |
| `reveal.json` | Published `answer` and `program`, the evidence annotations and the question type | Pass B only |

Use `--uid` (repeatable) instead of `--limit` to select specific questions.

The passes add `pass_a.json`, `pass_a.md`, `pass_b.json` and `reviews.json` to the same folder.

## Pass A: independent solution (blind)

**Boundary.** Read only `blind.json`. Until `pass_a.json` is saved, do not open:
- `reveal.json`;
- the dataset file;
- earlier reviews;
- any external source for the published answers.

Blindness is strongest when Pass A runs in a separate session or subagent that receives only `blind.json`. In a chat assistant, attach this file and `blind.json` first. Attach `reveal.json` only after Pass A is saved.

For each question:
1. **Interpret the request.** Determine exactly which financial quantity is asked for.
2. **Select the evidence.** Find each source value and record:
   - its table, row and column (or paragraph);
   - its period, unit and scale, sign and footnotes.

   Reconstruct flattened table headers where needed. Explain why each value is the right one.
3. **Consider other readings.** Where the wording is ambiguous, note the competing interpretations.
4. **Calculate step by step.** Check the arithmetic. Check units, periods, scope, numerator and denominator, and sign. Reconcile with table totals where available.
5. **Decide the answer:**
   - If the question is underspecified, choose the most defensible reading and list the credible alternatives.
   - If the requested arithmetic is financially meaningless, say so. Separate a mechanically reproducible number from a meaningful result.
   - If the source is insufficient, say the answer cannot be determined. Do not force a number.

Safeguards:
- Do not prefer interpretations because they give tidy numbers.
- Do not use one question's context to solve another.
- Do not treat tables from different companies or reports as one consistent statement.
- Preserve every UID exactly.

Write `pass_a.json`:

```json
{
  "pass": "A",
  "records": [
    {
      "uid": "<32-character UID>",
      "interpretation": "What exactly is requested.",
      "evidence": [
        {"value": "1,036,201", "location": "Table 3, row 'Private equity/venture capital', column 2010",
         "period": "December 31, 2010", "unit": "USD thousand", "why": "Named in the question."}
      ],
      "steps": ["1. ...", "2. ..."],
      "answer": "2207.201",
      "unit": "USD million",
      "alternatives": [{"answer": "...", "unit": "...", "assumption": "..."}],
      "confidence": "high | medium | low",
      "confidence_reason": "One sentence.",
      "notes": "Ambiguity, meaningless arithmetic or missing evidence, if any."
    }
  ]
}
```

Use `"answer": null` when the answer cannot be determined. Also write `pass_a.md`, a readable report with the same content for the human reviewer. Every UID in `blind.json` must appear exactly once.

## Pass B: reconciliation with the published reference

Now read `reveal.json`. Do not change the Pass A answers. Record differences instead.

For each question:
1. **Reproduce the published program.** Check whether it gives the published answer.
2. **Compare it with Pass A.** Classify the outcome as one of:
   - `agrees`: the same number;
   - `representation_only`: the same quantity in another representation (scale, percent vs ratio, rounding);
   - `differs`.
3. **If they differ, diagnose why.** Examples:
   - the published program mixes scales or reads the wrong row, column or period;
   - the published program has the wrong sign or operation;
   - Pass A made the error;
   - the question supports both readings;
   - the published quantity is financially meaningless.

   Check Pass A as critically as the published answer.
4. **Propose a status and label change** (rules below).

Write `pass_b.json`:

```json
{
  "pass": "B",
  "records": [
    {
      "uid": "<32-character UID>",
      "published_answer": "1037372.0",
      "published_program": "add(1036201.0,1171.0)",
      "program_reproduces": true,
      "comparison": "agrees | representation_only | differs",
      "diagnosis": "Why the answers differ, citing the source.",
      "pass_a_error": false,
      "proposed_status": "verified | open | mechanical_only",
      "proposed_label_change": "unchanged | corrected | undecided",
      "notes": ""
    }
  ]
}
```

## Pass C: consolidation into the review format

Use the Pass A and Pass B findings only. Do not investigate again or produce new answers.

Write `reviews.json` with one record per reviewed UID:

```json
{
  "records": [
    {
      "uid": "7202d4c6b74b4e7dbb3c8e9e61949583",
      "review": {
        "status": "verified",
        "label_change": "corrected",
        "answer": "2207.201",
        "unit": "USD million",
        "reasoning": "Read 1,036,201 USD thousand (Table 3, 2010) and 1,171 USD million (Table 1, 2015; scale from paragraph 28). Convert to USD million and add: 1,036.201 + 1,171 = 2,207.201. The published addition treats both values as the same scale.",
        "alternatives": []
      }
    }
  ]
}
```

### Tags

| `status` | `label_change` | `answer` | Use when |
|---|---|---|---|
| `verified` | `unchanged` | the published answer | The source supports the published answer under a natural reading. Copy the published value exactly. |
| `verified` | `corrected` | the corrected answer | The source supports a different numerical answer. |
| `open` | `undecided` | `null` | Several readings remain defensible, or no unique answer can be established. At least one documented alternative is required: alternatives are the only references for open questions. |
| `mechanical_only` | `undecided` | `null` | The published arithmetic reproduces, but the quantity has no coherent financial meaning. The scorer keeps the published answer for continuity. |

`not_reviewed` (with `undecided` and a `null` answer) exists in the schema for records without an adequate review. The passes do not produce it.

### Field rules

- **`label_change: corrected`** only when the published number must change. It does not apply to an equivalent representation or a scoring-format difference. Those stay `unchanged`.
- **`answer`** is a plain numeric string: no thousands separators, currency symbols or words. Use the published answer's representation where possible. For example, a ratio stays a decimal fraction (`-0.14359`, not `-14.36`).
- **`unit`** states the unit and scale so the scorer can parse it: `USD million`, `USD thousand`, `USD billion`, `ratio`, `percent`, or another unit such as `MW` or `miles`. A short explanation may follow in parentheses, for example `ratio (-14.36%)`; the scorer ignores the parenthetical text. Use `null` when there is no unit.
- **`reasoning`** takes 2–4 sentences:
  - the source values and their locations;
  - the calculation and units;
  - where relevant, why the published answer differs.

  Leave out agent instructions, confidence essays, solver comparisons and pass metadata.
- **`alternatives`** lists only genuinely defensible readings, each with `answer`, `unit` and `assumption`. A verified answer may also have alternatives. Do not list known-wrong calculations.
- Keep every UID unchanged. Each reviewed UID appears exactly once.

## Check, human decision, merge

Validate the file:

```powershell
.\.venv\Scripts\python.exe -B skills\reference-review\scripts\review_packets.py check --data data\train.jsonl --reviews review_work\reviews.json
```

The check reports two kinds of problems:
- **Errors** (exit code 1): schema and tag-rule violations, unknown or repeated UIDs, and answers or units that the frozen scorer cannot parse.
- **Warnings**: ask for a human look. Examples are `unchanged` with a numerically different answer, or `corrected` with the same number in another representation.

Stop here. A human reviews `pass_a.md`, `pass_b.json` and `reviews.json`, edits the reviews where needed, and reruns the check.

After approval, merge the reviews into the original records:

```powershell
.\.venv\Scripts\python.exe -B skills\reference-review\scripts\review_packets.py merge --data my_split.jsonl --reviews review_work\reviews.json --out my_split.reviewed.jsonl
```

The merge adds a `review` field and leaves every original field unchanged. Records without a new review keep their existing review. Records with no review at all are an error. With `--allow-unreviewed`, they are written as `not_reviewed` instead.

## Limitations

- Blindness rests on the procedure. In one session the agent could open `reveal.json`, so the boundary holds only if the procedure is followed. Use a separate session for Pass A when it matters.
- LLM reviews can be wrong in both directions. They are proposals for human adjudication, not ground truth.
- The published `reviewed-v1` dataset was produced before this skill existed. It used the same structure (blind solving, reconciliation, consolidation, human decision) with ChatGPT, Claude and Codex. The procedure was not identical for every record. The dataset card describes it.
- `score.py` pins the hashes of the published `reviewed-v1` files. A newly reviewed dataset needs its own scoring setup; see the [handbook](../../docs/HANDBOOK.md).
