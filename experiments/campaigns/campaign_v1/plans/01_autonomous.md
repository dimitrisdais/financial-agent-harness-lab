---
experiment_id: 01_autonomous
mode: autonomous
campaign: campaign_v1
baseline: s1-luna-high
dataset: reviewed-v1
split: train
objective: "Improve the accuracy and reliability of financial reasoning through generalizable harness improvements, starting from S1 Luna High. Use verified Train references as the primary experimental evaluation signal."
research_direction: null
allowed_changes:
  harness_prompt: true
  task_instructions: true
  model_configuration: false
  solver_orchestration: false
  tools: false
solver:
  model: gpt-6-luna
  effort: high
  concurrency: 4
agent:
  model: gpt-6-sol
  effort: medium
  timeout_seconds: 1200
  concurrency: 4
memory:
  read: true
  write: true
budget:
  max_iterations: 12
  max_agent_calls: 160
  max_solver_tasks: 600
  max_full_evaluations: 4
  patience: 5
evaluation:
  screening_controls: 10
  max_screening_targets: 20
  min_screening_gain: 2
  min_promotion_gain: 2
  sample_seed: 20261211
  max_review_questions: 6
  implementation_attempts: 2
investigation:
  max_questions: 8
  max_proposals: 3
  max_successes: 3
  max_controls: 2
---

# First autonomous campaign: S1 Luna High

Start from the S1 Luna High baseline (46/60 reviewed-correct on Train). The campaign holds a byte-identical copy
of that run package, the exact S1 prompt and task instructions, and empty memory, change log and experiment
history; nothing from campaign_v0's analyses is visible. S1 is not rerun at startup: its failures can be
investigated directly from the copied package. Fresh matched baseline runs happen only inside candidate screening.

There is no research direction. The planner decides each step from the campaign's own evidence: investigate
failures, implement and evaluate a hypothesis, re-evaluate a strategy, or stop. It may pursue small targeted
refinements or substantial reasoning-strategy changes, balancing exploitation (fixing diagnosed failures) and
exploration (untested but plausible changes).

Only the harness prompt and the task instructions may change. Within that scope the planner and the
implementation agent may add, remove, replace or restructure any part of them. The solver's existing tools and
execution architecture stay unchanged: no new tools, no independent verifier agents and no multi-agent
orchestration.

Model configurations are fixed for the whole campaign and enforced in code. Every financial solver execution
(screening baselines and candidates, full Train evaluations, re-evaluations) uses gpt-6-luna / high, and every
optimizer agent call (planner, error analysis, synthesis, implementation, candidate review) uses gpt-6-sol /
medium. Candidates are promoted only on verified references, by the deterministic screening and full Train
rules in this plan. Up to four questions of a run package are solved at once (solver concurrency 4); this
changes only how many independent questions run simultaneously, not the solver, its inputs or its scoring.
