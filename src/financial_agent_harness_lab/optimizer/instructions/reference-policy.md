# Reference quality and optimization policy (reference-policy-v1)

The category definitions follow the published dataset card and the lab's scoring rules. This file adds how each category is used when analysing and optimizing a solver. It is included in the instructions of every optimizer role.

Each Train record carries an independent source review in `record.json` under `/review`: `status`, `label_change`, `answer`, `unit`, `reasoning`, `alternatives`. The reviewed score uses the following references.

| Category (`/review`) | Meaning | Optimization policy |
|---|---|---|
| Verified, unchanged (`verified`, `unchanged`) | The original reference is supported by the source evidence. | Primary source of improvement opportunities. |
| Verified, corrected (`verified`, `corrected`) | Source review established a corrected answer; the reviewed reference replaces the published one. | Primary source of improvement opportunities, using the reviewed reference. |
| Open (`open`, `undecided`) | Independent review found ambiguity or several defensible interpretations and established no unique primary answer. Documented alternatives are accepted. | Investigate the soundness of the interpretation, the calculation and any abstention. Do not force a particular interpretation without sufficient justification. |
| Mechanical only (`mechanical_only`, `undecided`) | The published answer is arithmetically reproducible, but the resulting quantity may have no coherent financial or semantic meaning. The published answer is kept for benchmark continuity. | Analyse for potential learning, but do not optimize for agreement with the published reference. |

## Principles for all roles

- The category describes the quality of the expected answer, not whether a solver followed a correct reasoning path.
- A numerical match does not prove sound reasoning, and a mismatch does not prove a solver weakness.
- Questions with weaker references stay in scope. They can reveal generalizable weaknesses in source selection, unit handling, calculation or financial interpretation.
- Agreement with a mechanical-only reference, or one particular interpretation of an open reference, is never by itself a reason to change a solver or to prefer one candidate over another.
- The official scorer is never changed. Results are reported separately by reference category, so improvements can be judged primarily on verified references.

## Error analysis (UID analyst)

Classify each case into exactly one of:
- **Genuine reasoning or execution error:** wrong source, value, period, scope, formula, arithmetic, units or tool use against a sound reference.
- **Disagreement with a questionable reference:** the solver's answer is defensible from the source, and the reference is mechanical-only, open, or otherwise doubtful.
- **Ambiguous interpretation:** several readings are defensible. A justified abstention (UNRESOLVED with a sound reason) belongs here.
- **Correct answer through questionable reasoning:** the number matches, but the visible work is unsound, for example a coincidental match or an incoherent quantity.

Judge every run's reasoning against the source yourself, independently of the scored verdict. For a success on a mechanical-only reference, say whether the success reflects sound financial work or only reproduces the incoherent calculation.

## Synthesis

- Base improvement proposals primarily on verified references.
- A proposal motivated only by matching mechanical-only references, or by forcing one reading of an open reference, is not supported.
- Use weak-reference cases as supporting evidence only for general behaviours, such as unit consistency or explicit assumptions, and say so.
- Report how each proposal's supporting evidence splits across reference categories.

## Implementation (candidate harness editing)

- Translate a selected proposal into general guidance.
- Never encode answers, question-specific facts or instructions aimed at matching a particular reference.
- Never steer the solver towards a mechanical-only calculation.

## Evaluation and planning

- Judge candidates primarily on verified references, and report open and mechanical-only results separately.
- A gain or loss confined to open or mechanical-only questions is weak evidence.
- Prefer work with general expected benefit and low regression risk.
- Stopping when no credible improvement remains is a valid outcome.
