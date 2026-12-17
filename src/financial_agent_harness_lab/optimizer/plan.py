"""Parse and validate versioned Markdown experiment plans with YAML frontmatter."""
from dataclasses import dataclass
import hashlib
import re

import yaml

MODEL_ALLOWLIST = ("gpt-6-luna", "gpt-6-sol")
EFFORTS = ("low", "medium", "high", "xhigh")
GROUPS = ("regression", "fix", "shared_incorrect", "shared_correct")
EXPERIMENT_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
TOP_KEYS = {"experiment_id", "mode", "campaign", "runs", "dataset", "split", "agent", "analysis"}
# Optional in pairwise plans, so existing plans keep their hashes and behaviour. `objective` and `approach`
# record the experiment intention (one line each); `memory` holds the independent read/write switches.
TOP_OPTIONAL = ("objective", "approach", "memory")
MEMORY_DEFAULTS = {"read": True, "write": True}
MAX_INTENTION = 300
AGENT_KEYS = {"model", "effort", "max_calls", "timeout_seconds"}
AGENT_OPTIONAL = {"concurrency": 1}  # absent in older plans, so their hashes and behaviour are unchanged
MAX_CONCURRENCY = 4
MAX_SOLVER_CONCURRENCY = 8  # simultaneous financial solver tasks (questions of one run package)
ANALYSIS_KEYS = {"review_groups", "max_deep_reviews", "sample_seed", "max_hypotheses"}
VALIDATION_REJECTION = ("split: validation is not available to the optimizer, which works on Train only; "
                        "retrospective Validation is evaluated separately by the trusted evaluator and never "
                        "feeds the analysis or optimization loop.")


