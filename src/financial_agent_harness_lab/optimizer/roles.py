"""Planner and implementation agents: schemas, prompts and deterministic validation of their outputs.

Both are Codex calls made by the campaign controller (optimizer/loop.py) on staged, read-only, Train-only
context. Neither sees reference answers or raw traces; neither writes files. The planner's history overview does
include the answers that past runs gave. The controller validates every
output against fixed rules (permitted actions and changes, budgets, leakage) before acting on it.
"""
import hashlib
import json
import re

from .findings import _nullable, _object, validate
from .prompts import file_inventory, python_usage
from .targeted import INSTRUCTIONS_DIR, instruction_file, instruction_text

ACTIONS = ("investigate", "experiment", "evaluate", "stop")
SOURCES = ("new", "proposal", "revision", "combination")
KINDS = ("exploitation", "exploration")
HEX = re.compile(r"\b[0-9a-f]{8,}\b")
NUMBER = re.compile(r"-?\d[\d,]*(?:\.\d+)?")
MAX_PROMPT, MAX_TASK = 6000, 3000
PLACEHOLDER = "{python_executable}"
REQUIRED_PROMPT_TERMS = ("task.json", PLACEHOLDER, "UNRESOLVED", "brief_work")


def control_instructions(role):
    """Common control-agent rules + reference-quality and optimization policies + the role file."""
    base = instruction_file("control-agent.md")
    return instruction_text(role, base=base)


HYPOTHESIS = _object({"title": {"type": "string"}, "kind": {"type": "string", "enum": list(KINDS)},
                      "behaviour_change": {"type": "string"}, "rationale": {"type": "string"}})
PLANNER_SCHEMA = _object({
    "assessment": {"type": "string"},
    "action": {"type": "string", "enum": list(ACTIONS)},
    "rationale": {"type": "string"},
    "investigate": _object({"run": _nullable("string"), "uids": {"type": "array", "items": {"type": "string"}},
                            "focus": {"type": "string"}}),
    "experiment": _object({"source": {"type": "string", "enum": list(SOURCES)}, "proposal_ref": _nullable("string"),
                           "parent": _nullable("string"), "hypothesis": HYPOTHESIS,
                           "target_uids": {"type": "array", "items": {"type": "string"}},
                           "control_uids": {"type": "array", "items": {"type": "string"}}}),
    "evaluate": _object({"strategy": _nullable("string"), "scope": {"type": "string", "enum": ["full", "screening"]},
                         "purpose": {"type": "string"}}),
    "stop": _object({"reason": {"type": "string"}}),
    "expected_benefit": {"type": "string"},
    "risks": {"type": "string"},
    "embedded_instructions_observed": {"type": "array", "items": {"type": "string"}},
})
IMPLEMENTER_SCHEMA = _object({
    "name": {"type": "string"}, "objective": {"type": "string"}, "approach": {"type": "string"},
    "prompt_text": {"type": "string"}, "task_instructions_text": {"type": "string"},
    "change_summary": {"type": "string"}, "expected_benefits": {"type": "string"},
    "regression_risks": {"type": "string"},
    "embedded_instructions_observed": {"type": "array", "items": {"type": "string"}},
})


# ------------------------------------------------------------------------------------------------ leakage
class LeakChecker:
    """Rejects text that names Train questions or their reference answers (hypotheses, candidate harnesses)."""

    def __init__(self, dataset):
        self.uids = {uid for split, uid in dataset if split == "train"}
        self.numbers = set()
        for (split, _), record in dataset.items():
            if split != "train":
                continue
            values = [record["qa"].get("answer"), record["review"].get("answer"),
                      *(a.get("answer") for a in record["review"].get("alternatives") or [])]
            for value in values:
                for match in NUMBER.findall(str(value) if value is not None else ""):
                    norm = self._norm(match)
                    if len(norm.replace("-", "").replace(".", "").lstrip("0")) >= 3:
                        self.numbers.add(norm)

    @staticmethod
    def _norm(text):
        text = text.replace(",", "")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text

    def problems(self, text):
        found = []
        if HEX.search(text.lower()):
            found.append("contains a hexadecimal identifier")
        numbers = {self._norm(m) for m in NUMBER.findall(text)}
        if numbers & self.numbers:
            found.append("contains a number equal to a Train reference answer: "
                         + ", ".join(sorted(numbers & self.numbers)[:3]))
        return found


def hypothesis_problems(hypothesis, leak):
    problems = []
    for key in ("title", "behaviour_change", "rationale"):
        value = hypothesis.get(key)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"hypothesis.{key} is empty")
        elif len(value) > 2000:
            problems.append(f"hypothesis.{key} is longer than 2000 characters")
        else:
            problems += [f"hypothesis.{key} {p}" for p in leak.problems(value)]
    if hypothesis.get("kind") not in KINDS:
        problems.append("hypothesis.kind must be exploitation or exploration")
    return problems


