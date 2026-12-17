"""Independent optimization campaigns sharing one framework, dataset, scorer and agent policies.

Every campaign lives in one folder:

    experiments/campaigns/<name>/
      campaign.json          name, fixed solver and agent configuration, the seed it started from
      solver/                harnesses.json (campaign registry), harnesses/<H>.txt, task-instructions/<H>.txt,
                             strategies.json (intentions and incumbent)
      runs/                  the campaign's own run packages (canonical run-v1 format, frozen runner)
      plans/  sessions/  memory/  history/
      experiments.jsonl      append-only experiment decisions (accepted, rejected, inconclusive, failed)

A campaign starts from one seed harness (`init_campaign`): the default baseline in the repository's solver/
folder, a strategy of an earlier campaign (`<campaign>:<strategy>`) or a folder with your own prompt.txt and
task-instructions.txt. The seed becomes the campaign's strategy S1. No run is copied: the incumbent has no run
until the first loop iteration evaluates S1 on all Train questions.

A folder under experiments/campaigns that has solver/harnesses.json but no campaign.json is a reference
campaign: its strategies, memory, plans and experiment decisions can be read (as a seed or a past campaign) but
it takes no new runs or sessions.

Isolation is enforced where information is discovered: a campaign's history, selector, staging, memory,
plans, sessions and prior hypotheses are read only from its own folder. Nothing in another campaign is listed,
loaded or staged, with one opt-in exception: `past_campaigns` in campaign.json (set with --past-campaigns at
initialization) names earlier campaigns whose memory, experiment decisions and strategies are staged read-only
for the planner and implementation agents (`past_campaign_files`). Their runs, traces and sessions are never
staged, they are not evidence for this campaign's memory, and the agents' sandbox still denies their folders.

The shared root keeps the dataset, the frozen scorer and runner, the optimizer code, solver/answer.schema.json,
solver/launch.json and the default baseline. The frozen runner validates a run's harness against
`<registry root>/solver/harnesses.json` (run_format.check_run_header reads `run_format.ROOT`); `activated`
points that name at the campaign's folder while the campaign's runs are prepared, executed or loaded.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

from .. import run_format
from . import files, isolation
from score import ROOT

CAMPAIGNS_DIR = ROOT / "experiments" / "campaigns"
DEFAULT_SEED = "default"
DEFAULT_SOLVER = ROOT / "solver"  # the default baseline: harnesses/S1.txt and task-instructions/S1.txt
SEED_HARNESS = "S1"  # every campaign's seed strategy
FORMAT = "campaign-v1"
REGISTRY_FORMAT = "campaign-harnesses-v1"
NAME = re.compile(r"[a-z0-9][a-z0-9_]{0,31}")
HARNESS = re.compile(r"[A-Z][0-9]{1,3}")
CANDIDATE = re.compile(r"C([1-9][0-9]*)")
PLACEHOLDER = "{python_executable}"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(path):
    return json.loads(Path(path).read_bytes())


class Campaign:
    """Where one campaign's knowledge lives. Construct with `load(name)` (or `reference(name)` to read one)."""

    def __init__(self, name, root, config=None):
        self.name, self.root, self.config = name, Path(root), config or {}
        self.solver_dir = self.root / "solver"
        # Run packages and sessions hold deep paths; extended-length paths keep them below no limit.
        self.runs_dir = isolation.long_path(self.root / "runs")
        self.plans_dir, self.memory_dir = self.root / "plans", self.root / "memory"
        self.history_dir = self.root / "history"
        self.sessions_dir = isolation.long_path(self.root / "sessions")

    @property
    def experiments_log(self):
        return self.root / "experiments.jsonl"

    def past_campaigns(self):
        """Earlier campaigns this campaign's planner and implementation agents may read (optional, read-only)."""
        return list(self.config.get("past_campaigns") or [])

    def past_campaign_files(self):
        """Read-only copies of each past campaign's memory, experiment decisions and strategies (with exact
        prompts and task instructions), as (relative path, bytes) under past_campaigns/<name>/. Runs, traces and
        sessions are not included. Nothing in the past campaign is written."""
        from . import memory as mem, strategies as strat
        from .staging import dumps
        found = []
        for name in self.past_campaigns():
            past = reference(name, self.root.parent)
            base = f"past_campaigns/{name}"
            data = strat.load(past.solver_dir)
            found += [(f"{base}/memory.json", dumps(mem.snapshot(past.memory_dir))),
                      (f"{base}/experiments.json", dumps({"experiments": experiments(past)})),
                      (f"{base}/strategies.json", dumps(data))]
            for entry in data["strategies"]:
                harness = entry["strategy"]
                found += [(f"{base}/prompts/{harness}.txt", past.prompt_text(harness).encode("utf-8")),
                          (f"{base}/prompts/{harness}.task-instructions.txt",
                           past.task_instructions(harness).encode("utf-8"))]
        return found

    def run_folders(self):
        """Ordered {run_id: folder}: the campaign's own run packages by name."""
        folders = {}
        if self.runs_dir.is_dir():
            for path in sorted(self.runs_dir.iterdir(), key=lambda p: p.name):
                if path.is_dir() and not path.name.startswith(".") and (path / "evidence.json").is_file():
                    folders[path.name] = path
        return folders

    def run_dir(self, run_id):
        folders = self.run_folders()
        if run_id not in folders:
            raise ValueError(f"Run {run_id} is not part of campaign {self.name}")
        return folders[run_id]

    # -- solver material --------------------------------------------------------------------------------
    def registry(self):
        return _read(self.solver_dir / "harnesses.json")

    def prompt_text(self, harness):
        return (self.solver_dir / "harnesses" / f"{harness}.txt").read_text(encoding="utf-8")

    def task_instructions(self, harness):
        return (self.solver_dir / "task-instructions" / f"{harness}.txt").read_text(encoding="utf-8")

    def check(self):
        """Problems with the campaign's solver material and configuration (empty when consistent)."""
        errors = solver_problems(self.solver_dir)
        if self.config:
            agents, solver = self.config.get("agents"), self.config.get("solver")
            if not agents or set(agents) != {"model", "effort"}:
                errors.append("campaign.json must fix the optimizer agents' model and effort")
            if not solver or set(solver) != {"model", "effort"}:
                errors.append("campaign.json must fix the solver's model and effort")
            errors += past_campaign_problems(self.past_campaigns(), self.name, self.root.parent)
            if self.config.get("evaluation_mode", "screening") not in ("full", "screening"):
                errors.append("campaign.json evaluation_mode must be full or screening")
        return errors

    def check_fixed(self, *, agent=None, solver=None):
        """Problems when a plan's agent or solver (model, effort) differs from the campaign's fixed settings."""
        errors = []
        for label, given in (("agents", agent), ("solver", solver)):
            fixed = self.config.get(label) or {}
            if given is not None and tuple(given) != (fixed.get("model"), fixed.get("effort")):
                errors.append(f"{'agent' if label == 'agents' else label} must use the campaign's fixed "
                              f"configuration ({fixed.get('model')}, {fixed.get('effort')})")
        return errors

    def foreign_files(self):
        """Representative files of other campaigns (including reference campaigns), for sandbox denial probes:
        configuration, registry, strategy intentions and every harness prompt, memory and change log, plans,
        the results of every run package and the state and summary of every analysis session."""
        found = []
        if self.root.parent.is_dir():
            for folder in sorted(self.root.parent.iterdir()):
                if folder.is_dir() and folder.name != self.name and is_campaign_folder(folder):
                    found += [folder / "campaign.json", folder / "memory" / "lessons.json",
                              folder / "memory" / "changes.jsonl", folder / "solver" / "harnesses.json",
                              folder / "solver" / "strategies.json",
                              *sorted((folder / "solver" / "harnesses").glob("*.txt")),
                              *sorted((folder / "plans").glob("*.md"))]
                    for sub, names in (("runs", ("results.jsonl",)), ("sessions", ("state.json",
                                                                                     "analysis/summary.md"))):
                        if (folder / sub).is_dir():
                            found += [p / n for p in sorted((folder / sub).iterdir())
                                      if p.is_dir() and not p.name.startswith(".") for n in names]
        return [p for p in found if p.is_file()]


