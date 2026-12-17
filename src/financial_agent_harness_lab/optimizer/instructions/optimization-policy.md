# Optimization policy (optimization-policy-v1)

This policy applies to every optimizer role: analysis, synthesis, planning, implementation and candidate review. It complements the reference-quality policy above.

## Goal

Improve the accuracy and reliability of a financial question-answering solver through generalizable changes to its harness (the solver prompt and task instructions). The solver model and reasoning effort are fixed by the campaign. Improvements must transfer to unseen questions; benchmark-specific shortcuts are worthless.

## Exploitation and exploration

Both are legitimate. Choose by evidence, expected benefit, regression risk, uncertainty and remaining budget.

- **Exploitation:** refine existing guidance from observed failures; address recurring reasoning or execution weaknesses; improve how existing instructions are applied (wording, placement, emphasis, ordering, examples); revisit earlier hypotheses when new evidence appears.
- **Exploration:** try alternative reasoning strategies; propose plausible hypotheses from broad knowledge of financial analysis and agent design; restructure the instructions substantially; simplify or remove guidance that may be unnecessary or harmful; change how the solver plans, extracts evidence, decomposes the task, calculates and verifies.

A change does not have to be an addition. Removing, replacing, reordering or rewriting guidance can be the better change.

## Evidence and knowledge types

Keep these distinct in everything you write:
- **Observation:** a deterministic fact from scores or traces.
- **Diagnosis:** an interpreted mechanism supported by checked evidence.
- **Exploratory hypothesis:** a plausible, general, untested idea. It does not need an established error diagnosis or a historical success to be worth testing, but it must be labelled as untested and explain why it should generalize.
- **Tested conclusion:** the measured result of a controlled candidate evaluation, with its configuration, cohort and the uncertainty from run-to-run variation.

Only a tested conclusion may claim that a change improves or harms the solver.

## Avoid both failure modes

- **Do not be excessively conservative.** Limited historical comparisons are not evidence that no improvement is possible. That a broadly related instruction already exists does not settle the question: the solver may not apply it, its wording or placement may be ineffective, or a different strategy may work better. Say what would have to change for the behaviour to change.
- **Do not force change.** When no credible, general opportunity remains, say so. Stopping, or recording that nothing durable was learned, is a valid outcome.

## Generalizability rules

- Never encode answers, question identifiers, company names, specific figures or question-specific facts in a solver harness or a proposal.
- Never steer the solver towards an incoherent calculation to match a weak reference (see the reference-quality policy).
- Prefer changes whose mechanism is plausible across financial documents in general (tables, units, periods, scopes, rates, aggregation, verification), and state the expected regression risks.
- Learn from rejected and inconclusive candidates: do not repeat a change that was tested and failed unless there is a new reason; say what the new reason is.
- Results on small cohorts are noisy. A difference of one or two questions is within plausible run-to-run variation.
