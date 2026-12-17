---
# Example plan: test one specific hypothesis, then stop. There is no planner:
# the hypothesis below is implemented, evaluated and decided by the controller.
experiment_id: 03_experiment_hypothesis
mode: experiment
campaign: my_campaign
dataset: reviewed-v1
split: train
objective: "Test whether a final scale-and-sign check improves verified accuracy on Train."
hypothesis:
  title: "Final scale and sign check"
  kind: exploitation            # exploitation or exploration
  behaviour_change: "Before returning, the solver restates the expected unit, scale and sign of the answer from the question and the source table, and corrects the answer if they disagree."
  rationale: "Answers off by a factor of 1,000 or with the wrong sign are a recurring error type. A short general check costs little and should not affect correct answers."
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
  max_iterations: 4
  max_agent_calls: 30
  max_solver_tasks: 300
  max_full_evaluations: 5
  patience: 1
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

# Experiment: final scale and sign check

Implement the hypothesis as a small, general addition to the harness.
Do not add rules for individual questions. The controller evaluates the
candidate on all Train questions, applies the promotion rule, records the
decision and stops.