def is_campaign_folder(folder):
    """A campaign (campaign.json) or a reference campaign (solver/harnesses.json only)."""
    return (Path(folder) / "campaign.json").is_file() or (Path(folder) / "solver" / "harnesses.json").is_file()


def solver_problems(solver_dir):
    """Problems with a campaign-format solver folder: registry, prompts, task instructions, strategies."""
    from . import strategies as strat
    errors = []
    registry = _read(solver_dir / "harnesses.json")
    if registry.get("format") != REGISTRY_FORMAT:
        errors.append(f"{solver_dir / 'harnesses.json'} is not a {REGISTRY_FORMAT} registry")
        return errors
    for harness, entry in registry["harnesses"].items():
        prompt_path = solver_dir / "harnesses" / f"{harness}.txt"
        instructions_path = solver_dir / "task-instructions" / f"{harness}.txt"
        if not (prompt_path.is_file() and instructions_path.is_file()):
            errors.append(f"{harness}: prompt or task instructions missing")
            continue
        prompt = prompt_path.read_bytes()
        if sha(prompt) != entry["prompt_sha256"]:
            errors.append(f"{harness}: prompt file differs from the registry")
        if prompt.decode("utf-8").count(PLACEHOLDER) != 1:
            errors.append(f"{harness}: prompt must contain {PLACEHOLDER} exactly once")
        if sha(instructions_path.read_bytes()) != entry["task_instructions_sha256"]:
            errors.append(f"{harness}: task instructions differ from the registry")
    try:
        strat.load(solver_dir)
    except ValueError as exc:
        errors.append(str(exc))
    return errors


