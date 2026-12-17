# Workflow

This guide shows how to run a campaign and how to design your own. It assumes [SETUP](SETUP.md) is complete.

Commands are PowerShell, run from the repository root, with the environment from SETUP.

## Contents

1. [Overview](#1-overview)
2. [Before you start: reference review](#2-before-you-start-reference-review)
3. [Create a campaign](#3-create-a-campaign)
4. [Starting strategy and previous knowledge](#4-starting-strategy-and-previous-knowledge)
5. [Write a plan](#5-write-a-plan)
6. [Research directions](#6-research-directions)
7. [Evaluation, budgets and stopping](#7-evaluation-budgets-and-stopping)
8. [Check, then execute](#8-check-then-execute)
9. [What happens in an iteration](#9-what-happens-in-an-iteration)
10. [Monitor, stop and resume](#10-monitor-stop-and-resume)
11. [Inspect the results](#11-inspect-the-results)
12. [Error analysis without optimization](#12-error-analysis-without-optimization)
13. [Standalone runs and Validation](#13-standalone-runs-and-validation)
14. [Published campaign plans](#14-published-campaign-plans)

## 1. Overview

```
create campaign  ->  write plan  ->  --check  ->  --execute  ->  inspect  ->  (optional) Validation
```

- A **campaign** is a folder under `experiments/campaigns/`. It holds the strategies, runs, decisions, memory and sessions of one line of research.
- A **plan** is a Markdown file with YAML settings. It states the objective, the permitted changes, the models, the budget and the evaluation policy.
- The **controller** (Python) runs the plan. Agents propose; the controller validates every output and enforces the rules.
- The optimizer sees **Train only**. Validation is run separately and never reaches it.
- `--check` makes no model calls. Only `--execute` does.

## 2. Before you start: reference review

With the reviewed dataset shipped for this project, skip this step. Its references are already reviewed.

With a new dataset, review the references first. Wrong references reward wrong answers and turn optimization into label fitting. The [reference-review skill](../skills/reference-review/SKILL.md) gives a procedure for an AI assistant: solve blind, compare with the reference, record a review per question. A human makes the final decision.

The scorer is pinned to the reviewed dataset. A new dataset also needs scoring changes; see [SCORING](SCORING.md).

## 3. Create a campaign

The main example is a fresh campaign: the default baseline, no previous knowledge.

```powershell
.\.venv\Scripts\python.exe -B scripts\optimize.py --init-campaign my_campaign --from default `
  --solver-model gpt-6-luna --solver-effort high `
  --agent-model gpt-6-sol --agent-effort high `
  --description "Open-ended research from the default baseline"
```

Output:

```
Initialized campaign my_campaign at experiments/campaigns/my_campaign/
  seed default: its prompt and task instructions copied exactly as strategy S1; memory, change log, experiments and runs empty
  the first loop iteration runs S1 on all Train questions; that run becomes the incumbent
  default evaluation policy: full (a plan's evaluation.mode overrides it)
  fixed: solver gpt-6-luna / high; optimizer agents gpt-6-sol / high
  next: write a plan under experiments/campaigns/my_campaign/plans/ and run scripts/optimize.py --plan <plan> --check
```

The new folder:

| Path | Contents |
|---|---|
| `campaign.json` | Name, fixed solver and agent models, the seed, the past campaigns it may read |
| `solver/` | Registered strategies: `harnesses/<ID>.txt` (prompt), `task-instructions/<ID>.txt`, `strategies.json` (intentions, lineage, incumbent) |
| `memory/` | `lessons.json` (active lessons) and `changes.jsonl` (every memory change). Empty at start. |
| `experiments.jsonl` | One record per decision. Empty at start. |
| `plans/` | Your plans (create it) |
| `runs/`, `sessions/` | Created during execution. Git-ignored. |

The solver and agent models are fixed for the campaign's lifetime. To compare models, create separate campaigns.

The campaign has no runs yet. Its first iteration runs S1 on all 60 Train questions. Comparisons always use fresh runs from this campaign, never historical numbers.

## 4. Starting strategy and previous knowledge

These are two separate choices, both made at creation.

**Starting strategy (`--from`).** The seed's prompt and task instructions are copied exactly as strategy S1.

| `--from` | Seed |
|---|---|
| `default` | The baseline in `solver/` |
| `campaign_v2:C4` | A strategy from an existing campaign |
| `path\to\folder` | Your own folder with `prompt.txt` and `task-instructions.txt` |

Starting from `campaign_v2:C4` copies only the text. The new campaign has none of v2's runs, decisions or lessons.

**Previous knowledge (`--past-campaigns`).** Names earlier campaigns whose memory, experiment decisions and strategies (with their prompts) the planner and implementer may read.

```powershell
.\.venv\Scripts\python.exe -B scripts\optimize.py --init-campaign my_informed --from default `
  --solver-model gpt-6-luna --solver-effort high `
  --agent-model gpt-6-sol --agent-effort high `
  --past-campaigns campaign_v1 campaign_v2
```

- Access is read-only. Their runs, traces and sessions are never visible.
- Past results are context, not evidence. Lessons in the new campaign must rest on the new campaign's own runs.
- The two choices combine freely. For example, start from `campaign_v2:C4` and read both past campaigns, or start from `default` and read nothing.

## 5. Write a plan

Three example plans are in [docs/examples/plans/](examples/plans/). All pass `--check` against a new campaign.

| File | Use |
|---|---|
| [01_autonomous_open.md](examples/plans/01_autonomous_open.md) | Broad exploration. The planner chooses every step. |
| [02_autonomous_guided.md](examples/plans/02_autonomous_guided.md) | Guided research on one theme |
| [03_experiment_hypothesis.md](examples/plans/03_experiment_hypothesis.md) | Test one specific hypothesis, then stop |

Copy one into your campaign and set `campaign` to its name:

```powershell
New-Item -ItemType Directory -Force experiments\campaigns\my_campaign\plans | Out-Null
Copy-Item docs\examples\plans\01_autonomous_open.md experiments\campaigns\my_campaign\plans\
```

### Plan fields

The YAML header holds the settings. The Markdown body below it is guidance for the agents, in your own words.

| Field | Meaning |
|---|---|
| `experiment_id` | Name of the plan. Lowercase, digits, `-`, `_`. |
| `mode` | `autonomous` (the planner chooses actions) or `experiment` (one given hypothesis). |
| `campaign` | The campaign folder name. |
| `dataset`, `split` | Always `reviewed-v1` and `train`. |
| `objective` | One line: what to improve. Required. |
| `approach` | Optional. One line: how to go about it. |
| `research_direction` | Optional, up to 600 characters. Guidance for the planner, not a fixed sequence. |
| `hypothesis` | `experiment` mode only: `title`, `kind` (`exploitation` or `exploration`), `behaviour_change`, `rationale`; optional `target_uids`, `parent`. |
| `allowed_changes` | Which parts the implementer may change. Only `harness_prompt` and `task_instructions` are implemented. The other three must be `false`. |
| `solver`, `agent` | Must match the campaign's fixed models. `concurrency`: questions solved at once (1–8), agent calls at once (1–4). `timeout_seconds` per agent call. |
| `memory` | `read` and `write` switches (section 6). |
| `budget` | Limits (section 7). |
| `evaluation` | Evaluation policy and promotion threshold (section 7). |
| `investigation` | Size of an investigation: `max_questions` reviewed, `max_proposals` returned, `max_successes` and `max_controls` used as comparison evidence. |

The controller rejects unknown or missing keys, values out of range and Validation in any form.

## 6. Research directions

The objective says what to improve. The research direction and body steer how, without prescribing a solution.

| Style | How | Example |
|---|---|---|
| Broad exploration | `mode: autonomous`, a general objective, a light direction | [01](examples/plans/01_autonomous_open.md) |
| Guided research | `mode: autonomous`, a theme in the objective and direction | [02](examples/plans/02_autonomous_guided.md): precision, periods and units |
| Specific hypothesis | `mode: experiment` with a `hypothesis` | [03](examples/plans/03_experiment_hypothesis.md): a final scale-and-sign check |

Another useful direction is simplification: "Test whether instructions can be removed or merged without losing accuracy." The promotion rule still uses accuracy only. A shorter prompt that scores the same is not promoted. Record such findings in memory and the decision log.

**Memory.** The campaign's semantic memory holds short lessons, each tied to evidence: observations, diagnoses, untested hypotheses and tested conclusions.

| Setting | Effect |
|---|---|
| `read: true` | Agents see the campaign's active lessons. |
| `read: false` | Agents start without the campaign's lessons. Past campaigns stay readable if the campaign was created with them. |
| `write: true` | Investigations and candidate reviews update the memory. The controller validates each update. |
| `write: false` | Proposed updates are recorded in the session but not applied. |

`write: true` requires `read: true`. To research without any previous knowledge, create the campaign without `--past-campaigns` and set `read: false`. To build knowledge over several plans, keep both on.

You can edit memory yourself: `.\.venv\Scripts\python.exe -B scripts\optimize.py --campaign my_campaign --memory-apply proposals.json` validates and applies a list of `add`, `revise`, `retire` or `skip` operations.

## 7. Evaluation, budgets and stopping

### Evaluation policies

| Policy | How a candidate is evaluated |
|---|---|
| `full` (default) | All 60 Train questions. A candidate with a positive mean gain gets a second full run automatically, if the budget allows. |
| `screening` | First a matched comparison on a subset: up to `max_screening_targets` incumbent failures plus `screening_controls` correct questions, with fresh runs of both. Only a candidate that gains at least `min_screening_gain` goes on to full runs. Cheaper, noisier. Used in campaign_v1. |

Under `full`, the screening keys are still required but have no effect.

### Configurable and fixed

| You configure | The controller always enforces |
|---|---|
| `evaluation.mode` | Train only; Validation is never staged or scored for the optimizer |
| `min_full_runs` (default 2): full runs of the candidate needed for promotion | Promotion needs at least `min_full_runs` full runs of both candidate and incumbent |
| `baseline_replicates` (default 2): full incumbent runs before comparisons | Comparisons use the mean of verified-correct answers; open and mechanical-only references are reported but do not count |
| `min_promotion_gain`: required mean verified gain | Only `allowed_changes` may change; the implementer's edit is checked |
| `implementation_attempts`, `max_review_questions`, `sample_seed` | Solver and agent models stay as created |
| `budget.*` | An action that does not fit the remaining budget is not started |

The promotion threshold is a decision rule, not a significance test. In campaign_v2, identical runs of the same strategy differed by up to four verified answers. A +2 gain over two runs each is a modest signal.

### Budgets

| Key | Limits |
|---|---|
| `max_iterations` | Iterations, including the controller's baseline runs |
| `max_agent_calls` | All agent calls |
| `max_solver_tasks` | Solver tasks: one question in one run, retries included |
| `max_full_evaluations` | Full 60-question runs, baseline replicates included |
| `patience` | Consecutive candidate decisions without promotion |

Typical cost per action, as printed by `--check`:

| Action | Agent calls | Solver tasks | Full runs |
|---|---:|---:|---:|
| Planner decision | 2 | 0 | 0 |
| Investigation | `max_questions` + 3 | 0 | 0 |
| Experiment (full policy) | 13 | 60, plus 60 for the replicate | 1, plus 1 |
| Re-evaluation (full) | 11 | 60 | 1 |

A new campaign spends 120 solver tasks and two full runs on the baseline before the first candidate. Each solver task is one model session; each agent call is one, typically with longer context. Plan the budget accordingly.

### Stopping

A session stops when any of these holds:

- the planner chooses `stop` (no credible experiment left, or none affordable);
- `experiment` mode has decided its hypothesis;
- `max_iterations` is reached, or the agent-call budget is exhausted;
- `patience` consecutive candidates were not promoted;
- you create a `STOP` file (section 10).

Investigations and incumbent re-evaluations do not count towards patience. A candidate's second run does not count twice.

## 8. Check, then execute

```powershell
.\.venv\Scripts\python.exe -B scripts\optimize.py --plan experiments\campaigns\my_campaign\plans\01_autonomous_open.md --check
```

`--check` validates the plan against the campaign, shows the budget and the cost per action, scans the files the planner would see for Validation content, and runs a sandbox probe. It ends with `Check passed; no model calls or solver runs were made.`

Then start the session:

```powershell
.\.venv\Scripts\python.exe -B scripts\optimize.py --plan experiments\campaigns\my_campaign\plans\01_autonomous_open.md --execute
```

This makes model calls and can run for hours. It prints the session ID and the command to resume it.

## 9. What happens in an iteration

The first iteration of a new campaign is the controller's: it runs S1 on Train, then the replicates required by `baseline_replicates`. After that, each iteration is one action:

| Action | What happens | Typical output |
|---|---|---|
| Investigate | Analysts review incumbent failures against successes and correct controls. A synthesis proposes hypotheses and memory updates. | Findings, proposals, lessons |
| Experiment | The implementer writes a candidate (prompt and/or task instructions). The controller registers it as `C<n>`, evaluates it, applies the promotion rule and records the decision. A review then explains gains and losses. | New strategy, runs, decision, lessons |
| Evaluate | Fresh full runs of an existing strategy, to replicate a candidate or check incumbent stability. | Runs, updated comparison |
| Stop | The planner ends the session with a reason. | Final summary |

In `autonomous` mode the planner chooses the action from the evidence, memory and remaining budget. In `experiment` mode the controller implements the given hypothesis, evaluates it and stops. Rejected and inconclusive candidates are kept with their prompts, runs and reasons.

## 10. Monitor, stop and resume

Each session has a folder: `experiments/campaigns/<campaign>/sessions/<session-id>/`.

- **Progress:** `summary.md` in that folder lists iterations, budget used, the incumbent and outcomes.
- **Stop gracefully:** create an empty file named `STOP` in that folder. The session stops after the current step.

  ```powershell
  New-Item experiments\campaigns\my_campaign\sessions\<session-id>\STOP
  ```

- **Resume** after a stop, crash or interruption. Completed steps are not repeated; an interrupted run continues where it stopped.

  ```powershell
  .\.venv\Scripts\python.exe -B scripts\optimize.py --campaign my_campaign --resume <session-id> --check
  .\.venv\Scripts\python.exe -B scripts\optimize.py --campaign my_campaign --resume <session-id> --execute
  ```

  Remove the `STOP` file first if you created one.

## 11. Inspect the results

Scores are one part of the outcome. The research record is the rest.

| Question | Where to look |
|---|---|
| What was decided, and why? | `experiments.jsonl`: per decision the candidate, its parent, kind (exploitation, exploration, stability), title, runs, scores, decision and reason |
| What does a candidate change? | `solver/harnesses/C<n>.txt` and `solver/task-instructions/C<n>.txt`; compare with the parent, for example `git diff --no-index solver\harnesses\S1.txt solver\harnesses\C1.txt` in the campaign folder |
| What was each candidate meant to do? | `solver/strategies.json`: objective, approach, lineage (`based_on`) and the current incumbent |
| What was the hypothesis? | `sessions/<id>/iterations/<NN>/implementation.json`: hypothesis, change summary, expected benefits and regression risks. The planner's decision and reasoning per iteration are in `sessions/<id>/state.json`. |
| What did error analysis find? | Each investigation and candidate review is its own session under `sessions/` (listed per iteration in `state.json`). Its `analysis/` folder holds `summary.md`, `findings.json`, `proposals.json` and `memory_updates.json`. |
| What has been learned? | `.\.venv\Scripts\python.exe -B scripts\optimize.py --campaign my_campaign --memory` (active lessons); `memory/changes.jsonl` for every change |
| How did runs score? | `.\.venv\Scripts\python.exe -B scripts\optimize.py --campaign my_campaign --history` (run catalog and per-question outcomes; add `--out <folder>` to save) |
| What did the solver actually do? | `runs/<run-id>/results.jsonl`: answer, work and trace reference per question |
| Are stored runs intact? | `.\.venv\Scripts\python.exe -B scripts\optimize.py --campaign my_campaign --verify-runs` |

All of these are model-free. `runs/` and `sessions/` are Git-ignored; decisions, strategies and memory are small and can be committed.

## 12. Error analysis without optimization

The analysis agents can be used on their own, for example to understand a baseline before changing anything.

| Mode | Purpose |
|---|---|
| `targeted` | Analyze one run's Train failures against historical successes and correct controls. Returns findings and improvement proposals. |
| `analyze` | Compare two runs question by question: regressions, fixes, shared failures. |
| `review` | Analyze one candidate evaluation. The campaign controller writes these plans itself. |

A minimal flow: run the baseline on Train (section 13), then analyze it with a targeted plan.

```yaml
---
experiment_id: s1_error_analysis
mode: targeted
campaign: my_campaign
dataset: reviewed-v1
split: train
objective: "Explain why S1 fails on Train and propose general improvements."
approach: "Review every failure against historical successes and correct controls."
target_run: m001-s1-train      # a completed Train run of this campaign
uids: all
agent: {model: gpt-6-sol, effort: high, max_calls: 30, timeout_seconds: 1800, concurrency: 4}
selection: {max_successes: 3, max_controls: 2}
analysis: {max_proposals: 3}
memory: {read: true, write: false}
---

# Error analysis of S1 on Train
```

Check and execute it like any plan. With `write: false` the findings stay in the session and the memory is unchanged.

## 13. Standalone runs and Validation

`solve.py` runs any registered strategy of a campaign outside the optimizer. No agent, memory update or decision is involved.

```powershell
# Prepare only (no model calls), then run
.\.venv\Scripts\python.exe -B scripts\solve.py --campaign my_campaign --harness S1
.\.venv\Scripts\python.exe -B scripts\solve.py --campaign my_campaign --harness S1 --concurrency 8 --execute

# Validation run of a promoted candidate
.\.venv\Scripts\python.exe -B scripts\solve.py --campaign my_campaign --harness C3 --split validation --concurrency 8 --execute

# Continue an interrupted run
.\.venv\Scripts\python.exe -B scripts\solve.py --campaign my_campaign --resume m002-c3-val --concurrency 8 --execute
```

`--uid` (repeatable) and `--limit N` select a subset. Runs are scored automatically when complete. Run IDs start with `m`.

| Split | Stored in | Seen by the optimizer |
|---|---|---|
| Train | `experiments/campaigns/<campaign>/runs/` | Yes. Later sessions can use the run as evidence. |
| Validation | `experiments/campaigns_validation/<campaign>/runs/` | Never. Outside every campaign folder, and the agents' sandbox denies the repository. |

Use Validation only after optimization, to check whether Train gains carry over. Do not feed Validation results back into plans or memory.

`smoke_test.py --campaign <name> --execute` solves two fixed Train questions with S1: a quick end-to-end check of a new setup.

## 14. Published campaign plans

[campaign_v1](../experiments/campaigns/campaign_v1/plans/01_autonomous.md) and [campaign_v2](../experiments/campaigns/campaign_v2/plans/01_autonomous.md) contain the plans that produced the published results. Read them as examples of research design: how they framed the objective, evaluation, knowledge and budget.

They do not run unchanged. They name their own campaigns, and v2 names a historical baseline run that is not shipped. To repeat their design, create a new campaign and adapt the header as in the examples above.
