---
# Example plan: open-ended autonomous research. See docs/WORKFLOW.md for every field.
# Copy into experiments/campaigns/<campaign>/plans/ and set `campaign` to your campaign's name.
experiment_id: 01_autonomous_open
mode: autonomous                # the planner chooses every action
campaign: my_campaign
dataset: reviewed-v1
split: train                    # the optimizer only accepts train
objective: "Improve the accuracy of financial reasoning on Train through generalizable harness changes."
research_direction: "Prefer changes to the overall solving process over rules for individual failures. Additions, removals, simplification and restructuring are all acceptable."
allowed_changes:
  harness_prompt: true
  task_instructions: true
  model_configuration: false    # not implemented: must stay false
  solver_orchestration: false   # not implemented: must stay false
  tools: false                  # not implemented: must stay false
solver:
  model: gpt-6-luna             # must match the campaign
  effort: high
  concurrency: 8
agent:
  model: gpt-6-sol              # must match the campaign
  effort: high
  timeout_seconds: 1800
  concurrency: 4
memory:
  read: true
  write: true
budget:
  max_iterations: 12
  max_agent_calls: 120
  max_solver_tasks: 900
  max_full_evaluations: 14
  patience: 5
evaluation:
  mode: full
  min_full_runs: 2
  baseline_replicates: 2
  min_promotion_gain: 2
  screening_controls: 10
  max_screening_targets: 20
  min_screening_gain: 2
  sample_seed: 20261217
  max_review_questions: 8
  implementation_attempts: 2
investigation:
  max_questions: 8
  max_proposals: 3
  max_successes: 3
  max_controls: 2
---

# Open-ended autonomous research

## Objective

Improve the solver's accuracy on Train through changes that generalize
across questions, not fixes for individual answers.

## Guidance for the planner

- Decide when to investigate failures, when to test a candidate and when
  to re-evaluate.
- Explain each hypothesis: the weakness it addresses, why it should help,
  and which regressions it might cause.
- Balance building on findings with trying different approaches. After two
  unsuccessful candidates on one theme, prefer a different direction.
- Treat small gains with caution: identical runs of the same strategy
  differ by a few questions.
- Stop when no credible experiment remains or the budget cannot support one.

## Scope

Only the harness prompt and the task instructions may change. The solver
contract (`task.json` in, JSON with `answer` and `brief_work` out) stays fixed.
Verified references are the promotion signal; open and mechanical-only
references are not optimization targets.