class PlanError(ValueError):
    pass


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    keys = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in keys:
            raise PlanError(f"Duplicate plan key: {key}")
        keys.add(key)
    return loader.construct_mapping(node, deep=deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


@dataclass(frozen=True)
class Plan:
    experiment_id: str
    runs: tuple
    model: str
    effort: str
    max_calls: int
    timeout_seconds: int
    review_groups: dict
    max_deep_reviews: int
    sample_seed: int
    max_hypotheses: int
    concurrency: int  # UID reviews in flight at once; the synthesis always runs alone, after all reviews
    body: str
    raw: bytes
    sha256: str
    objective: str = None
    approach: str = None
    memory_read: bool = True
    memory_write: bool = True
    campaign: str = None

    mode = "analyze"

    @property
    def baseline(self):
        return self.runs[0]


TARGETED_KEYS = {"experiment_id", "mode", "campaign", "objective", "approach", "target_run", "uids", "dataset", "split",
                 "agent", "selection", "analysis"}
TARGETED_OPTIONAL = ("memory", "research_direction")
CAMPAIGN_NAME = re.compile(r"[a-z0-9][a-z0-9_]{0,31}")
ANY_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")  # campaign run IDs (the frozen runner's RUN_ID)
SELECTION_KEYS = {"max_successes", "max_controls"}
TARGETED_ANALYSIS_KEYS = {"max_proposals"}
UID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class TargetedPlan:
    """Targeted analysis of one target run's Train failures against historical evidence ."""
    experiment_id: str
    target_run: str
    uids: object  # "all" (every Train failure of the target) or a tuple of Train UIDs
    model: str
    effort: str
    max_calls: int
    timeout_seconds: int
    concurrency: int
    max_successes: int
    max_controls: int
    max_hypotheses: int  # maximum improvement proposals
    objective: str
    approach: str
    memory_read: bool
    memory_write: bool
    body: str
    raw: bytes
    sha256: str
    campaign: str = None
    research_direction: str = None
    mode = "targeted"

    @property
    def runs(self):
        return (self.target_run,)

    @property
    def baseline(self):
        return self.target_run


def _integer(value, name, low, high):
    if type(value) is not int or not low <= value <= high:
        raise PlanError(f"{name} must be an integer from {low} to {high}")
    return value


def _exact_keys(section, expected, name, optional=()):
    if not isinstance(section, dict):
        raise PlanError(f"{name} must be a mapping")
    unknown, missing = set(section) - expected - set(optional), expected - set(section)
    if unknown:
        raise PlanError(f"Unknown {name} keys: {', '.join(sorted(map(str, unknown)))}")
    if missing:
        raise PlanError(f"Missing {name} keys: {', '.join(sorted(missing))}")


def split_frontmatter(text):
    if not text.startswith("---\n"):
        raise PlanError("A plan must start with YAML frontmatter delimited by '---' lines")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise PlanError("Unterminated YAML frontmatter")
    return text[4:end], text[end + 5:]


def parse_plan(raw):
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise PlanError("Plan must be UTF-8 text") from exc
    header, body = split_frontmatter(text)
    try:
        settings = yaml.load(header, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as exc:
        raise PlanError(f"Invalid YAML frontmatter: {exc}") from exc
    if not isinstance(settings, dict):
        raise PlanError("Frontmatter must be a mapping")
    # Explain the Train-only boundary before generic key validation.
    if settings.get("split") == "validation":
        raise PlanError(VALIDATION_REJECTION)
    if settings.get("mode") == "targeted":
        return _parse_targeted(settings, body, raw)
    if settings.get("mode") == "review":
        return _parse_review(settings, body, raw)
    if settings.get("mode") in ("autonomous", "experiment"):
        return _parse_campaign_plan(settings, body, raw)
    _exact_keys(settings, TOP_KEYS, "plan", TOP_OPTIONAL)
    intention = {key: _intention(settings, key, required=False) for key in ("objective", "approach")}
    memory = _memory(settings)
    _common(settings)
    campaign = _campaign(settings)
    if settings["mode"] == "optimize":
        raise PlanError("mode: optimize is not implemented; use analyze, targeted, review, experiment or autonomous")
    if settings["mode"] != "analyze":
        raise PlanError("mode must be analyze, targeted, review, experiment or autonomous")
    runs = settings["runs"]
    if (not isinstance(runs, list) or len(runs) != 2 or len(set(runs)) != 2
            or not all(isinstance(r, str) and ANY_RUN_ID.fullmatch(r) for r in runs)):
        raise PlanError("runs must list exactly two distinct run IDs of the campaign, baseline first")
    agent = _agent(settings)
    analysis = settings["analysis"]
    _exact_keys(analysis, ANALYSIS_KEYS, "analysis")
    groups = analysis["review_groups"]
    _exact_keys(groups, set(GROUPS), "analysis.review_groups")
    for group, value in groups.items():
        if value != "all" and (type(value) is not int or value < 0):
            raise PlanError(f"analysis.review_groups.{group} must be 'all' or a non-negative integer")
    max_reviews = _integer(analysis["max_deep_reviews"], "analysis.max_deep_reviews", 1, 60)
    max_hypotheses = _integer(analysis["max_hypotheses"], "analysis.max_hypotheses", 1, 10)
    seed = _integer(analysis["sample_seed"], "analysis.sample_seed", 0, 2**31 - 1)
    max_calls, timeout, concurrency = agent["max_calls"], agent["timeout_seconds"], agent["concurrency"]
    if not body.strip():
        raise PlanError("The Markdown body must state the analysis objective")
    return Plan(settings["experiment_id"], tuple(runs), agent["model"], agent["effort"], max_calls, timeout,
                {g: groups[g] for g in GROUPS}, max_reviews, seed, max_hypotheses, concurrency, body.strip() + "\n",
                raw, hashlib.sha256(raw).hexdigest(), intention["objective"], intention["approach"],
                memory["read"], memory["write"], campaign)


def _intention(settings, key, required):
    value = settings.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or "\n" in value.strip() or len(value) > MAX_INTENTION:
        raise PlanError(f"{key} must be one line of 1-{MAX_INTENTION} characters")
    return value.strip()


def _memory(settings):
    memory = settings.get("memory", MEMORY_DEFAULTS)
    _exact_keys(memory, set(), "memory", MEMORY_DEFAULTS)
    memory = {**MEMORY_DEFAULTS, **memory}
    if not all(type(v) is bool for v in memory.values()):
        raise PlanError("memory.read and memory.write must be true or false")
    if memory["write"] and not memory["read"]:
        raise PlanError("memory.write requires memory.read: updates revise the memory version that was read")
    return memory


def _common(settings):
    if not isinstance(settings["experiment_id"], str) or not EXPERIMENT_ID.fullmatch(settings["experiment_id"]):
        raise PlanError("experiment_id must use lowercase letters, digits, '-' or '_' (max 48 characters)")
    if settings["dataset"] != "reviewed-v1":
        raise PlanError("dataset must be reviewed-v1")
    if settings["split"] != "train":
        raise PlanError("split must be train")


def _agent(settings):
    agent = settings["agent"]
    _exact_keys(agent, AGENT_KEYS, "agent", AGENT_OPTIONAL)
    if agent["model"] not in MODEL_ALLOWLIST:
        raise PlanError(f"agent.model must be one of: {', '.join(MODEL_ALLOWLIST)}")
    if agent["effort"] not in EFFORTS:
        raise PlanError(f"agent.effort must be one of: {', '.join(EFFORTS)}")
    return {"model": agent["model"], "effort": agent["effort"],
            "max_calls": _integer(agent["max_calls"], "agent.max_calls", 2, 100),
            "timeout_seconds": _integer(agent["timeout_seconds"], "agent.timeout_seconds", 60, 3600),
            "concurrency": _integer(agent.get("concurrency", AGENT_OPTIONAL["concurrency"]), "agent.concurrency",
                                    1, MAX_CONCURRENCY)}


def _parse_targeted(settings, body, raw):
    _exact_keys(settings, TARGETED_KEYS, "plan", TARGETED_OPTIONAL)
    _common(settings)
    objective, approach = (_intention(settings, key, required=True) for key in ("objective", "approach"))
    memory = _memory(settings)
    campaign = _campaign(settings)
    direction = _direction(settings)
    target = settings["target_run"]
    if not isinstance(target, str) or not ANY_RUN_ID.fullmatch(target):
        raise PlanError("target_run must be a run ID")
    uids = settings["uids"]
    if uids != "all" and (not isinstance(uids, list) or not uids or len(set(uids)) != len(uids)
                          or not all(isinstance(u, str) and UID.fullmatch(u) for u in uids)):
        raise PlanError("uids must be 'all' or a list of distinct 32-character Train UIDs")
    agent = _agent(settings)
    selection = settings["selection"]
    _exact_keys(selection, SELECTION_KEYS, "selection")
    analysis = settings["analysis"]
    _exact_keys(analysis, TARGETED_ANALYSIS_KEYS, "analysis")
    if not body.strip():
        raise PlanError("The Markdown body must state the analysis objective")
    return TargetedPlan(settings["experiment_id"], target, "all" if uids == "all" else tuple(uids),
                        agent["model"], agent["effort"], agent["max_calls"], agent["timeout_seconds"],
                        agent["concurrency"],
                        _integer(selection["max_successes"], "selection.max_successes", 0, 6),
                        _integer(selection["max_controls"], "selection.max_controls", 0, 4),
                        _integer(analysis["max_proposals"], "analysis.max_proposals", 0, 10),
                        objective, approach, memory["read"], memory["write"], body.strip() + "\n", raw,
                        hashlib.sha256(raw).hexdigest(), campaign, direction)


def load_plan(path):
    return parse_plan(path.read_bytes())


# ------------------------------------------------------------------------------------------- campaigns
MAX_DIRECTION = 600


def _campaign(settings):
    """The campaign folder name every plan names (experiments/campaigns/<name>)."""
    name = settings.get("campaign")
    if not isinstance(name, str) or not CAMPAIGN_NAME.fullmatch(name):
        raise PlanError("campaign must name a campaign: lowercase letters, digits or '_' (max 32 characters)")
    return name


def _direction(settings):
    """Optional research direction: guidance for the planner, never a fixed research sequence."""
    value = settings.get("research_direction")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_DIRECTION:
        raise PlanError(f"research_direction must be null or 1-{MAX_DIRECTION} characters")
    return " ".join(value.split())


REVIEW_KEYS = {"experiment_id", "mode", "campaign", "objective", "approach", "baseline_run", "candidate_runs",
               "reference_run", "uids", "decision", "dataset", "split", "agent", "analysis"}
DECISIONS = ("accepted", "rejected", "inconclusive")


@dataclass(frozen=True)
class ReviewPlan:
    """Analysis of one candidate evaluation (generated by the campaign controller after scoring).

    baseline_run is the fresh matched baseline, candidate_runs the candidate's runs (screening first),
    reference_run the incumbent's full run (historical observation; may equal null)."""
    experiment_id: str
    campaign: str
    baseline_run: str
    candidate_runs: tuple
    reference_run: object
    uids: tuple
    decision: dict
    model: str
    effort: str
    max_calls: int
    timeout_seconds: int
    concurrency: int
    max_hypotheses: int
    objective: str
    approach: str
    memory_read: bool
    memory_write: bool
    body: str
    raw: bytes
    sha256: str
    research_direction: str = None
    mode = "review"

    @property
    def runs(self):
        return (self.candidate_runs[0], self.baseline_run)

    @property
    def target_run(self):
        return self.candidate_runs[0]

    @property
    def baseline(self):
        return self.baseline_run


def _parse_review(settings, body, raw):
    _exact_keys(settings, REVIEW_KEYS, "plan", ("memory", "research_direction"))
    _common(settings)
    campaign = _campaign(settings)
    objective, approach = (_intention(settings, key, required=True) for key in ("objective", "approach"))
    memory = _memory(settings)
    runs = settings["candidate_runs"]
    if not isinstance(runs, list) or not runs or len(set(runs)) != len(runs):
        raise PlanError("candidate_runs must list distinct run IDs")
    reference = settings["reference_run"]
    for run in (settings["baseline_run"], *runs, *([reference] if reference is not None else [])):
        if not isinstance(run, str) or not ANY_RUN_ID.fullmatch(run):
            raise PlanError("baseline_run, candidate_runs and reference_run must be run IDs")
    uids = settings["uids"]
    if (not isinstance(uids, list) or not uids or len(set(uids)) != len(uids)
            or not all(isinstance(u, str) and UID.fullmatch(u) for u in uids)):
        raise PlanError("uids must list distinct 32-character Train UIDs")
    decision = settings["decision"]
    _exact_keys(decision, {"status", "reason"}, "decision")
    if decision["status"] not in DECISIONS or not isinstance(decision["reason"], str) or len(decision["reason"]) > 600:
        raise PlanError(f"decision.status must be one of {', '.join(DECISIONS)} with a reason of at most 600 characters")
    agent = _agent(settings)
    analysis = settings["analysis"]
    _exact_keys(analysis, TARGETED_ANALYSIS_KEYS, "analysis")
    return ReviewPlan(settings["experiment_id"], campaign, settings["baseline_run"], tuple(runs), reference,
                      tuple(uids), dict(decision), agent["model"], agent["effort"], agent["max_calls"],
                      agent["timeout_seconds"], agent["concurrency"],
                      _integer(analysis["max_proposals"], "analysis.max_proposals", 0, 10), objective, approach,
                      memory["read"], memory["write"], body.strip() + "\n", raw, hashlib.sha256(raw).hexdigest(),
                      _direction(settings))


CAMPAIGN_KEYS = {"experiment_id", "mode", "campaign", "dataset", "split", "objective",
                 "allowed_changes", "solver", "agent", "memory", "budget", "evaluation", "investigation"}
CAMPAIGN_OPTIONAL = ("baseline", "research_direction", "approach", "hypothesis")
ALLOWED_CHANGES = ("harness_prompt", "task_instructions", "model_configuration", "solver_orchestration", "tools")
IMPLEMENTED_CHANGES = ("harness_prompt", "task_instructions")
BUDGET_KEYS = {"max_iterations": (1, 50), "max_agent_calls": (2, 1000), "max_solver_tasks": (0, 5000),
               "max_full_evaluations": (0, 20), "patience": (1, 20)}
EVALUATION_KEYS = {"screening_controls": (0, 60), "max_screening_targets": (1, 60), "min_screening_gain": (1, 20),
                   "min_promotion_gain": (1, 20), "sample_seed": (0, 2**31 - 1), "max_review_questions": (1, 20),
                   "implementation_attempts": (1, 5)}
# Evaluation policy (optional, so existing plans keep their hashes and behaviour). `mode: full` evaluates every
# candidate on all Train questions; `screening` is campaign_v1's matched-screening flow. Absent: the campaign's
# `evaluation_mode` (campaign.json), else screening. min_full_runs / baseline_replicates default to 2 / 2 under
# full and 1 / 0 under screening (see loop.LoopContext.policy).
EVALUATION_MODES = ("full", "screening")
EVALUATION_OPTIONAL = {"min_full_runs": (1, 5), "baseline_replicates": (0, 5)}
INVESTIGATION_KEYS = {"max_questions": (1, 30), "max_proposals": (0, 10), "max_successes": (0, 6),
                      "max_controls": (0, 4)}
HYPOTHESIS_KEYS = {"title", "kind", "behaviour_change", "rationale"}
HYPOTHESIS_OPTIONAL = ("target_uids", "parent")
HYPOTHESIS_KINDS = ("exploitation", "exploration")


@dataclass(frozen=True)
class CampaignPlan:
    """A campaign workflow: `autonomous` (planner-driven loop) or `experiment` (one explicitly selected
    hypothesis, then stop). Both run through the same controller (optimizer/loop.py)."""
    mode: str
    experiment_id: str
    campaign: str
    baseline: str
    objective: str
    approach: str
    research_direction: str
    allowed_changes: dict
    solver_model: str
    solver_effort: str
    model: str
    effort: str
    timeout_seconds: int
    concurrency: int
    memory_read: bool
    memory_write: bool
    budget: dict
    evaluation: dict
    investigation: dict
    hypothesis: dict
    body: str
    raw: bytes
    sha256: str
    solver_concurrency: int = 1

    @property
    def runs(self):
        return (self.baseline,) if self.baseline else ()

    @property
    def max_calls(self):
        return self.budget["max_agent_calls"]


def _bounded(section, spec, name):
    _exact_keys(section, set(spec), name)
    return {key: _integer(section[key], f"{name}.{key}", *spec[key]) for key in spec}


def _evaluation(section):
    """Required screening/promotion settings plus the optional policy keys (added only when present)."""
    if not isinstance(section, dict):
        raise PlanError("evaluation must be a mapping")
    _exact_keys(section, set(EVALUATION_KEYS), "evaluation", ("mode", *EVALUATION_OPTIONAL))
    result = {key: _integer(section[key], f"evaluation.{key}", *EVALUATION_KEYS[key]) for key in EVALUATION_KEYS}
    if "mode" in section:
        if section["mode"] not in EVALUATION_MODES:
            raise PlanError(f"evaluation.mode must be one of {', '.join(EVALUATION_MODES)}")
        result["mode"] = section["mode"]
    for key, (low, high) in EVALUATION_OPTIONAL.items():
        if key in section:
            result[key] = _integer(section[key], f"evaluation.{key}", low, high)
    return result


def _parse_campaign_plan(settings, body, raw):
    mode = settings["mode"]
    _exact_keys(settings, CAMPAIGN_KEYS, "plan", CAMPAIGN_OPTIONAL)
    _common(settings)
    campaign = _campaign(settings)
    objective = _intention(settings, "objective", required=True)
    approach = _intention(settings, "approach", required=False)
    baseline = settings.get("baseline")  # optional: absent or null means the campaign's current incumbent
    if baseline is not None and (not isinstance(baseline, str) or not ANY_RUN_ID.fullmatch(baseline)):
        raise PlanError("baseline must be a run ID (or null for the current incumbent)")
    allowed = settings["allowed_changes"]
    _exact_keys(allowed, set(ALLOWED_CHANGES), "allowed_changes")
    if not all(type(v) is bool for v in allowed.values()):
        raise PlanError("allowed_changes values must be true or false")
    unsupported = [k for k in ALLOWED_CHANGES if allowed[k] and k not in IMPLEMENTED_CHANGES]
    if unsupported:
        raise PlanError(f"allowed_changes not supported yet (single-agent solver only): {', '.join(unsupported)}")
    if not any(allowed[k] for k in IMPLEMENTED_CHANGES):
        raise PlanError("allowed_changes must permit harness_prompt and/or task_instructions")
    solver = settings["solver"]
    _exact_keys(solver, {"model", "effort"}, "solver", ("concurrency",))
    if solver["model"] not in MODEL_ALLOWLIST or solver["effort"] not in EFFORTS:
        raise PlanError("solver.model and solver.effort must be an allowed model and effort")
    agent = settings["agent"]
    _exact_keys(agent, {"model", "effort", "timeout_seconds"}, "agent", AGENT_OPTIONAL)
    if agent["model"] not in MODEL_ALLOWLIST or agent["effort"] not in EFFORTS:
        raise PlanError("agent.model and agent.effort must be an allowed model and effort")
    memory = _memory(settings)
    budget = _bounded(settings["budget"], BUDGET_KEYS, "budget")
    evaluation = _evaluation(settings["evaluation"])
    investigation = _bounded(settings["investigation"], INVESTIGATION_KEYS, "investigation")
    hypothesis = settings.get("hypothesis")
    if mode == "experiment":
        if hypothesis is None:
            raise PlanError("mode: experiment requires an explicitly selected hypothesis")
        _exact_keys(hypothesis, HYPOTHESIS_KEYS, "hypothesis", HYPOTHESIS_OPTIONAL)
        if hypothesis["kind"] not in HYPOTHESIS_KINDS:
            raise PlanError(f"hypothesis.kind must be one of {', '.join(HYPOTHESIS_KINDS)}")
        for key in ("title", "behaviour_change", "rationale"):
            if not isinstance(hypothesis[key], str) or not hypothesis[key].strip() or len(hypothesis[key]) > 2000:
                raise PlanError(f"hypothesis.{key} must be 1-2000 characters")
        targets = hypothesis.get("target_uids", [])
        if not isinstance(targets, list) or not all(isinstance(u, str) and UID.fullmatch(u) for u in targets):
            raise PlanError("hypothesis.target_uids must list 32-character Train UIDs")
        hypothesis = {"title": hypothesis["title"].strip(), "kind": hypothesis["kind"],
                      "behaviour_change": hypothesis["behaviour_change"].strip(),
                      "rationale": hypothesis["rationale"].strip(), "target_uids": targets,
                      "parent": hypothesis.get("parent")}
    elif hypothesis is not None:
        raise PlanError("hypothesis is only used with mode: experiment; the autonomous planner chooses its own")
    if not body.strip():
        raise PlanError("The Markdown body must describe the campaign experiment")
    return CampaignPlan(mode, settings["experiment_id"], campaign, baseline, objective, approach,
                        _direction(settings), dict(allowed), solver["model"], solver["effort"], agent["model"],
                        agent["effort"], _integer(agent["timeout_seconds"], "agent.timeout_seconds", 60, 3600),
                        _integer(agent.get("concurrency", 1), "agent.concurrency", 1, MAX_CONCURRENCY),
                        memory["read"], memory["write"], budget, evaluation, investigation, hypothesis,
                        body.strip() + "\n", raw, hashlib.sha256(raw).hexdigest(),
                        solver_concurrency=_integer(solver.get("concurrency", 1), "solver.concurrency", 1,
                                                    MAX_SOLVER_CONCURRENCY))
