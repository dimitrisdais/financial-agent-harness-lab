# Architecture

This document explains how the lab is built: which agents exist, what the controller does, how execution is isolated, and what evidence each run leaves behind. [WORKFLOW](WORKFLOW.md) explains how to use it. Module and file names are collected in the [code reference](#7-code-reference) at the end.

## Contents

1. [The big picture](#1-the-big-picture)
2. [Roles](#2-roles)
3. [The controller](#3-the-controller)
4. [Isolation and controlled execution](#4-isolation-and-controlled-execution)
5. [Evidence and artifacts](#5-evidence-and-artifacts)
6. [Limitations](#6-limitations)
7. [Code reference](#7-code-reference)

## 1. The big picture

```
            proposes                         validates, decides, records
  agents  ----------->  controller (Python)  ---------------------------> campaign files
 (Codex)                     |                                            (strategies, decisions,
                             | stages inputs, launches calls               memory, runs, sessions)
                             v
                 solver and agent calls in the Codex Windows sandbox
```

Agents do the open-ended work: diagnose errors, choose experiments, write candidate instructions. They can be wrong, overreach or cite evidence that does not exist. So no agent acts directly. Each returns structured JSON. The controller checks it against fixed rules and only then acts: registers a candidate, starts runs, scores them, applies the promotion rule, writes memory.

The controller is ordinary Python with no model calls. Its rules are the same in every campaign.

## 2. Roles

### Model roles

| Role | Job | Returns |
|---|---|---|
| Financial solver | Answer one question from its tables and text, using Python in its task folder | `answer` and `brief_work` |
| Planner | Choose the next action: investigate, experiment, evaluate or stop | Assessment, action, hypothesis or reason |
| Implementer | Turn a hypothesis into a candidate prompt and task instructions | Candidate texts, change summary, expected benefits, regression risks |
| Error analyst | Diagnose one question across selected runs, citing the staged evidence | One finding per question |
| Synthesis | Combine validated findings into proposals and memory updates | Proposals, conclusions, memory operations |

The analyst and synthesis roles come in three variants:

| Variant | Used by | Question |
|---|---|---|
| Pairwise | `mode: analyze` | Where do two runs differ, and why? |
| Targeted | `mode: targeted`, and the campaign's *investigate* action | Why does this run fail, compared with runs that succeeded on the same questions? |
| Candidate review | `mode: review`, run by the controller after each candidate evaluation | What caused the candidate's gains and losses? |

There is no memory agent. Synthesis agents propose memory operations; code validates and stores them (section 3).

### Where role instructions come from

Every call receives explicitly built instructions. Nothing is picked up from the environment (section 4).

- **Solver:** the strategy's task instructions as developer instructions, and the strategy's prompt with the Python path filled in. The output must match `solver/answer.schema.json`.
- **Planner and implementer:** shared control-agent rules, the reference policy, the optimization policy, then the role file.
- **Targeted and review analysts and synthesis:** shared analysis instructions, the reference policy, the optimization policy, then the role file.
- **Pairwise analysis:** shared analysis instructions only.

The policy and role files are Markdown in [`src/financial_agent_harness_lab/optimizer/instructions/`](../src/financial_agent_harness_lab/optimizer/instructions/). Each starts with a version tag, and every call records the combined version. Output schemas are defined in code next to each role.

The [reference policy](../src/financial_agent_harness_lab/optimizer/instructions/reference-policy.md) tells agents how to treat the reference categories: verified references are the signal; open and mechanical-only references are not optimization targets. The [optimization policy](../src/financial_agent_harness_lab/optimizer/instructions/optimization-policy.md) asks for general changes over question-specific rules.

## 3. The controller

The controller runs plans. For a campaign it:

- **stages** the files each agent may read into a folder outside the repository;
- **launches** each call with its instructions, output schema and sandbox profile;
- **validates** every output before using it (below);
- **registers** a valid candidate as the next strategy `C<n>`, with its prompt, task instructions and intention;
- **evaluates** strategies with fresh solver runs and scores them with the fixed scorer;
- **compares and decides**: paired per-question comparison, mean verified-correct over full runs, the promotion rule from the plan;
- **enforces budgets** before every action;
- **records** every decision in `experiments.jsonl` and every memory change in `memory/changes.jsonl`;
- **saves state** before each step, so an interrupted session resumes without repeating work.

### Output checks

| Output | Checked for |
|---|---|
| Planner | A permitted action; runs, questions and strategies that exist in the campaign; only Train questions; affordable within the remaining budget. No question IDs or reference-answer numbers in hypothesis text. One retry with feedback. |
| Implementer | Only the permitted parts change; required elements of the solver contract present (`task.json`, the Python placeholder, `UNRESOLVED`, `brief_work`); length limits; not identical to an existing strategy; no question IDs or reference-answer numbers. Up to `implementation_attempts` tries. |
| Analyst finding | Correct question; each run diagnosed once; each citation verified. A finding counts as *established* only if all its citations verify. |
| Synthesis | Proposals rest on established findings; regression controls are questions the run answered correctly; no question IDs or reference answers in proposal text. |
| Memory operation | Valid kind and fields; evidence points to existing runs, Train questions, strategies or established findings of a Train session; a tested conclusion cites a session; revisions match the current version. |

A **citation check** confirms that a quoted passage exists exactly in the cited staged file, at the cited line or JSON location, within the agent's read scope. It proves the evidence was quoted correctly. It does not prove the diagnosis is right.

### Evaluation and promotion

- Each strategy run is scored per question by the fixed scorer (see [SCORING](SCORING.md)).
- Comparisons count **verified-correct** answers: questions with a verified reference. Open and mechanical-only questions are reported but do not decide.
- Under the full policy, the candidate's and the incumbent's mean verified-correct over their complete 60-question runs are compared. The gain decides: at least `min_promotion_gain` → accepted, zero or less → rejected, in between → inconclusive. An accepted result with fewer than `min_full_runs` runs on either side is downgraded to inconclusive.
- Under the screening policy, a matched subset decides whether a candidate earns full runs.
- Promotion updates the incumbent in `solver/strategies.json`. Rejected and inconclusive candidates stay registered with their runs and reasons.

### History and memory

Two kinds of knowledge are kept apart:

- **History** is generated on demand from the run packages: a run catalog, per-question outcomes across runs, and an evidence selection. It is rebuilt each time and is never a second source of truth.
- **Memory** is a short list of lessons written over time: observations, diagnoses, untested hypotheses and tested conclusions. Each lesson cites runs, questions, strategies or established findings. Lessons cannot cite other lessons, so memory never counts as independent evidence. Python validates every change and logs it.

## 4. Isolation and controlled execution

### Why

Agents optimize what they can see. An agent with access to Validation answers, reference answers in the wrong place, or the developer's own instructions could produce results that look good for the wrong reason. Isolation keeps each call to the information its role needs.

### Two Codex homes

The solver and the optimizer agents run under separate Codex homes, each with its own login. The optimizer home must differ from the solver home (which has processed Validation questions) and from the user's normal `~\.codex`. Neither may contain global instructions (`AGENTS.md`). The solver home's instruction files are re-checked before each attempt.

### What every call is denied

Every solver and agent call is launched with:

- **Windows sandbox** with an explicit profile: deny the whole file system by default, allow reading the minimum system files, the call's own input folder and the Python installation. Nothing is writable except the answer, which Codex writes through its output option.
- **No network for tools**, no web search, and no approval prompts.
- **No automatic context**: user configuration, rules, plugins, skills, MCP servers and project instruction files are switched off. The repository's `AGENTS.md` is for development assistants and never reaches a runtime agent.
- **A minimal environment**: an allowlist of Windows variables plus the Codex home.

Optimizer agents also have additional Codex features switched off (apps, browser and computer use, image generation, multi-agent, Codex memories and others).

### What each role can see

| | Solver | Planner | Implementer | Analysts | Synthesis |
|---|---|---|---|---|---|
| Question, tables and text | Own question | – | – | Selected questions | Via findings |
| Reference answers and reviews | – | – | – | Yes (Train) | Yes (Train)\* |
| Solver answers | Own | Yes, in the history overview | – | Yes | Yes\* |
| Solver traces (events, work) | Own | – | – | Yes | Targeted and review only |
| Scores and per-question outcomes | – | Yes | Decision records only | Yes | Yes |
| Strategies and their prompts | – | Yes | Parent and registry | Yes (targeted, review) | Yes (targeted, review) |
| Memory | – | If `memory.read` | If `memory.read` | If `memory.read` | If `memory.read` |
| Past campaigns | – | If configured | If configured | – | – |
| Validation | – | – | – | – | – |

\* Pairwise synthesis sees only the validated findings and summary facts, not the per-question files.

The planner and implementer never see reference answers, but the planner's history overview shows the answers of runs, including correct ones. Their text outputs are rejected if they contain a reference-answer number or a question ID.

### Checks around each call

- **Train only.** Plans reject Validation. Validation runs exist only through `solve.py` and are stored outside every campaign folder.
- **Leak scan.** Before a session starts and whenever agent inputs are staged, every staged path and file is scanned for Validation question IDs (and IDs of companion questions). Any hit blocks the session.
- **Sandbox probe (model-free).** Before agents run, a probe script runs under the exact same sandbox profile. It confirms the call can read its own inputs and Python, and cannot read the dataset files, the repository, other calls' inputs, Validation answers or the Codex login; cannot write anywhere; and has no network. Any failure blocks. `--security-probe` allows one live probe call when the model-free probe cannot run.
- **Integrity.** The dataset, scorer, solver files and run files are hashed before and after each analysis session; a change fails the session. Staged inputs are re-hashed on resume.
- **Solver preflight.** `check_setup.py` and every run check the Codex version and options, the login, and a sandbox canary (own folder readable, neighbouring folder not, own folder not writable).

## 5. Evidence and artifacts

### Run packages

Every solver run, from the controller or from `solve.py`, produces a self-checking package in `runs/<run-id>/`:

| File | Contents |
|---|---|
| `config.json`, `manifest.json` | Run ID, strategy, model, effort, dataset hash and question selection |
| `launch.template.json` | The exact launch command, with local paths replaced by placeholders |
| `solver/snapshots/<id>/` | The prompt, task instructions, answer schema and copies of the runner and scorer code used |
| `traces/<split>/<uid>/a00N/` | One folder per attempt: `task.json` (what the solver saw), the answer, the Codex event stream, stderr, the invocation and a receipt |
| `results.jsonl` | One line per question with its final result |
| `scores.json` | Scores per reference group, written when the run is complete |
| `token_usage.json` | Token counts |
| `evidence.json` | Hashes of everything above, linking the package together |

The **event stream** records what the solver observably did: commands, tool output, messages. It is not the model's hidden reasoning.

**Integrity.** Loading a package re-verifies every hash, the snapshot, each attempt receipt, the recorded model and effort, and re-derives results and scores. `optimize.py --verify-runs` does this for a whole campaign. Before each run the runner also checks that its own code, the snapshot and the runtime are unchanged.

**Retries and resume.** A question with an existing attempt is skipped on resume. The controller and `solve.py` make one automatic retry pass for failed attempts; `solve.py --retry-failed` retries immediately. Each retry is a new attempt folder.

**Withheld output.** An attempt file that contains something resembling a local path, an email address, a token or a key is not stored in the package. It is marked *withheld* and moved to a local folder (`RUN_ARTIFACTS_DIR\.withheld`), so packages can be shared without leaking machine details.

### Sessions

Each optimizer session has a folder in `sessions/` holding the frozen plan, `state.json`, `summary.md`, the staged-input manifest, every agent call (instructions, prompt, schema, events, last message, usage), and the outputs: findings, proposals, memory updates, comparisons, and per-iteration implementation records. [WORKFLOW](WORKFLOW.md#11-inspect-the-results) lists where to find each.

### What is shipped

New campaigns produce full, verifiable packages and sessions locally (Git-ignored). The published reference campaigns, `campaign_v1` and `campaign_v2`, ship in compact form: strategies, prompts, decisions, memory and plans. Their run packages and sessions are kept in a private archive, so their decisions and lessons cite runs that are not in this repository. Each historical package records a snapshot of the runner and scorer code it used. The current code differs from those snapshots, so a historical result is reproduced in design, not byte for byte.

## 6. Limitations

- **Windows only for live runs.** Isolation relies on the Codex CLI's native Windows sandbox. Offline checks, tests and scoring run anywhere.
- **The sandbox is Codex's.** The lab configures and probes it, but does not implement it. A change in Codex could change behaviour; the preflight and probes are there to catch that.
- **Codex needs the network.** Tools inside the sandbox have no network, but Codex itself connects to the model service.
- **Defined threat model.** The design prevents accidental and convenient access to forbidden data by agents. It is not a formal security proof, and not a defence against a compromised machine.
- **Residual leakage.** Leak checks look for question IDs and reference-answer numbers. Information can still pass in other forms, for example a paraphrased answer in a hypothesis.
- **Citations are not correctness.** A verified citation shows the quote exists, not that the conclusion drawn from it is right.
- **Single-agent solver.** Only the prompt and task instructions can change. Model configuration, orchestration and tools are reserved in the plan format but not implemented.

## 7. Code reference

Paths are relative to `src/financial_agent_harness_lab/` unless stated.

| Module | Job |
|---|---|
| `runtime.py` | Solver launch profile, preflight, sandbox canary, launch commands |
| `recording.py` | Captures one solver attempt and publishes its receipt |
| `run_format.py` | Run package format: header, snapshots, attempts, finalization, verification |
| `evidence.py` | Artifact hashing, safe paths and the withheld-content rule |
| `events.py` | Summaries of Codex event streams and token usage |
| `storage.py` | Atomic file writes for the runner |
| `optimizer/plan.py` | Plan parsing and validation for all modes |
| `optimizer/loop.py` | Campaign controller: plan, act, evaluate, decide, record, resume |
| `optimizer/controller.py` | Analysis sessions: staging, probes, analyst and synthesis calls, resume |
| `optimizer/roles.py` | Planner and implementer prompts, schemas and output checks |
| `optimizer/prompts.py` | Shared analysis instructions and pairwise prompts |
| `optimizer/targeted.py` | Targeted analysis: context, instruction composition, proposals, memory updates |
| `optimizer/review.py` | Candidate review analysis |
| `optimizer/findings.py`, `optimizer/citecheck.py` | Finding schemas and validation; citation checking |
| `optimizer/census.py` | Per-question comparison of runs and review selection |
| `optimizer/evaluation.py` | Run preparation, screening cohorts, comparisons and decisions |
| `optimizer/campaign.py` | Campaign folders, candidate registration, decision log, past campaigns |
| `optimizer/strategies.py` | Strategy intentions and lineage |
| `optimizer/history.py` | Generated Train history and evidence selection |
| `optimizer/memory.py` | Lesson store and its validation |
| `optimizer/staging.py` | Train-only staging and leak scan |
| `optimizer/isolation.py` | Optimizer sandbox profile, Codex home rules, staging location, probe |
| `optimizer/agent.py` | One sandboxed agent call, with logging |
| `optimizer/report.py`, `optimizer/files.py` | Reports and usage tables; atomic writes |
| `optimizer/instructions/` | Role instructions and shared policies |
| `scripts/run_solver.py` | The runner that executes solver tasks |
| `scripts/score.py`, `scripts/numerical_match.py` | The scorer and numeric matching |
| `scripts/optimize.py` | Optimizer command line |
| `scripts/solve.py`, `scripts/smoke_test.py` | Standalone runs and the smoke test |
| `scripts/check_setup.py` | Setup checks |