def load(name, campaigns_dir=None):
    """A campaign folder under experiments/campaigns (with campaign.json)."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError(f"Invalid campaign name: {name!r}")
    root = Path(campaigns_dir or CAMPAIGNS_DIR) / name
    if not (root / "campaign.json").is_file():
        hint = " (a reference campaign: use it as a seed or past campaign)" if is_campaign_folder(root) else ""
        raise ValueError(f"Campaign not found: {root}{hint}")
    config = _read(root / "campaign.json")
    if config.get("format") != FORMAT or config.get("name") != name:
        raise ValueError(f"{root / 'campaign.json'} is not a {FORMAT} file for {name}")
    return Campaign(name, root, config)


def reference(name, campaigns_dir=None):
    """Any campaign folder for reading (strategies, prompts, memory, experiment decisions); campaign.json is
    optional, so published reference campaigns without runs can be read too."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError(f"Invalid campaign name: {name!r}")
    root = Path(campaigns_dir or CAMPAIGNS_DIR) / name
    if (root / "campaign.json").is_file():
        return load(name, campaigns_dir)
    if not is_campaign_folder(root):
        raise ValueError(f"Campaign not found: {root}")
    return Campaign(name, root)


def past_campaign_problems(names, own, campaigns_dir):
    """Problems with a `past_campaigns` list: names must be other existing (or reference) campaigns."""
    if not isinstance(names, list):
        return ["past_campaigns must be a list of campaign names"]
    errors = []
    for name in names:
        if not isinstance(name, str) or not NAME.fullmatch(name):
            errors.append(f"past campaign {name!r} is not a campaign name")
        elif name == own:
            errors.append(f"past campaign {name} is the campaign itself")
        elif not is_campaign_folder(Path(campaigns_dir) / name):
            errors.append(f"past campaign {name} not found")
    if len(set(map(str, names))) != len(names):
        errors.append("past_campaigns lists a campaign twice")
    return errors


def list_campaigns(campaigns_dir=None):
    """Names of the campaigns (folders with campaign.json); reference campaigns are not listed."""
    root = Path(campaigns_dir or CAMPAIGNS_DIR)
    if not root.is_dir():
        return []
    return [p.name for p in sorted(root.iterdir()) if (p / "campaign.json").is_file()]


def list_references(campaigns_dir=None):
    """Names of the reference campaigns (solver material without campaign.json)."""
    root = Path(campaigns_dir or CAMPAIGNS_DIR)
    if not root.is_dir():
        return []
    return [p.name for p in sorted(root.iterdir())
            if not (p / "campaign.json").is_file() and (p / "solver" / "harnesses.json").is_file()]


_ACTIVE = []