# ------------------------------------------------------------------------------------------------ planner
def planner_prompt(staging, python, plan, iteration, remaining, costs):
    return f"""# Task: choose the next research action of campaign {plan.campaign} (iteration {iteration})

Campaign objective: {plan.objective}
Research direction: {plan.research_direction or 'none - use your best judgment'}
Permitted changes: {', '.join(k for k, v in plan.allowed_changes.items() if v)} (model, effort, orchestration and
tools are fixed).

Remaining budget: {json.dumps(remaining)}
Cost of each action (upper bounds the controller reserves): {json.dumps(costs)}
An action the remaining budget cannot cover is rejected; choose `stop` when nothing useful is affordable.

Staged context (read-only; staging root {staging}):
{file_inventory(staging, ['planner'])}

Python for reading: {python_usage(python)}

Rules:
- Exactly one action. Fill the block of the chosen action; leave the other blocks with empty strings, empty
  lists and nulls.
- `investigate.run`: a run of this campaign (null = the incumbent's full run); `investigate.uids`: Train UIDs it
  answered incorrectly or not at all (empty = the controller chooses, verified references first).
- `experiment.parent`: a strategy of this campaign (null = the incumbent). `proposal_ref`: "<session>:<id>" when
  the hypothesis comes from hypotheses.json, else null. The hypothesis text must be general (no UIDs, answers,
  company names or figures); `target_uids` and `control_uids` may name Train UIDs to focus the cohort.
- `evaluate.strategy`: a strategy of this campaign.
"""


def planner_problems(output, campaign_strategies, runs, failures_of, leak):
    """Deterministic checks of a planner decision; budget checks are done by the controller."""
    errors = validate(PLANNER_SCHEMA, output)
    if errors:
        return errors[:8]
    action = output["action"]
    if action == "investigate":
        block = output["investigate"]
        run = block["run"]
        if run is not None and run not in runs:
            return [f"investigate.run {run} is not a run of this campaign"]
        failures = failures_of(run)
        if set(block["uids"]) - set(failures):
            return ["investigate.uids must be evaluated failures of the run"]
    if action == "experiment":
        block = output["experiment"]
        if block["parent"] is not None and block["parent"] not in campaign_strategies:
            return [f"experiment.parent {block['parent']} is not a strategy of this campaign"]
        problems = hypothesis_problems(block["hypothesis"], leak)
        if problems:
            return problems
        if set(block["target_uids"] + block["control_uids"]) - leak.uids:
            return ["experiment.target_uids and control_uids must be Train UIDs"]
    if action == "evaluate":
        if output["evaluate"]["strategy"] not in campaign_strategies:
            return ["evaluate.strategy must be a strategy of this campaign"]
    if action == "stop" and not output["stop"]["reason"].strip():
        return ["stop.reason is empty"]
    return []


# ------------------------------------------------------------------------------------------- implementer
def implementer_prompt(staging, python, plan, parent, hypothesis):
    allowed = {k: plan.allowed_changes[k] for k in ("harness_prompt", "task_instructions")}
    return f"""# Task: implement one hypothesis as a candidate harness (campaign {plan.campaign})

Parent strategy: {parent}
Hypothesis: {hypothesis['title']} ({hypothesis['kind']})
Permitted changes: {json.dumps(allowed)}

Staged context (read-only; staging root {staging}):
{file_inventory(staging, ['implement'])}

Python for reading: {python_usage(python)}

Limits: prompt_text at most {MAX_PROMPT} characters with the placeholder {PLACEHOLDER} exactly once;
task_instructions_text at most {MAX_TASK} characters; name at most 60 characters; objective one line of at most
300 characters; approach one line of at most 400 characters. Return complete texts, not diffs.
"""


def implementation_problems(output, parent_prompt, parent_task, allowed, leak, existing):
    """Deterministic checks of a candidate harness. `existing` holds (prompt_sha256, task_sha256) pairs."""
    errors = validate(IMPLEMENTER_SCHEMA, output)
    if errors:
        return errors[:8]
    problems = []
    prompt, task = output["prompt_text"], output["task_instructions_text"]
    if prompt.count(PLACEHOLDER) != 1:
        problems.append(f"prompt_text must contain {PLACEHOLDER} exactly once")
    missing = [t for t in REQUIRED_PROMPT_TERMS if t not in prompt]
    if missing:
        problems.append(f"prompt_text must keep the runtime contract ({', '.join(missing)} missing)")
    if len(prompt) > MAX_PROMPT or len(task) > MAX_TASK or not task.strip():
        problems.append("prompt_text or task_instructions_text is empty or too long")
    if not allowed["harness_prompt"] and prompt != parent_prompt:
        problems.append("the solver prompt may not change in this campaign")
    if not allowed["task_instructions"] and task != parent_task:
        problems.append("the task instructions may not change in this campaign")
    if prompt == parent_prompt and task == parent_task:
        problems.append("the candidate is identical to its parent")
    pair = (hashlib.sha256(prompt.encode()).hexdigest(), hashlib.sha256(task.encode()).hexdigest())
    if pair in existing:
        problems.append("the candidate is identical to an existing strategy")
    for key, limit in (("name", 60), ("objective", 300), ("approach", 400)):
        value = output[key]
        if not value.strip() or "\n" in value.strip() or len(value) > limit:
            problems.append(f"{key} must be one line of 1-{limit} characters")
    for key in ("prompt_text", "task_instructions_text", "name", "objective", "approach"):
        problems += [f"{key} {p}" for p in leak.problems(output[key])]
    return problems


def instructions_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


__all__ = ["ACTIONS", "PLANNER_SCHEMA", "IMPLEMENTER_SCHEMA", "LeakChecker", "control_instructions",
           "planner_prompt", "planner_problems", "implementer_prompt", "implementation_problems",
           "hypothesis_problems", "INSTRUCTIONS_DIR"]
