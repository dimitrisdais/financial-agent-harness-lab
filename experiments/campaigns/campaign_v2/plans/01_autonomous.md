---
experiment_id: 01_autonomous
mode: autonomous
campaign: campaign_v2
baseline: s1-luna-high
dataset: reviewed-v1
split: train
objective: "Improve the accuracy and reliability of financial reasoning through generalizable harness improvements, starting from S1 Luna High and learning from previous campaigns. Verified Train references are the primary evaluation signal."
approach: "Full Train evaluation of every new candidate, with repeated evaluations before promotion. Balance exploitation of previous findings with exploration of broader harness improvements."
research_direction: "Prefer generalizable changes that improve the overall solving process rather than conditional rules addressing individual observed failures. Consider substantial restructuring, simplification and removal of instructions, as well as additions. Build on previous campaign findings where supported by evidence, explore alternative approaches, and use experimental outcomes to determine subsequent research directions."
allowed_changes:
  harness_prompt: true
  task_instructions: true
  model_configuration: false
  solver_orchestration: false
  tools: false
solver:
  model: gpt-6-luna
  effort: high
  concurrency: 8
agent:
  model: gpt-6-sol
  effort: high
  timeout_seconds: 1800
  concurrency: 4
memory:
  read: true
  write: true
budget:
  max_iterations: 16
  max_agent_calls: 160
  max_solver_tasks: 1200
  max_full_evaluations: 18
  patience: 7
evaluation:
  mode: full
  min_full_runs: 2
  baseline_replicates: 2
  screening_controls: 10
  max_screening_targets: 20
  min_screening_gain: 2
  min_promotion_gain: 2
  sample_seed: 20261212
  max_review_questions: 8
  implementation_attempts: 2
investigation:
  max_questions: 8
  max_proposals: 3
  max_successes: 3
  max_controls: 2
---

# Second autonomous campaign: S1 Luna High, full evaluation, informed by campaign_v1

## 1. Objective

Improve the accuracy and reliability of the financial
reasoning solver through autonomous harness optimization.

The campaign should build on previous research while
remaining open to substantially different approaches.

The goal is not simply to repair individual incorrect
answers, but to discover generalizable improvements to
the solver's behaviour across the full dataset.

The optimizer is responsible for determining which
research directions, hypotheses and experiments are
worth pursuing.

## 2. Starting point

The campaign starts from S1 Luna High: a byte-identical
copy of its historical run package and its exact prompt
and task instructions.

Historical Train performance:

- Reviewed score: 46/60.
- Verified score: 44/52.

The campaign's own semantic memory and experiment history
start empty.

Before any planner action, the controller makes two fresh
full Train runs of S1.

These establish the initial incumbent performance and
provide evidence of run-to-run variability.

These fresh baseline evaluations, not the historical S1
result above, are the basis for the initial promotion
comparisons, together with any later compatible incumbent
evaluations.

The historical S1 package remains in the run catalog as
a reference point but is excluded from promotion means.

When a candidate is promoted, it becomes the incumbent:
subsequent promotion comparisons use its full Train runs,
not S1's.

## 3. Previous campaign knowledge

The campaign has read-only access to:

past_campaigns/campaign_v1/

This contains:

- Previous semantic memory and lessons.
- Experiments and evaluation decisions.
- Strategy descriptions.
- Exact harness prompts and task instructions for S1
  and candidates C1-C5.

The planner and implementer may use this information to
inform new research decisions.

Previous strategies may be directly reproduced, adapted,
combined or used as inspiration where justified.

Any such strategy must be registered and evaluated within
the current campaign before it can become an incumbent.

Previous campaign results provide historical context,
not new experimental evidence. Previous runs and lessons
cannot be cited as evidence for the current campaign's
semantic memory.

The campaign must generate and maintain its own evidence,
experimental conclusions and lessons.

No other campaigns, held-out results or companion
results are accessible.

### Additional Train evidence from campaign_v1

The previous campaign's memory predates its final
standalone Train evaluations.

The following results provide additional historical
context:

- Two full Train runs of S1 scored 46/60 and 46/60
  reviewed-correct, with a mean verified score of
  43.5/52.