@contextmanager
def activated(campaign):
    """Point the frozen run-header check at the campaign registry (re-entrant)."""
    if campaign is None:
        yield
        return
    _ACTIVE.append(run_format.ROOT)
    run_format.ROOT = campaign.root
    try:
        yield
    finally:
        run_format.ROOT = _ACTIVE.pop()


def load_packages(campaign, dataset, runs=None):
    from ..run_format import load_run
    folders = campaign.run_folders()
    with activated(campaign):
        return {run: load_run(folders[run], dataset) for run in (runs or folders)}


# ----------------------------------------------------------------------------------------- initialization
def resolve_seed(seed, campaigns_dir=None):
    """The seed harness of a new campaign as a dict: label, prompt and task-instruction bytes, name, objective,
    approach and source. `seed` is "default" (the repository's solver/ folder), "<campaign>:<strategy>" or a
    folder holding prompt.txt and task-instructions.txt (optional harness.json: name, objective, approach)."""
    from . import strategies as strat
    seed = seed or DEFAULT_SEED
    if seed == DEFAULT_SEED or (":" in seed and not Path(seed).exists()):
        if seed == DEFAULT_SEED:
            solver_dir, harness, label = DEFAULT_SOLVER, SEED_HARNESS, DEFAULT_SEED
        else:
            name, harness = seed.split(":", 1)
            if not HARNESS.fullmatch(harness):
                raise ValueError(f"Invalid strategy in seed {seed!r}")
            solver_dir, label = reference(name, campaigns_dir).solver_dir, f"{name}:{harness}"
        problems = solver_problems(solver_dir)
        if problems:
            raise ValueError(f"Seed {label} is inconsistent: " + "; ".join(problems))
        registry = _read(solver_dir / "harnesses.json")
        if harness not in registry["harnesses"]:
            raise ValueError(f"Seed {label}: unknown strategy (registered: {', '.join(registry['harnesses'])})")
        entry = next(e for e in strat.load(solver_dir)["strategies"] if e["strategy"] == harness)
        return {"label": label, "prompt": (solver_dir / "harnesses" / f"{harness}.txt").read_bytes(),
                "instructions": (solver_dir / "task-instructions" / f"{harness}.txt").read_bytes(),
                "name": registry["harnesses"][harness]["name"], "objective": entry["objective"],
                "approach": entry["approach"], "source": {"seed": label, "strategy": harness}}
    folder = Path(seed)
    if not folder.is_dir():
        raise ValueError(f"Seed {seed!r} is not 'default', '<campaign>:<strategy>' or a folder")
    for needed in ("prompt.txt", "task-instructions.txt"):
        if not (folder / needed).is_file():
            raise ValueError(f"Seed folder {folder} needs {needed}")
    meta = _read(folder / "harness.json") if (folder / "harness.json").is_file() else {}
    unknown = set(meta) - {"name", "objective", "approach"}
    if unknown:
        raise ValueError(f"{folder / 'harness.json'}: unknown keys {sorted(unknown)}")
    return {"label": f"folder:{folder.name}", "prompt": (folder / "prompt.txt").read_bytes(),
            "instructions": (folder / "task-instructions.txt").read_bytes(),
            "name": meta.get("name", "Custom baseline"),
            "objective": meta.get("objective", "Baseline harness supplied for this campaign."),
            "approach": meta.get("approach", "See the harness prompt and task instructions."),
            "source": {"seed": f"folder:{folder.name}", "strategy": None}}


