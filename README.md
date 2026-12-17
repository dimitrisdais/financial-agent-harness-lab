# Financial Agent Harness Lab

[![Hugging Face dataset](https://img.shields.io/badge/Hugging%20Face-dataset-FFD21E)](https://huggingface.co/datasets/dimitrisdais/multihiertt-reviewed-subset)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**Evidence-driven evaluation and autonomous harness optimization**

Improving an agent takes more than rewriting its instructions. It needs:
- reliable evaluation data;
- a record of what the agent actually did;
- error analysis that separates real failures from noise and label problems;
- a controlled way to test changes.

This repository builds that process end to end. The steps run from reviewing reference answers and deterministic scoring to agents that propose and test improvements to another agent.

The central question:

> How can one agent systematically improve the way another agent solves a problem, without changing the underlying model?

Financial numerical reasoning is the example task. The methodology itself is general. Evaluation design, controlled execution, evidence-based diagnosis and controlled promotion apply to any agent task with checkable answers. The [handbook](docs/HANDBOOK.md) explains what to replace when adapting it.

![Autonomous agent harness optimization workflow](https://raw.githubusercontent.com/dimitrisdais/financial-agent-harness-lab/main/assets/autonomous_ai_agent_harness_optimization_workflow.gif)

## Contents

- [Motivation](#motivation)
- [The task and the reviewed dataset](#the-task-and-the-reviewed-dataset)
- [The workflow](#the-workflow)
- [Ways to use it](#ways-to-use-it)
- [Controlled execution and evaluation](#controlled-execution-and-evaluation)
- [What was learned](#what-was-learned)
- [Getting started](#getting-started)
- [Repository layout](#repository-layout)
- [Documentation](#documentation)

## Motivation

The project began as a simple experiment: a coding agent ([OpenAI Codex CLI](https://github.com/openai/codex)) answering financial questions from company filings. The first results were inconsistent:
- stronger models and higher reasoning effort did not reliably help;
- identical setups gave different answers on repeated runs.

Many failures were not solver errors. Some reference answers were wrong. Some questions were ambiguous. Some "correct" answers were arithmetic with little financial sense.

The work therefore moved in steps:
1. Make the evaluation signal trustworthy.
2. Make the agent's execution observable.
3. Diagnose failures with evidence.
4. Test changes under fixed, controlled conditions.
5. Automate the cycle with agents, under deterministic control.

In this project, the **harness** is the solver's prompt and task instructions, used within a fixed execution interface. The experiments change only that text. They do not fine-tune model weights. They also never let agents change the tools, orchestration, scorer, references or model configuration.

## The task and the reviewed dataset

The task comes from [MultiHiertt](https://huggingface.co/datasets/yilunzhao/MultiHiertt) (Zhao et al., ACL 2022). Each question comes with tables and paragraphs from company reports. Tables are often nested, with grouped row and column headers. Answering a question means:
- finding the right values;
- interpreting their period, unit, scale and sign;
- carrying out a multi-step calculation.

The solver returns one number in a fixed JSON format.

Some failures turned out to be reference problems. One example from the Train split:

> *What's the total amount of Private equity/venture capital of December 31, 2010, and Operating profit of 2015?*
>
> - The published answer adds **1,036,201** (a table in USD thousand) and **1,171** (a table in USD million): 1,037,372.
> - The review converts both values to USD million first: 1,036.201 + 1,171 = **2,207.201**.
> - The sum has no financial meaning in itself. The question simply asks for it.

Every reference in a 120-question subset was therefore reviewed against the source tables and text. LLM-assisted checks proposed calculations and corrections. A human made the final decisions. The review procedure was not uniform; the dataset card describes it.

The subset is published as **[MultiHiertt Reviewed Subset](https://huggingface.co/datasets/dimitrisdais/multihiertt-reviewed-subset)**:

- **60 Train and 60 Validation records.** Original fields are unchanged. Each record gains a `review` object.
- **Every review is tagged** as one of:
  - *verified*: the published answer is confirmed or corrected;
  - *open*: no unique answer, only documented alternatives;
  - *mechanical-only*: the arithmetic reproduces, but the result is not a reliable financial quantity.
- **Train** is used for development and optimization.
- **Validation** never feeds the automated optimizer. It was used in earlier research, so it is not a pristine test set.

## The workflow

### Before optimizing: review the references

The optimization is only as good as its references, so the first step is a review of the evaluation data. The dataset shipped here has already been reviewed, so this step is only needed for a new dataset. The [reference-review skill](skills/reference-review/SKILL.md) guides a coding assistant through three passes:

1. **Blind solution.** Solve each question from the source alone, without the published answer.
2. **Reconciliation.** Reveal the published answer and program. Compare them with the blind solution and diagnose any difference.
3. **Consolidation.** Write one `review` object per question in the dataset's format, with its tag, answer, unit, reasoning and alternatives.

A deterministic helper prepares the blind and reveal packets. It also checks the result against the tag rules and the scorer's parser, and merges the approved reviews into the dataset. A human decides every record.

The skill packages the procedure behind the published dataset. The dataset itself was reviewed before the skill existed, with the same structure.

### The research cycle

A typical research cycle:

1. **Evaluate** a starting harness on the Train questions.
2. **Inspect** successes, failures and the recorded execution evidence.
3. **Form hypotheses** and choose the next research action.
4. **Implement** a candidate harness.
5. **Run and score** the candidate under a fixed evaluation policy.
6. **Compare** gains, regressions and run-to-run variability. Decide whether the candidate meets the promotion rule.
7. **Record** the decision and the lessons learned.

The order can vary. At each iteration a planner agent chooses to investigate, run an experiment, re-evaluate a strategy, or stop.

**Agents propose. The controller enforces.**
- Models plan research, analyse evidence, propose hypotheses and write candidate harnesses.
- Deterministic Python code runs everything else: execution, permissions, staging, scoring, budgets, state, checks on agent output, and promotion decisions.

The agent roles:

| Role | Responsibility |
|---|---|
| Financial solver | Reads one task, finds the evidence, calculates, and returns a structured answer |
| Research planner | Chooses the next action and the hypothesis to test |
| Error analyst | Diagnoses selected outcomes from the staged evidence, citing exact file locations |
| Synthesis agent | Combines verified findings into hypotheses, improvement proposals and memory updates |
| Implementation agent | Writes a candidate prompt and task instructions within the permitted changes |
| Candidate reviewer | After an evaluation, investigates what a candidate fixed or broke |

## Ways to use it

There are three modes of execution:

1. **Standalone evaluation.** Run any registered harness on Train or Validation and score it. No optimizer is involved. Validation runs are stored outside every campaign folder, out of the optimizer's reach.
2. **Analysis sessions.** These diagnose without changing anything:
   - compare two runs: what one fixed and what it broke;
   - examine one run's failures against the campaign's other runs.

   The output is cited findings and testable hypotheses.
3. **Research campaigns.** A campaign is an independent line of research with its own strategies, runs, decisions and memory. Its plan file sets the style of research:
   - **Directed experiment:** test one specified hypothesis (`mode: experiment`).
   - **Autonomous research:** the planner chooses each step (`mode: autonomous`). An open objective allows broad exploration. A research direction steers it towards chosen themes.
   - **Memory:** reading and writing the campaign's lessons are separate switches.
   - **Past campaigns:** a campaign may read the memory, experiment decisions and exact strategies of earlier campaigns. They count as context only, not as evidence.

   The plan also fixes the solver and agent models, the permitted changes, the evaluation policy (`full` or `screening`), the budgets and the stopping rules.

## Controlled execution and evaluation

- **Sandboxed Codex execution.** Every model call runs in the Codex CLI under a role-specific sandbox profile on Windows. Each role works in a staged folder and has access only to what it needs. Separate Codex homes isolate the solver from the optimizer.
- **Explicit instructions only.** Runtime agents receive only the instructions passed by the code. Codex's automatic loading of project instructions, skills, plugins and MCP servers is switched off for these calls.
- **Separation of inputs and evaluation.** The solver sees only the question and its source material. Reference answers and reviews stay on the evaluator side. The optimizer works only on Train.
- **Structured answers and deterministic scoring.** Answers follow a JSON schema. A fixed numerical matcher scores them against original or reviewed references. No LLM acts as a judge.
- **Verified references drive decisions.** Promotion compares verified-reference scores across full Train runs. Open and mechanical-only questions are reported separately.
- **Observable and verifiable records.** Each run package stores:
  - the exact harness and runner code;
  - every attempt's answer and its event stream: commands, outputs and messages;
  - token usage and integrity hashes.

  Agent findings must cite exact locations in that evidence, and code checks every citation. The model's internal reasoning is not part of the record.
- **History and memory.** A generated history summarises every run and question outcome. A small persistent memory of lessons, each linked to evidence, carries knowledge between iterations and, optionally, between campaigns.

[ARCHITECTURE](docs/ARCHITECTURE.md) and [SCORING](docs/SCORING.md) give the details and limitations.

## What was learned

The research ran in three campaigns, all on the same dataset and scorer:

- **V0: developing the workflow.** This campaign ran while the workflow itself was being built.
  - Seven hand-written strategies (S1–S7) were tested.
  - Inspecting their failures exposed the reference problems and led to the reviewed dataset.
  - The best strategy raised the Train score from 46 to 53 of 60 over the baseline S1. Each configuration was run only once, so variability was not measured.
  - Larger models and higher reasoning effort did not consistently improve results.
  - Its records are not published.
- **V1: first autonomous campaign.** It started from S1 and screened candidates on subsets of failures and control questions. It promoted no candidate. Its plan, strategies, decisions and memory are published.
- **V2: revised autonomous campaign.** It made fresh baseline runs, evaluated every candidate twice on all Train questions, and could read V1's records. It promoted one candidate, built from three incremental, general changes to S1. Its plan, strategies, decisions and memory are published.

The main lessons:

- **Check the evaluation signal before optimizing against it.** Reference errors, ambiguity and answer representation (percent or ratio, scale, sign) moved scores by more than most solver changes did.
- **Run-to-run variation sets the bar.** Repeating an identical configuration changed the outcome of 2–4 of 60 questions. Most candidate effects were the same size. A gain is credible only if it clearly exceeds that variation. That needs repeated full runs against fresh baselines.
- **Narrow fixes rarely generalize.** V1's candidates were conditional rules aimed at a few known failures. They affected few questions, and none was promoted. V2's promoted candidate came from broader, general changes. Each candidate was checked on every question for regressions as well as gains.
- **Unsuccessful experiments are informative.** Rejected and inconclusive candidates shaped the later research. So did the cautious lessons the agents recorded about them.
- **Promotion follows a rule. It does not prove an improvement.** V2's candidate gained 2.5 verified questions on average over two runs. That passed the +2 threshold. The threshold is an operating rule, not a statistical test, and the gain is close to the run-to-run variation. The optimizer had no access to V0. It still arrived at checks similar to those in the hand-written strategies.

## Getting started

Live execution requires native Windows, the Codex CLI with its native sandbox, and access to the configured models. Offline checks and tests make no model calls. [SETUP](docs/SETUP.md) covers installation, authentication, the dataset download and preflight checks. [WORKFLOW](docs/WORKFLOW.md) walks through a complete campaign.

In outline:

```powershell
git clone https://github.com/dimitrisdais/financial-agent-harness-lab.git
cd financial-agent-harness-lab
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
# Download train.jsonl and validation.jsonl into data/ (see docs/SETUP.md)
.\.venv\Scripts\python.exe -B scripts\check_setup.py --offline
.\.venv\Scripts\python.exe -B scripts\score.py --verify-data

# Create a campaign from a starting harness
.\.venv\Scripts\python.exe -B scripts\optimize.py --init-campaign my_campaign --from default `
    --solver-model gpt-6-luna --solver-effort high --agent-model gpt-6-sol --agent-effort medium

# Write a plan under experiments/campaigns/my_campaign/plans/, then check it without model calls
.\.venv\Scripts\python.exe -B scripts\optimize.py --plan experiments\campaigns\my_campaign\plans\01_autonomous.md --check
```

A campaign can start from one of three seeds:
- `--from default`: the shipped baseline S1 in [`solver/`](solver/);
- `--from campaign_v2:C4`: a strategy from a published reference campaign;
- `--from <folder>`: your own folder containing `prompt.txt` and `task-instructions.txt`.

The seed's exact text becomes strategy S1 of the new campaign.

A new campaign has no runs. Its first iteration evaluates S1 on Train. Every later comparison uses that fresh baseline. Commands with `--execute` make live model calls and incur model usage.

This release is for running **new** experiments. It cannot replay the historical results. The published campaigns include plans, exact strategies, decisions and memory. Their run packages and sessions are not included. Memory entries and decisions therefore cite run and session IDs that are not in this repository.

## Repository layout

| Path | Content |
|---|---|
| [`src/financial_agent_harness_lab/`](src/financial_agent_harness_lab/) | Runner, run format, evidence and scoring support |
| [`src/financial_agent_harness_lab/optimizer/`](src/financial_agent_harness_lab/optimizer/) | Controller, campaigns, plans, staging, sandbox, history and memory |
| [`src/financial_agent_harness_lab/optimizer/instructions/`](src/financial_agent_harness_lab/optimizer/instructions/) | Instructions for every optimizer role, including the shared reference policy |
| [`scripts/`](scripts/) | Entry points: `optimize.py` (campaigns and analysis), `solve.py` (standalone runs), `score.py`, `check_setup.py`, `smoke_test.py` (two live solver tasks) |
| [`solver/`](solver/) | Solver answer contract, launch template and the default baseline harness S1 |
| [`experiments/campaigns/`](experiments/campaigns/) | `campaign_v1` and `campaign_v2` reference records: plans, strategies, experiment decisions and memory. New campaigns are created here. Their runs and sessions stay local and Git-ignored. |
| [`docs/examples/plans/`](docs/examples/plans/) | Example plans: open-ended, guided and single-hypothesis campaigns (see WORKFLOW) |
| [`skills/reference-review/`](skills/reference-review/) | Skill and helper for reviewing reference answers (blind solution, reconciliation, consolidation) |
| [`tests/`](tests/) | Offline test suite on synthetic campaigns, with no model calls |
| `data/` | Download location for the dataset files. Not included; see [SETUP](docs/SETUP.md). |

## Documentation

| Reader | Start with |
|---|---|
| Research reader | This README, the [dataset card](https://huggingface.co/datasets/dimitrisdais/multihiertt-reviewed-subset) |
| Practitioner running experiments | [SETUP](docs/SETUP.md), [WORKFLOW](docs/WORKFLOW.md), [SCORING](docs/SCORING.md) |
| Developer adapting the method | [ARCHITECTURE](docs/ARCHITECTURE.md), [HANDBOOK](docs/HANDBOOK.md), the code and tests |

Coding assistants working on the repository follow [AGENTS.md](AGENTS.md).

## License

Code: [MIT](LICENSE). Dataset: see the [dataset card](https://huggingface.co/datasets/dimitrisdais/multihiertt-reviewed-subset) for the upstream MultiHiertt attribution and licences.
