# Handbook: adapting the method

This lab uses financial question answering as its example. The method applies to any agent task whose answers can be checked. This handbook explains what carries over to a new task, what has to be rebuilt, and what to think about along the way. It is guidance, not a porting recipe: the code is written for this task, and adapting it means reading and changing it.

## 1. The method in one paragraph

Get the references right first. Build a baseline solver and a deterministic scorer. Record what every run did. Let agents diagnose failures and propose changes, but let code decide what is evaluated and what is promoted, on Train only. Keep what was learned, with evidence, for the next campaign. Assess the result on held-out data afterwards, and report the uncertainty honestly.

## 2. What carries over

These parts are not specific to financial questions and can be reused largely as they are:

- **The campaign structure.** Plans, iterations, budgets, stop conditions, sessions, resume.
- **The division of labour.** Agents propose; a deterministic controller checks their output and decides. See [ARCHITECTURE](ARCHITECTURE.md).
- **Evaluation and promotion.** Paired comparisons, replicates, a promotion threshold, decisions on trusted references only.
- **Evidence.** Run packages with configuration, answers, traces, scores and integrity hashes.
- **History and memory.** Generated history of past runs, and lessons that must cite evidence.
- **Isolation.** Separate homes for solver and optimizer, no automatic context, Train-only staging, leak checks.

## 3. What has to be rebuilt

These parts encode the task. Expect to replace them:

| Part | Here | In a new task |
|---|---|---|
| Dataset and references | MultiHiertt records with a source review per question | Your inputs, references and a review of how trustworthy each reference is |
| Task payload | Question, paragraphs and tables | Whatever the solver needs to see, and nothing it shouldn't |
| Answer contract | One number with unit, plus brief work | The shape of an answer in your task |
| Scorer | Numerical matcher with tolerance, scale and rounding rules | A deterministic check suited to the answer type |
| Solver strategy | Prompt and task instructions for financial reasoning | A starting strategy for your task |
| Failure taxonomy | Source selection, period, scaling, arithmetic and similar | The ways your task actually fails |
| Reference policy | Verified, open and mechanical-only categories | Your own categories of reference quality and how to treat each |
| Agent instructions | Analyst, planner and implementer instructions that mention financial reasoning | The same roles, described for your domain |
| Leakage rules | Reject reference numbers and question IDs in agent output | Whatever would reveal a reference in your task |

## 4. Assumptions built into the code

Some choices are fixed in code rather than configured. They are easy to miss when adapting:

- **Split size.** Train and Validation have 60 questions each. Scoring, full evaluation and budget arithmetic assume it.
- **Question IDs.** 32-character hex IDs, which the leak checks also rely on.
- **Frozen data.** The scorer checks the dataset files against fixed checksums.
- **Models.** An allowlist of models and effort levels.
- **Platform.** The sandbox is the Windows sandbox of Codex. Another platform needs another sandbox and new isolation checks.
- **Runtime.** Solver and agents are Codex calls. Another agent runtime means re-implementing the launch and the isolation guarantees, not just swapping a command.

Find these before starting; [ARCHITECTURE](ARCHITECTURE.md#7-code-reference) maps where things live.

## 5. Guidelines

- **References first.** An optimizer improves whatever the scorer rewards. If references are wrong, it learns the errors. Review them before optimizing; the [reference-review skill](../skills/reference-review/SKILL.md) is one way to do it.
- **Separate trusted from uncertain references.** Decide on trusted ones only. Report the rest, but don't optimize towards them.
- **Keep the scorer strict and deterministic.** Every lenient rule (sign, scale, tolerance) is a way for a wrong answer to score. Know which ones you have and why. See [SCORING](SCORING.md#6-lenient-rules-and-their-risks).
- **Keep held-out data out of the loop.** No agent should see it, and no decision should depend on it.
- **Budget for noise.** Agent runs vary. Replicate baselines and candidates before promoting.
- **Record observable work, not claims.** Traces of what the solver did are evidence; a model's account of its reasoning is not.
- **Let agents propose and code decide.** Validate every agent output against fixed rules before acting on it.
- **Make lessons cite evidence.** Memory without evidence turns into folklore.
- **Start small.** One baseline, one guided campaign, then open-ended research once the loop is trusted.

## 6. Example: text-to-SQL

An illustration of the mapping, not an implementation:

| Here | Text-to-SQL |
|---|---|
| Financial tables and paragraphs | Database schema and sample rows |
| A number with a unit | A SQL query |
| Numerical matching | Executing the query and comparing the result with the reference result |
| Wrong period, wrong scale, arithmetic | Wrong join, missing filter, wrong aggregation |
| Ambiguous financial definitions | Ambiguous questions with several defensible queries |
| Leak check on reference numbers | Leak check on reference results and queries |

The campaign, evaluation, evidence, memory and isolation layers would stay the same.