def init_campaign(name, seed=DEFAULT_SEED, *, description, solver_model, solver_effort, agent_model,
                  agent_effort, campaigns_dir=None, created=None, past_campaigns=(), evaluation_mode=None):
    """Create a clean campaign whose only strategy, S1, is an exact copy of the seed harness (prompt and task
    instructions), with fixed solver and agent configurations and empty memory, history and runs.
    `past_campaigns` optionally names earlier campaigns the agents may read (nothing is copied from them)."""
    from . import strategies as strat
    from .plan import EFFORTS, MODEL_ALLOWLIST
    if not NAME.fullmatch(name or ""):
        raise ValueError("Campaign names use lowercase letters, digits and '_' (max 32 characters)")
    root = Path(campaigns_dir or CAMPAIGNS_DIR) / name
    if root.exists():
        raise ValueError(f"Campaign already exists: {root}")
    for label, model, effort in (("solver", solver_model, solver_effort), ("agent", agent_model, agent_effort)):
        if model not in MODEL_ALLOWLIST or effort not in EFFORTS:
            raise ValueError(f"{label} model must be one of {', '.join(MODEL_ALLOWLIST)} and effort one of "
                             f"{', '.join(EFFORTS)}")
    past_campaigns = list(past_campaigns or [])
    if evaluation_mode not in (None, "full", "screening"):
        raise ValueError("evaluation_mode must be full or screening")
    problems = past_campaign_problems(past_campaigns, name, root.parent)
    if problems:
        raise ValueError("; ".join(problems))
    source = resolve_seed(seed, root.parent)
    prompt, instructions = source["prompt"], source["instructions"]
    if prompt.decode("utf-8").count(PLACEHOLDER) != 1:
        raise ValueError(f"The seed prompt must contain {PLACEHOLDER} exactly once")
    for key in ("name", "objective", "approach"):
        text = source[key]
        if not isinstance(text, str) or not text.strip() or "\n" in text:
            raise ValueError(f"The seed {key} must be one line of text")
    schema = (DEFAULT_SOLVER / "answer.schema.json").read_bytes()
    stamp = created or now()
    harness = SEED_HARNESS
    staging = root.parent / f".init-{name}-{os.urandom(3).hex()}"
    try:
        (staging / "solver" / "harnesses").mkdir(parents=True)
        (staging / "solver" / "task-instructions").mkdir()
        for sub in ("runs", "plans", "memory"):
            (staging / sub).mkdir()
        (staging / "solver" / "harnesses" / f"{harness}.txt").write_bytes(prompt)
        (staging / "solver" / "task-instructions" / f"{harness}.txt").write_bytes(instructions)
        files.atomic_json(staging / "solver" / "harnesses.json", {
            "format": REGISTRY_FORMAT,
            "harnesses": {harness: {"name": source["name"], "prompt_sha256": sha(prompt),
                                    "task_instructions_sha256": sha(instructions),
                                    "origin": {"imported_from": source["label"], "created": stamp}}},
            "schema_sha256": sha(schema)})
        files.atomic_json(staging / "solver" / "strategies.json", {
            "format": strat.FORMAT,
            "description": f"Strategy intentions of campaign {name}. The seed strategy keeps its original "
                           "objective; candidates are added by the campaign controller.",
            "incumbent": {"run": None, "note": f"Seed {source['label']}; the first loop iteration evaluates "
                                               f"{harness} on all Train questions."},
            "strategies": [{"strategy": harness, "name": source["name"], "prompt_sha256": sha(prompt),
                            "based_on": None, "based_on_evidence": "unknown", "objective": source["objective"],
                            "approach": source["approach"], "historical_name": None, "sources": [],
                            "notes": f"Copied unchanged from seed {source['label']}."}]})
        files.atomic_json(staging / "memory" / "lessons.json", {"format": "lessons-v1", "lessons": []})
        (staging / "memory" / "changes.jsonl").write_bytes(b"")
        (staging / "experiments.jsonl").write_bytes(b"")
        files.atomic_json(staging / "campaign.json", {
            "format": FORMAT, "name": name, "description": description, "created": stamp,
            "dataset": "reviewed-v1", "split": "train",
            "solver": {"model": solver_model, "effort": solver_effort},
            "agents": {"model": agent_model, "effort": agent_effort},
            "initialized_from": {**source["source"], "prompt_sha256": sha(prompt),
                                 "task_instructions_sha256": sha(instructions)},
            **({"past_campaigns": past_campaigns} if past_campaigns else {}),
            **({"evaluation_mode": evaluation_mode} if evaluation_mode else {})})
        files._retry(lambda: staging.rename(root))  # a sync or indexing process may hold the new folder
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    campaign = load(name, campaigns_dir)
    problems = campaign.check()
    if problems:
        raise ValueError("New campaign is inconsistent: " + "; ".join(problems))
    return campaign