- Two full Train runs of C1 ("derive projected rates
  from comparable amounts") scored 48/60 and 48/60
  reviewed-correct, with a mean verified score of
  45.5/52.
- C1's mean verified gain of +2 met the previous
  campaign's promotion threshold retrospectively.
- The original campaign decision remains unchanged:
  C1 was inconclusive and S1 remained the recorded
  incumbent.

These results suggest a modest benefit from C1's approach,
but the limited number of repetitions does not establish
a statistically reliable improvement.

The optimizer may build on this evidence, reproduce the
strategy or pursue alternative directions.

It is not required to reproduce C1 before exploring
other approaches.

Previous screening evaluations also demonstrated
run-to-run variability: fresh S1 runs on the same
18 verified screening questions scored between 10 and 13.

Small observed gains should therefore be interpreted
with appropriate caution.

## 4. Evaluation methodology

### Full dataset evaluation

Every new candidate is evaluated on all 60 Train
questions by default.

The purpose is to measure improvements and regressions
across the entire dataset rather than only on a selected
subset of previous failures and controls.

Completed, compatible incumbent evaluations are reused
for comparisons.

A fresh incumbent evaluation is not required for every
candidate.

The planner may request additional incumbent evaluations
when needed to assess stability.

### Candidate replication

After the first full evaluation:

- Any candidate whose first full evaluation shows a
  positive mean verified gain over the incumbent receives
  one additional full evaluation automatically, subject
  to the remaining budget.
- Candidates with borderline results, including zero or
  slightly negative gains, may be re-evaluated when
  justified by the experimental evidence.
- Candidates with substantial negative gains may be
  rejected without further evaluation, unless there
  is a credible reason to investigate or replicate them.

A single non-positive result does not necessarily
establish that a hypothesis is unsuccessful.

The planner should consider per-question gains, losses,
observed instability, the nature of the modification
and its potential research value.

Further repetitions beyond the initial replication
are subject to planner judgment and available budget.

### Promotion

Promotion requires:

- At least two compatible full Train evaluations of
  the candidate.
- At least two compatible full Train evaluations of
  the current incumbent.
- A mean verified-correct gain of at least +2 questions
  relative to the incumbent.

The promotion requirements are enforced by the controller.

The promotion threshold is an operational decision
criterion, not a statistical significance test.

If the replication requirement cannot be satisfied,
the candidate cannot be promoted. Its results remain
available as incomplete or inconclusive evidence.

### Additional evaluations

The planner may use evaluate with scope full to:

- Replicate a promising candidate.
- Reconsider an inconclusive candidate.
- Assess incumbent stability.
- Obtain additional evidence when previous results
  are difficult to interpret.

Screening remains available as an explicitly selected
alternative, but it is not the default evaluation
method for new candidates.

Subset evaluations cannot independently justify promotion.

### Reference policy

Verified references are the primary evaluation and
promotion signal.

Overall reviewed scores are also recorded and reported:
each decision records every full run's verified and
reviewed scores and both means.

Open and mechanical-only references must not be used
as promotion signals or motivate changes intended
solely to reproduce questionable reference answers.

Preserve the existing reference policy and frozen scorer.

## 5. Research approach

### Generalizable improvements

Prefer changes that can improve the overall solving
process rather than conditional rules addressing
individual observed errors.

Consider the broader implications of each modification
and its potential effect on both previously correct and
incorrect questions.

When proposing a hypothesis, explain:

- What weakness or opportunity it addresses.
- Why the proposed change may improve performance.
- Its expected scope of applicability.
- Potential regressions or unintended consequences.
- What evidence would support or contradict it.

A hypothesis does not need to originate from an observed
failure if there is a credible general rationale for
exploring it.

### Exploration and exploitation

Balance two complementary research approaches:

Exploitation:
- Build on established findings.
- Improve promising previous strategies.
- Combine compatible ideas where justified.
- Address understood weaknesses and regressions.

Exploration:
- Investigate alternative solving approaches.
- Reconsider existing assumptions and instructions.
- Explore substantial changes to the structure or
  behaviour of the harness.
- Consider approaches not previously evaluated.

Aim for at least one-third of candidate experiments to
explore meaningfully different approaches.

This is research guidance, not a mandatory quota.

After two unsuccessful candidates addressing the same
theme, prefer exploring a different direction unless
new evidence justifies continuing.

Do not repeatedly pursue a hypothesis simply because
it produced a small local gain.

### Modification flexibility

Adding instructions is only one possible intervention.

The optimizer may:

- Add guidance.
- Remove unnecessary guidance.
- Simplify existing instructions.
- Reorganize or restructure instructions.
- Replace existing instructions.
- Combine compatible approaches.
- Reproduce a previous strategy when justified.

Prefer coherent and effective harness designs over
the accumulation of increasingly specific rules.

No particular solution or sequence of experiments is
prescribed.

## 6. Learning and research decisions

Use each experimental result to inform the next
research decision.

Investigate when the causes of successes, failures or
regressions are unclear.

Re-evaluate when additional evidence may resolve an
important uncertainty.

Explore alternative approaches when existing directions
show diminishing returns.

Treat unsuccessful and inconclusive experiments as
potentially valuable research outcomes.

Maintain semantic memory containing concise,
evidence-supported lessons that distinguish:

- Observations.
- Diagnoses.
- Untested hypotheses.
- Tested conclusions.

Revise previous lessons when new evidence contradicts
or qualifies them.

Avoid treating historical findings or previous memory
entries as independent confirmation of new hypotheses.

The optimizer may stop when no credible research
opportunity remains or when the available budget
cannot support a worthwhile experiment.

## 7. Contract and scope

Preserve the existing solver input/output contract.

The solver:

- Reads task.json using the approved Python executable.
- Returns the required JSON structure containing
  answer and brief_work.
- Uses UNRESOLVED when it cannot answer reliably.
- Returns the numerical answer in the representation
  expected by the task and existing answer contract.
- Places calculation explanations in brief_work
  rather than the answer field.

Do not introduce answer-field wording, unnecessary
units or scale descriptions that violate the existing
contract.

Correct numerical representation, magnitude, sign
and scale must still be preserved.

Only the harness prompt and task instructions may
be changed.

The following remain outside the scope of this campaign:

- New tools.
- Solver orchestration changes.
- Additional solver or verifier agents.
- Self-consistency mechanisms.
- Model configuration changes.
- Scorer modifications.
- Dataset or reference modifications.

The solver remains gpt-6-luna / high throughout the
campaign, with concurrency 8.

All optimizer agents use gpt-6-sol / high.

## 8. Budget and stopping

The controller enforces the configured iteration,
agent-call, solver-task and full-evaluation budgets.

Every executed solver task, including retries, counts
against the solver-task budget.

Initial baseline replicates count against both the
solver-task and full-evaluation budgets.

Patience measures consecutive unsuccessful candidate
decisions rather than investigations, incumbent
stability evaluations or intermediate replication steps.

Do not count a candidate multiple times merely because
it requires additional evaluations before a decision.

The optimizer is not required to exhaust its budget.

Stop when the evidence indicates that further
experimentation is unlikely to be productive, or when
the remaining budget is insufficient.

Preserve all experiments, candidate strategies,
evaluation results, decisions and memory updates,
including unsuccessful and inconclusive experiments.
