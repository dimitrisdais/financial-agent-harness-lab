---
# Example plan: guided autonomous research. Same structure as 01_autonomous_open.md;
# the objective and research direction point the planner at a theme.
experiment_id: 02_autonomous_guided
mode: autonomous
campaign: my_campaign
dataset: reviewed-v1
split: train
objective: "Reduce errors in numerical precision, period selection and units on Train."
approach: "Investigate these error types first, then test general changes that address them."
research_direction: "Focus on rounding and precision, choosing the right period or column, and scale and unit conversions. Prefer one general verification habit over many specific rules. If the evidence shows these are not the main error sources, say so and stop or redirect."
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
  max_iterations: 8
  max_agent_calls: 80
  max_solver_tasks: 600
  max_full_evaluations: 9
  patience: 3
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
  max_questions: 10
  max_proposals: 3
  max_successes: 3
  max_controls: 2
---

# Guided research: precision, periods and units

## Objective

Find out whether errors in numerical precision, period selection and units
explain a meaningful share of the incumbent's Train failures, and whether a
general change to the harness reduces them.

## Guidance for the planner

- Start with an investigation of the incumbent's failures to confirm or
  reject the premise.
- Candidates should change how the solver checks its work, not add rules
  for specific questions.
- Watch for regressions on questions the incumbent already answers
  correctly.
- If the premise does not hold, record that as a finding.

## Scope

Only the harness prompt and the task instructions may change.