# ----------------------------------------------------------------------------------------- candidates
def register_candidate(campaign, *, parent, name, prompt, task_instructions, objective, approach, notes, origin):
    """Add one candidate harness to the campaign registry and strategy intentions; returns its ID.

    Idempotent per `origin` (e.g. session and iteration): resuming after a crash returns the same ID."""
    registry = campaign.registry()
    for harness, entry in registry["harnesses"].items():
        if entry.get("origin", {}).get("key") == origin:
            return harness
    if parent not in registry["harnesses"]:
        raise ValueError(f"Unknown parent strategy {parent}")
    if prompt.count(PLACEHOLDER) != 1:
        raise ValueError(f"The candidate prompt must contain {PLACEHOLDER} exactly once")
    prompt_bytes, instruction_bytes = prompt.encode("utf-8"), task_instructions.encode("utf-8")
    for harness, entry in registry["harnesses"].items():
        if (entry["prompt_sha256"], entry["task_instructions_sha256"]) == (sha(prompt_bytes), sha(instruction_bytes)):
            raise ValueError(f"The candidate is identical to {harness}")
    used = [int(m.group(1)) for h in registry["harnesses"] if (m := CANDIDATE.fullmatch(h))]
    harness = f"C{max(used, default=0) + 1}"
    (campaign.solver_dir / "harnesses" / f"{harness}.txt").write_bytes(prompt_bytes)
    (campaign.solver_dir / "task-instructions" / f"{harness}.txt").write_bytes(instruction_bytes)
    registry["harnesses"][harness] = {"name": name, "prompt_sha256": sha(prompt_bytes),
                                      "task_instructions_sha256": sha(instruction_bytes),
                                      "origin": {"key": origin, "parent": parent, "created": now()}}
    strategies = _read(campaign.solver_dir / "strategies.json")
    strategies["strategies"].append({"strategy": harness, "name": name, "prompt_sha256": sha(prompt_bytes),
                                     "based_on": parent, "based_on_evidence": "both", "objective": objective,
                                     "approach": approach, "historical_name": None, "sources": [],
                                     "notes": notes})
    files.atomic_json(campaign.solver_dir / "harnesses.json", registry)
    files.atomic_json(campaign.solver_dir / "strategies.json", strategies)
    errors = campaign.check()
    if errors:
        raise ValueError("Candidate registration left the campaign inconsistent: " + "; ".join(errors))
    return harness


def update_strategy_note(campaign, harness, note):
    """Append a one-line status note (e.g. the experiment decision) to a strategy intention."""
    from . import strategies as strat
    path = campaign.solver_dir / "strategies.json"
    data = _read(path)
    entry = next(e for e in data["strategies"] if e["strategy"] == harness)
    text = " ".join(f"{entry['notes'] or ''} {note}".split())
    entry["notes"] = text if len(text) <= strat.MAX_NOTES else "…" + text[-(strat.MAX_NOTES - 1):]
    files.atomic_json(path, data)


def set_incumbent(campaign, run, note):
    path = campaign.solver_dir / "strategies.json"
    data = _read(path)
    data["incumbent"] = {"run": run, "note": note}
    files.atomic_json(path, data)


def incumbent(campaign):
    return _read(campaign.solver_dir / "strategies.json")["incumbent"]


def experiments(campaign):
    path = campaign.experiments_log
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def record_experiment(campaign, entry):
    """Append one decision record unless an entry with the same key exists (idempotent on resume)."""
    if any(e.get("key") == entry["key"] for e in experiments(campaign)):
        return False
    with open(campaign.experiments_log, "a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return True


def experiments_markdown(entries):
    lines = ["", "## Campaign experiments (decisions)", ""]
    if not entries:
        return lines + ["No candidate has been evaluated in this campaign yet."]
    lines += ["| # | Candidate | Parent | Kind | Hypothesis | Screening (verified net) | Full Train | Decision |",
              "|---:|---|---|---|---|---|---|---|"]
    for i, e in enumerate(entries, 1):
        screen = e.get("screening") or {}
        full = e.get("full") or {}
        lines.append(f"| {i} | {e.get('candidate') or '-'} | {e.get('parent') or '-'} | {e.get('kind') or '-'} | "
                     f"{e.get('title') or '-'} | {screen.get('verified_net', '-')} | "
                     f"{full.get('summary', '-')} | **{e['decision']}**: {e.get('reason', '')} |")
    return lines
