"""Long-running campaign controller (plan modes `autonomous` and `experiment`).

One loop session runs research iterations inside one campaign until a stop condition holds:

    plan (planner agent, or the plan's explicit hypothesis)  ->  one action:
      investigate  targeted analysis session (analysts + synthesis -> proposals, memory updates)
      experiment   implementation agent -> registered candidate -> matched screening runs (fresh baseline and
                   candidate) -> deterministic comparison and decision -> full Train gate when the screening
                   gain is clear -> promotion decision -> decision record -> candidate review session
                   (analysts + synthesis -> tested conclusion and follow-up hypotheses in memory)
      evaluate     fresh runs of an existing strategy (full gate of a candidate, or incumbent stability)
      stop

A campaign whose incumbent has no run yet (a new campaign) starts with a controller iteration that evaluates the
seed strategy on all Train questions; that run becomes the incumbent.

Python decides what runs: it validates every agent output, enforces the permitted changes, isolation,
budgets (agent calls, solver tasks, full evaluations, iterations) and the evaluation and promotion rules, and
records every step in state.json before acting, so an interrupted session resumes without repeating work.
Sub-sessions are ordinary analysis sessions in the campaign's sessions folder (controller.py).
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil

from . import campaign as camp, controller, evaluation as ev, history as hist, isolation, memory as mem
from . import roles, strategies as strat
from .agent import run_call
from .files import atomic_bytes, atomic_json
from .plan import parse_plan
from .report import _usage, usage_table
from .staging import dumps, forbidden_uids, scan
from .targeted import prior_hypotheses
from score import load_dataset

FORMAT = "campaign-session-v1"
DONE = "done"
VERIFIED = ev.VERIFIED
STOP_FILE = "STOP"


def utc_stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%Sz")


def read_json(path):
    return json.loads(Path(path).read_bytes())


class Blocked(controller.Blocked):
    pass


# ------------------------------------------------------------------------------------------------ context
class LoopContext:
    """Plan, campaign and derived settings of one loop session (no model calls)."""

    def __init__(self, plan, campaign=None, dataset=None, roots=None):
        self.plan = plan
        self.campaign = campaign or camp.load(plan.campaign)
        self.dataset = dataset or load_dataset()
        sessions, staging = roots or (self.campaign.sessions_dir, isolation.staging_root())
        self.sessions_root, self.staging_root = Path(sessions), Path(staging)
        self.leak = roles.LeakChecker(self.dataset)
        problems = self.campaign.check()
        if problems:
            raise ValueError("Campaign is inconsistent: " + "; ".join(problems))
        # Solver and optimizer-agent models are fixed per campaign; every sub-plan inherits this plan's agent block.
        problems = self.campaign.check_fixed(agent=(plan.model, plan.effort),
                                             solver=(plan.solver_model, plan.solver_effort))
        if problems:
            raise ValueError("; ".join(problems))
        self.policy = evaluation_policy(plan, self.campaign)

    def view(self):
        """(history, packages) of the campaign as it is now."""
        packages = camp.load_packages(self.campaign, self.dataset)
        folders = self.campaign.run_folders()
        history = hist.build_history(self.dataset, folders, list(folders), packages)
        return history, packages

    def forbidden(self):
        return forbidden_uids(self.dataset, list(self.campaign.run_folders().values()))

    def strategies(self):
        return strat.load(self.campaign.solver_dir)

    def costs(self):
        e, i = self.plan.evaluation, self.plan.investigation
        review = e["max_review_questions"] + 3
        screening = 2 * (e["max_screening_targets"] + e["screening_controls"])
        costs = {"planner": {"agent_calls": 2},
                 "investigate": {"agent_calls": i["max_questions"] + 3},
                 "experiment": {"agent_calls": e["implementation_attempts"] + review, "solver_tasks": screening,
                                "then_if_screening_passes": {"solver_tasks": ev.FULL_TRAIN, "full_evaluations": 1}},
                 "evaluate_full": {"agent_calls": review, "solver_tasks": ev.FULL_TRAIN, "full_evaluations": 1},
                 "evaluate_screening": {"agent_calls": review, "solver_tasks": screening}}
        if self.policy["mode"] == "full":
            extra = self.policy["min_full_runs"] - 1
            costs["experiment"] = {"agent_calls": e["implementation_attempts"] + review,
                                   "solver_tasks": ev.FULL_TRAIN, "full_evaluations": 1,
                                   "then_if_first_run_gains": {"solver_tasks": extra * ev.FULL_TRAIN,
                                                               "full_evaluations": extra}}
        return costs


def evaluation_policy(plan, campaign):
    """Effective evaluation policy: the plan's evaluation.mode, else the campaign's evaluation_mode, else
    screening (campaign_v1 behaviour). Full: every candidate on all Train questions, replicated before promotion,
    compared with fresh incumbent runs only."""
    e = plan.evaluation
    mode = e.get("mode") or campaign.config.get("evaluation_mode") or "screening"
    full = mode == "full"
    return {"mode": mode, "min_full_runs": e.get("min_full_runs", 2 if full else 1),
            "baseline_replicates": e.get("baseline_replicates", 2 if full else 0), "fresh_incumbent_only": full}


def incumbent_of(lctx, history):
    """{"run", "harness"} of the campaign incumbent; run is None until the seed strategy has a full Train run."""
    run = camp.incumbent(lctx.campaign)["run"]
    if run is None:
        return {"run": None, "harness": camp.SEED_HARNESS}
    entry = next((r for r in history["runs"] if r["run_id"] == run), None)
    if entry is None or entry["package_state"] != "complete" or entry["train"]["selected"] != ev.FULL_TRAIN:
        raise ValueError(f"The incumbent run {run} must be a complete full Train run of this campaign")
    return {"run": run, "harness": entry["harness"]}


# ------------------------------------------------------------------------------------------------ session
def new_state(session_id, lctx, incumbent):
    p = lctx.plan
    return {"format": FORMAT, "session_id": session_id, "campaign": lctx.campaign.name, "mode": p.mode,
            "experiment_id": p.experiment_id, "plan_sha256": p.sha256, "created_at": utc_stamp(),
            "status": "created", "stop_reason": None, "incumbent": incumbent, "initial_incumbent": incumbent,
            "limits": p.budget, "iterations": [], "calls": [], "messages": [], "no_promotion_streak": 0}


@contextmanager
def campaign_lock(campaign, holder):
    """One running loop session per campaign (run numbers, registry and incumbent are campaign-wide)."""
    path = campaign.root / ".loop.lock"
    try:
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise Blocked(f"Campaign {campaign.name} is busy: {path.read_text(encoding='utf-8', errors='replace')!r}. "
                      f"Remove {path} only if that session is no longer running.") from None
    try:
        os.write(handle, holder.encode("utf-8"))
        os.close(handle)
        yield
    finally:
        Path(path).unlink(missing_ok=True)


def create(plan_path, *, campaign=None, dataset=None, roots=None):
    raw = Path(plan_path).read_bytes()
    plan = parse_plan(raw)
    if plan.mode not in ("autonomous", "experiment"):
        raise ValueError("Not a campaign plan (mode autonomous or experiment)")
    lctx = LoopContext(plan, campaign, dataset, roots)
    history, _ = lctx.view()
    incumbent = incumbent_of(lctx, history)
    if plan.baseline is not None and plan.baseline != incumbent["run"]:
        raise ValueError(f"baseline {plan.baseline} is not the campaign incumbent ({incumbent['run']})")
    session_id = f"{plan.experiment_id}-{utc_stamp()}-{os.urandom(3).hex()}"
    directory = lctx.sessions_root / session_id
    directory.mkdir(parents=True)
    atomic_bytes(directory / "plan.md", raw)
    atomic_bytes(directory / "plan.sha256", (plan.sha256 + "\n").encode())
    session = controller.Session(directory)
    session.save(new_state(session_id, lctx, incumbent))
    return session, lctx


def open_(reference, *, campaign=None, dataset=None, roots=None):
    path = Path(reference)
    if not (path.is_absolute() or len(path.parts) > 1):
        if campaign is None:
            raise ValueError("Give the session path, or --campaign with a session ID")
        path = (roots[0] if roots else campaign.sessions_dir) / reference
    directory = isolation.long_path(path) if path.is_absolute() else path
    if not (directory / "state.json").is_file():
        raise ValueError(f"Session not found: {directory}")
    raw = (directory / "plan.md").read_bytes()
    plan = parse_plan(raw)
    if plan.sha256 != (directory / "plan.sha256").read_text(encoding="utf-8").strip():
        raise Blocked("Frozen plan copy changed")
    lctx = LoopContext(plan, campaign, dataset, roots or (directory.parent, isolation.staging_root()))
    return controller.Session(directory), lctx


def is_campaign_session(directory):
    path = Path(directory) / "state.json"
    return path.is_file() and read_json(path).get("format") == FORMAT


# ------------------------------------------------------------------------------------------------- budget
def usage(state, lctx):
    """Resources used so far, derived from the records (robust to interruption and resume)."""
    agent = len(state["calls"])
    tasks = full = 0
    for it in state["iterations"]:
        for sid in it.get("sessions", []):
            path = lctx.sessions_root / sid / "state.json"
            if path.is_file():
                agent += read_json(path)["budget"]["calls_started"]
        for run, info in it.get("runs", {}).items():
            folder = lctx.campaign.runs_dir / run
            if (folder / "evidence.json").is_file():
                tasks += len(read_json(folder / "evidence.json").get("attempts", []))
            full += info.get("full", False)
    return {"agent_calls": agent, "solver_tasks": tasks, "full_evaluations": full,
            "iterations": len(state["iterations"])}


def remaining(state, lctx):
    used, limits = usage(state, lctx), state["limits"]
    return {"agent_calls": limits["max_agent_calls"] - used["agent_calls"],
            "solver_tasks": limits["max_solver_tasks"] - used["solver_tasks"],
            "full_evaluations": limits["max_full_evaluations"] - used["full_evaluations"],
            "iterations": limits["max_iterations"] - used["iterations"]}


def affordable(state, lctx, agent_calls=0, solver_tasks=0, full_evaluations=0):
    left = remaining(state, lctx)
    return (left["agent_calls"] >= agent_calls and left["solver_tasks"] >= solver_tasks
            and left["full_evaluations"] >= full_evaluations)


# ----------------------------------------------------------------------------------------- control calls
def _control_call(session, lctx, state, runtime, kind, label, files, prompt_fn, schema, instructions):
    """Stage files under staging/<session>/<label>/<scope>, probe the sandbox, and run one agent call."""
    scope_name = "planner" if kind == "planner" else "implement"
    attempt = sum(1 for c in state["calls"] if c["label"] == label) + 1
    root = lctx.staging_root / session.id / f"{label}-a{attempt:02d}"
    if root.exists():
        shutil.rmtree(root)
    scope = root / scope_name
    for rel, data in files:
        path = scope / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    hits = scan(root, lctx.forbidden())["hits"]
    if hits:
        raise Blocked(f"{label}: staged context names {len(hits)} Validation/companion UID(s)")
    targets = isolation.probe_targets([scope], scope, session.dir, lctx.staging_root,
                                      [*lctx.campaign.foreign_files(), lctx.campaign.memory_dir / "lessons.json",
                                       lctx.campaign.root / "campaign.json"],
                                      [], runtime.home, runtime.python)
    probe = isolation.run_probe(runtime.codex, runtime.python, runtime.env, [scope], scope, targets,
                                runner=runtime.sandbox_runner)
    (session.dir / "security").mkdir(exist_ok=True)
    atomic_json(session.dir / "security" / f"probe-{label}-a{attempt:02d}.json", probe)
    if not probe["passed"]:
        raise Blocked(f"{label}: model-free isolation probe did not pass; see security/ (no model call made)")
    call_dir = session.dir / "codex" / label / f"attempt-{attempt:02d}"
    text, version = instructions
    entry = {"kind": kind, "label": label, "uid": None, "attempt": attempt,
             "dir": str(call_dir.relative_to(session.dir)).replace("\\", "/"), "status": "running",
             "started_at": utc_stamp(), "instructions_version": version}
    state["calls"].append(entry)
    session.save(state)
    meta, output = run_call(call_dir, kind=kind, codex=runtime.codex, model=lctx.plan.model, effort=lctx.plan.effort,
                            instructions=text, read_roots=[scope], python=runtime.python, schema=schema,
                            prompt=prompt_fn(root), cwd=scope, env=runtime.env,
                            timeout=lctx.plan.timeout_seconds, cli_version=runtime.cli_version, invoke=runtime.invoke)
    entry["status"] = meta["status"]
    if meta.get("error"):
        entry["error"] = meta["error"]
    session.save(state)
    shutil.rmtree(root, ignore_errors=True)
    return output if meta["status"] == "completed" else None


def _strategy_files(lctx):
    data = lctx.strategies()
    files = [("strategies.json", dumps(data))]
    for e in data["strategies"]:
        files.append((f"prompts/{e['strategy']}.txt", lctx.campaign.prompt_text(e["strategy"]).encode("utf-8")))
        files.append((f"prompts/{e['strategy']}.task-instructions.txt",
                      lctx.campaign.task_instructions(e["strategy"]).encode("utf-8")))
    return files


def _overview(lctx, history, state):
    data = dict(history, strategies=lctx.strategies())
    extras = [("strategies", strat.strategies_markdown)]
    if lctx.plan.memory_read:
        data["memory"] = {"lessons": mem.read(lctx.campaign.memory_dir)[0]["lessons"]}
        extras.append(("memory", mem.memory_markdown))
    data["experiments"] = hist.experiment_history(lctx.campaign.plans_dir, lctx.sessions_root)
    extras.append(("experiments", hist.experiments_markdown))
    data["campaign_experiments"] = camp.experiments(lctx.campaign)
    extras.append(("campaign_experiments", camp.experiments_markdown))
    run = state["incumbent"]["run"]
    selection = None if run is None else hist.select_evidence(
        history, run, 3, 2, {e["strategy"]: e["based_on"] for e in data["strategies"]["strategies"]})
    return hist.history_markdown(data, selection, extras).encode("utf-8")


def _campaign_brief(lctx, state):
    p = lctx.plan
    return {"campaign": lctx.campaign.name, "objective": p.objective, "approach": p.approach,
            "research_direction": p.research_direction, "allowed_changes": p.allowed_changes,
            "solver": {"model": p.solver_model, "effort": p.solver_effort, "fixed": True},
            "incumbent": state["incumbent"], "evaluation_rules": p.evaluation,
            "evaluation_policy": lctx.policy, "decision_rules": _decision_rules(lctx),
            "memory": {"read": p.memory_read, "write": p.memory_write},
            "past_campaigns": lctx.campaign.past_campaigns(),
            "remaining_budget": remaining(state, lctx), "action_costs": lctx.costs()}


def _decision_rules(lctx):
    p, policy = lctx.plan, lctx.policy
    if policy["mode"] != "full":
        return ("Decisions use verified references only. Screening: verified net gain >= "
                f"{p.evaluation['min_screening_gain']} advances to a full Train gate; net <= 0 is "
                "rejected; otherwise inconclusive. Full gate: mean verified-correct gain over the "
                f"incumbent >= {p.evaluation['min_promotion_gain']} promotes the candidate.")
    n = policy["min_full_runs"]
    return ("Decisions use verified references only. Full evaluation policy: every new candidate runs on all "
            f"{ev.FULL_TRAIN} Train questions. After its first full run, further full runs follow (up to {n} in total) "
            "while its mean verified gain over the incumbent is positive; otherwise the controller stops and records "
            "the decision (rejected, or inconclusive when the evidence is mixed). Promotion needs "
            f"at least {n} full Train runs of both the candidate and the incumbent and a mean verified-correct gain "
            f">= {p.evaluation['min_promotion_gain']}. Incumbent means use this campaign's full runs of the incumbent. "
            "`evaluate` with scope `full` adds one more full run of a strategy "
            "(a candidate re-evaluation, or an incumbent replicate); any candidate of this campaign can be "
            "re-evaluated, including one whose earlier result was zero or slightly negative, when the evidence "
            "justifies it. A re-evaluation that does not promote does not count again towards patience. Scope "
            "`screening` uses the optional matched screening flow.")


def _past_note(lctx):
    """Prompt note for the planner and implementer when the campaign may read past campaigns."""
    names = lctx.campaign.past_campaigns()
    if not names:
        return ""
    return ("\nPast campaigns (read-only reference): past_campaigns/<name>/ holds the memory, experiment decisions "
            f"and strategies with exact prompts of {', '.join(names)}. They are not part of this campaign: their "
            "strategies cannot be evaluated or used as a parent directly, and their runs and lessons are not evidence "
            "here. A past strategy may be reproduced exactly, adapted or combined by implementing it as a new "
            "candidate of this campaign, which is then evaluated on this campaign's own runs. Use them to build on "
            "what worked and to avoid repeating changes that did not help.\n")


def _iterations_brief(state):
    return [{k: it.get(k) for k in ("n", "action", "status", "outcome")} for it in state["iterations"]]


def planner_files(lctx, state, history):
    files = [("campaign.json", dumps(_campaign_brief(lctx, state))),
             ("history.md", _overview(lctx, history, state)), *_strategy_files(lctx),
             ("experiments.json", dumps({"experiments": camp.experiments(lctx.campaign)})),
             ("hypotheses.json", dumps(prior_hypotheses(lctx.sessions_root))),
             ("iterations.json", dumps({"iterations": _iterations_brief(state)}))]
    if lctx.plan.memory_read:
        files.append(("memory.json", dumps(mem.snapshot(lctx.campaign.memory_dir))))
    files += lctx.campaign.past_campaign_files()
    root = lctx.sessions_root
    for folder in sorted(root.iterdir()) if root.is_dir() else []:
        summary = folder / "analysis" / "summary.md"
        if summary.is_file():
            files.append((f"sessions/{folder.name}.md", summary.read_bytes()))
    return files


def failures_of(history, run, kinds=("incorrect", "unresolved")):
    return [u for u, info in history["uids"].items() if info["outcomes"][run]["outcome"] in kinds]


def plan_next(session, lctx, state, runtime, it):
    """Ask the planner for one action (one retry with the rejection reasons); None stops the campaign."""
    history, _ = lctx.view()
    strategies = {e["strategy"] for e in lctx.strategies()["strategies"]}
    runs = {r["run_id"] for r in history["runs"]}
    feedback = ""
    for attempt in (1, 2):
        if not affordable(state, lctx, agent_calls=1):
            return None, "agent-call budget exhausted before planning"
        files = planner_files(lctx, state, history)
        label = f"i{it['n']:02d}-planner"
        prompt = lambda root: roles.planner_prompt(root, runtime.python, lctx.plan, it["n"],
                                                   remaining(state, lctx), lctx.costs()) + _past_note(lctx) + feedback
        output = _control_call(session, lctx, state, runtime, "planner", label, files, prompt, roles.PLANNER_SCHEMA,
                               roles.control_instructions("planner"))
        if output is None:
            feedback = "\nThe previous planner call failed to return a valid result.\n"
            continue
        problems = roles.planner_problems(output, strategies, runs,
                                          lambda run: failures_of(history, run or state["incumbent"]["run"]), lctx.leak)
        if not problems:
            problems = _affordability(state, lctx, output, history)
        it["planner"] = {"attempt": attempt, "output": output, "problems": problems}
        session.save(state)
        if not problems:
            return output, None
        feedback = "\nYour previous decision was rejected by the controller: " + "; ".join(problems) + "\n"
    return None, "planner did not return an acceptable action"


def _affordability(state, lctx, output, history):
    costs = lctx.costs()
    action = output["action"]
    if action == "investigate":
        n = len(output["investigate"]["uids"]) or lctx.plan.investigation["max_questions"]
        need = {"agent_calls": min(n, lctx.plan.investigation["max_questions"]) + 3}
    elif action == "experiment" and lctx.policy["mode"] == "full":
        n = lctx.policy["min_full_runs"]  # a promotable candidate needs all its full runs
        need = {"agent_calls": costs["experiment"]["agent_calls"], "solver_tasks": n * ev.FULL_TRAIN,
                "full_evaluations": n}
    elif action == "experiment":
        need = {k: v for k, v in costs["experiment"].items() if k != "then_if_screening_passes"}
        need["solver_tasks"] = min(need["solver_tasks"], 2 * _cohort_size(lctx, history, state))
    elif action == "evaluate":
        need = dict(costs["evaluate_full" if output["evaluate"]["scope"] == "full" else "evaluate_screening"])
        if output["evaluate"]["scope"] == "screening":
            need["solver_tasks"] = min(need["solver_tasks"], 2 * _cohort_size(lctx, history, state))
    else:
        return []
    return [] if affordable(state, lctx, **need) else [f"{action} needs {need}, remaining {remaining(state, lctx)}"]


def _cohort_size(lctx, history, state, targets=(), controls=()):
    e = lctx.plan.evaluation
    cohort = ev.screening_cohort(history, state["incumbent"]["run"], target_uids=targets, control_uids=controls,
                                 max_targets=e["max_screening_targets"], n_controls=e["screening_controls"],
                                 seed=e["sample_seed"])
    return len(cohort["uids"])


# ------------------------------------------------------------------------------------------- sub-sessions
def _yaml(value):
    return json.dumps(value, ensure_ascii=False)


def _agent_block(p, max_calls):
    return (f"agent:\n  model: {p.model}\n  effort: {p.effort}\n  max_calls: {max_calls}\n"
            f"  timeout_seconds: {p.timeout_seconds}\n  concurrency: {p.concurrency}\n"
            f"memory:\n  read: {str(p.memory_read).lower()}\n  write: {str(p.memory_write).lower()}\n")


def _sub_id(lctx, n, kind):
    return f"{lctx.plan.experiment_id[:34]}-i{n:02d}-{kind}"


def investigation_plan(lctx, n, run, uids, focus):
    p, i = lctx.plan, lctx.plan.investigation
    one = lambda s: " ".join(s.split())[:290]
    return (f"---\nexperiment_id: {_sub_id(lctx, n, 'inv')}\nmode: targeted\ncampaign: {p.campaign}\n"
            f"objective: {_yaml(one(p.objective))}\napproach: {_yaml(one('Investigate failures of ' + run + ': ' + (focus or 'planner-selected questions')))}\n"
            f"research_direction: {_yaml(p.research_direction)}\n"
            f"target_run: {run}\nuids: {_yaml(list(uids))}\ndataset: reviewed-v1\nsplit: train\n"
            + _agent_block(p, len(uids) + 3) +
            f"selection:\n  max_successes: {i['max_successes']}\n  max_controls: {i['max_controls']}\n"
            f"analysis:\n  max_proposals: {i['max_proposals']}\n---\n\n"
            f"# Investigation (iteration {n} of campaign session)\n\n{focus or 'Diagnose the selected failures.'}\n")


def review_plan(lctx, n, baseline, candidates, reference, uids, decision, title):
    p = lctx.plan
    one = lambda s: " ".join(s.split())[:290]
    return (f"---\nexperiment_id: {_sub_id(lctx, n, 'rev')}\nmode: review\ncampaign: {p.campaign}\n"
            f"objective: {_yaml(one(p.objective))}\napproach: {_yaml(one('Review the evaluation of: ' + title))}\n"
            f"research_direction: {_yaml(p.research_direction)}\n"
            f"baseline_run: {baseline}\ncandidate_runs: {_yaml(list(candidates))}\nreference_run: {_yaml(reference)}\n"
            f"uids: {_yaml(list(uids))}\ndecision:\n  status: {decision['status']}\n  reason: {_yaml(decision['reason'][:590])}\n"
            "dataset: reviewed-v1\nsplit: train\n" + _agent_block(p, len(uids) + 3) +
            f"analysis:\n  max_proposals: {lctx.plan.investigation['max_proposals']}\n---\n\n"
            f"# Candidate review (iteration {n})\n\nHypothesis: {title}\n")


def run_sub_session(session, lctx, state, it, key, plan_text, runtime):
    """Create (once) and run an analysis sub-session in the campaign's sessions folder; resumable."""
    steps = it.setdefault("steps", {})
    record = steps.get(key)
    shared = {"campaign": lctx.campaign, "dataset": lctx.dataset}
    roots = (lctx.sessions_root, lctx.staging_root)
    if record is None:
        plans = session.dir / "plans"
        plans.mkdir(exist_ok=True)
        path = plans / f"i{it['n']:02d}-{key}.md"
        atomic_bytes(path, plan_text.encode("utf-8"))
        sub, ctx = controller.create_session(path, roots=roots, shared=shared)
        record = steps[key] = {"session": sub.id, "status": "created"}
        it.setdefault("sessions", []).append(sub.id)
        session.save(state)
    else:
        sub, ctx = controller.open_session(record["session"], roots=roots, shared=shared)
    sub_state = controller.run_session(sub, ctx, runtime)
    record["status"] = sub_state["status"]
    session.save(state)
    return sub, sub_state


# ------------------------------------------------------------------------------------------- evaluations
def _execute(session, lctx, state, it, run, harness, uids, solver_runtime, full=False):
    """Prepare (once) and execute one run; one automatic retry pass for questions without an answer."""
    runs = it.setdefault("runs", {})
    if run not in runs:
        runs[run] = {"harness": harness, "questions": len(uids), "full": full, "status": "planned"}
        session.save(state)
    ev.prepare_run(lctx.campaign, run, harness, uids, lctx.dataset)
    package = ev.package_state(lctx.campaign, run, lctx.dataset)
    concurrency = lctx.plan.solver_concurrency
    runs[run].setdefault("concurrency", concurrency)

    def limit():
        # The runner starts no attempt beyond the remaining solver-task budget (including attempts it recovers
        # from an interruption), so tasks running in parallel cannot overshoot it.
        return ev.package_attempts(lctx.campaign, run) + max(0, remaining(state, lctx)["solver_tasks"])

    if package["state"] != "complete":
        status = ev.execute_run(lctx.campaign, run, lctx.dataset, solver_runtime(), concurrency=concurrency,
                                attempt_limit=limit())
        if status != "complete" and not runs[run].get("retried"):
            failed = len(ev.failed_questions(ev.package_state(lctx.campaign, run, lctx.dataset)))
            if failed and not affordable(state, lctx, solver_tasks=failed):
                state["messages"].append(f"{run}: retrying {failed} question(s) exceeds the solver-task budget; "
                                         f"retrying only as many as remain")
            runs[run]["retried"] = True
            session.save(state)
            status = ev.execute_run(lctx.campaign, run, lctx.dataset, solver_runtime(), retry_failed=True,
                                    concurrency=concurrency, attempt_limit=limit())
        package = ev.package_state(lctx.campaign, run, lctx.dataset)
    runs[run]["status"] = package["state"]
    session.save(state)
    return package["state"] == "complete"


def _allocate(state, it, key, harness, kind, lctx):
    """Run IDs are recorded in state before the package exists, so a resumed session reuses them."""
    ids = it.setdefault("run_ids", {})
    if key not in ids:
        number = max(ev.next_run_number(lctx.campaign), state.get("next_run", 1))
        ids[key] = ev.run_id(number, harness, kind)
        state["next_run"] = number + 1
    return ids[key]


def _tasks_left(lctx, it, run, uids):
    """Solver tasks still needed for a planned run (0 when complete)."""
    folder = lctx.campaign.runs_dir / run
    if (folder / "evidence.json").is_file():
        package = ev.package_state(lctx.campaign, run, lctx.dataset)
        return 0 if package["state"] == "complete" else len(ev.failed_questions(package))
    return len(uids)


def review_uids(comparison, targets, cap):
    rows = [r for r in comparison["rows"] if r["baseline"] in ("correct", "incorrect", "unresolved")
            and r["candidate"] in ("correct", "incorrect", "unresolved")]
    verified = lambda r: r["reference"] in VERIFIED
    ordered = ([r for r in rows if r["change"] == "loss" and verified(r)]
               + [r for r in rows if r["change"] == "gain" and verified(r)]
               + [r for r in rows if r["change"] in ("gain", "loss") and not verified(r)]
               + sorted((r for r in rows if r["change"] == "both_incorrect" and r["uid"] in targets),
                        key=lambda r: not verified(r)))
    return [r["uid"] for r in ordered][:cap]


def screen(session, lctx, state, it, harness, solver_runtime, targets=(), controls=()):
    """Matched screening: fresh incumbent baseline and candidate on the same cohort. Returns the comparison."""
    steps = it.setdefault("steps", {})
    history, _ = lctx.view()
    inc = state["incumbent"]
    if "cohort" not in steps:
        e = lctx.plan.evaluation
        steps["cohort"] = ev.screening_cohort(history, inc["run"], target_uids=targets, control_uids=controls,
                                              max_targets=e["max_screening_targets"], n_controls=e["screening_controls"],
                                              seed=e["sample_seed"])
        session.save(state)
    cohort = steps["cohort"]
    steps.setdefault("reference_run", inc["run"])
    base = _allocate(state, it, "baseline", inc["harness"], "base", lctx)
    cand = _allocate(state, it, "candidate", harness, "screen", lctx)
    session.save(state)
    need = _tasks_left(lctx, it, base, cohort["uids"]) + _tasks_left(lctx, it, cand, cohort["uids"])
    if not affordable(state, lctx, solver_tasks=need):
        state["messages"].append(f"iteration {it['n']}: screening needs {need} solver tasks; budget exhausted")
        return None
    ok = all([_execute(session, lctx, state, it, base, inc["harness"], cohort["uids"], solver_runtime),
              _execute(session, lctx, state, it, cand, harness, cohort["uids"], solver_runtime)])
    if not ok:
        return None
    history, _ = lctx.view()
    comparison = ev.compare(history, base, cand, cohort["uids"], steps["reference_run"])
    _save_iteration_file(session, it, "screening_comparison.json", comparison)
    return comparison


def _save_iteration_file(session, it, name, value):
    folder = session.dir / "iterations" / f"{it['n']:02d}"
    folder.mkdir(parents=True, exist_ok=True)
    atomic_json(folder / name, value)


def _full_summary(lctx, it, harness):
    history, _ = lctx.view()
    solver = lctx.campaign.config["solver"]
    return ev.full_comparison(history, harness, it["incumbent_at_start"]["harness"], solver["model"],
                              solver["effort"])


def full_gate(session, lctx, state, it, harness, solver_runtime):
    """One new full Train run of the candidate. Under the full policy, further runs follow (until the candidate
    has min_full_runs in total) while its mean verified gain is positive and the budget allows. Returns
    (full comparison, first new run). Run keys `full`, `full2`, ... are recorded in state, so a resumed
    session continues the same runs."""
    train = [u for s, u in lctx.dataset if s == "train"]
    keys = ["full"] + [f"full{i}" for i in range(2, lctx.policy["min_full_runs"] + 1)]
    first = full = None
    for i, key in enumerate(keys):
        if i and key not in it.get("run_ids", {}):
            gain = full["verified_gain"]
            if len(full["candidate"]["runs"]) >= lctx.policy["min_full_runs"] or gain is None or gain <= 0:
                break
            if not affordable(state, lctx, solver_tasks=ev.FULL_TRAIN, full_evaluations=1):
                state["messages"].append(f"iteration {it['n']}: replicate full run of {harness} not affordable")
                break
        run = _allocate(state, it, key, harness, "full", lctx)
        session.save(state)
        if not _execute(session, lctx, state, it, run, harness, train, solver_runtime, full=True):
            if first is None:
                return None, run
            state["messages"].append(f"iteration {it['n']}: full run {run} did not complete; deciding on the others")
            break
        first = first or run
        full = _full_summary(lctx, it, harness)
    _save_iteration_file(session, it, "full_comparison.json", full)
    return full, first


def _reviewed_mean(values):
    """Mean of a {run_id: score} mapping, rounded; None when empty."""
    return round(sum(values.values()) / len(values), 2) if values else None


def _decide(lctx, state, it, harness, comparison, full, full_run, title, kind, parent, proposal_ref, screened=True):
    """Final decision record (deterministic) and promotion. Without screening (a full-gate-only evaluation) the
    promotion rule alone decides."""
    steps = it["steps"]
    if "decision" in steps:
        return steps["decision"]
    e = lctx.plan.evaluation
    if screened and comparison is None:
        status, reason = "failed", "a matched screening run did not complete (or the budget did not allow it)"
    else:
        screen_status, screen_reason = ev.screening_decision(comparison, e) if screened else ("advance", "no screening")
        status, reason = screen_status, screen_reason
        if screen_status == "advance":
            if full is None and full_run is None:
                status, reason = "inconclusive", "screening passed but the full Train gate was not affordable; " + screen_reason
            elif full is None:
                status, reason = "failed", "the full Train run did not complete"
            else:
                status, detail = ev.promotion_decision(full, e)
                need = lctx.policy["min_full_runs"]
                have = {side: len(full[side]["runs"]) for side in ("candidate", "incumbent")}
                if status == "accepted" and min(have.values()) < need:
                    status = "inconclusive"
                    detail += (f"; promotion needs at least {need} full Train runs of the candidate and the incumbent "
                               f"(have {have['candidate']} and {have['incumbent']})")
                reason = f"{detail}; screening: {screen_reason}"
    decision = {"status": status, "reason": reason}
    entry = {"key": f"{state['session_id']}:{it['n']}", "time": camp.now(), "session": state["session_id"],
             "iteration": it["n"], "candidate": harness, "parent": parent, "kind": kind, "title": title,
             "proposal_ref": proposal_ref, "runs": it.get("run_ids", {}),
             "screening": None if comparison is None or not screened else {
                 "questions": comparison["questions"], "verified_net": comparison["verified"]["net"],
                 "verified": comparison["verified"], "by_reference": comparison["by_reference"],
                 "baseline_instability": comparison["baseline_instability"]["verified_flips"]},
             "full": None if full is None else {
                 "verified_gain": full["verified_gain"],
                 "summary": (f"verified mean {full['candidate']['verified_mean']} vs {full['incumbent']['verified_mean']}; "
                             f"reviewed mean {_reviewed_mean(full['candidate'].get('reviewed_total'))} vs "
                             f"{_reviewed_mean(full['incumbent'].get('reviewed_total'))} (of {ev.FULL_TRAIN})"),
                 "candidate": full["candidate"], "incumbent": full["incumbent"]},
             "decision": status, "reason": reason}
    if lctx.policy["mode"] == "full":
        entry["policy"] = {k: lctx.policy[k] for k in ("mode", "min_full_runs", "baseline_replicates")}
        if comparison is not None and not screened:
            verified = [r for r in comparison["rows"] if r["reference"] in VERIFIED]
            entry["paired"] = {"baseline_run": comparison["baseline_run"], "candidate_run": comparison["candidate_run"],
                               "questions": comparison["questions"], "verified": comparison["verified"],
                               "by_reference": comparison["by_reference"],
                               "verified_gains": [r["uid"] for r in verified if r["change"] == "gain"],
                               "verified_losses": [r["uid"] for r in verified if r["change"] == "loss"]}
    camp.record_experiment(lctx.campaign, entry)
    camp.update_strategy_note(lctx.campaign, harness, f"[{state['session_id'][-6:]} i{it['n']}: {status}]")
    if status == "accepted":
        camp.set_incumbent(lctx.campaign, full_run, f"Promoted {harness} in session {state['session_id']} "
                                                    f"iteration {it['n']}: {reason[:300]}")
        state["incumbent"] = {"run": full_run, "harness": harness}
    steps["decision"] = decision
    return decision


# ------------------------------------------------------------------------------------------------ actions
def do_investigate(session, lctx, state, it, decision, runtime):
    block = decision["investigate"]
    history, _ = lctx.view()
    run = block["run"] or state["incumbent"]["run"]
    uids = block["uids"] or _default_investigation(lctx, history, run)
    uids = uids[:lctx.plan.investigation["max_questions"]]
    if not uids:
        return {"status": "skipped", "summary": f"{run} has no answered failures to investigate"}
    text = investigation_plan(lctx, it["n"], run, uids, block["focus"])
    sub, sub_state = run_sub_session(session, lctx, state, it, "investigation", text, runtime)
    proposals = sub.dir / "analysis" / "proposals.json"
    count = len(read_json(proposals)["proposals"]) if proposals.is_file() else 0
    return {"status": sub_state["status"], "summary": f"investigated {len(uids)} failure(s) of {run}; "
                                                      f"{count} proposal(s); session {sub.id}"}


def _default_investigation(lctx, history, run):
    """Failures of the run, not yet investigated in this campaign first, verified references first."""
    seen = set()
    for folder in sorted(lctx.sessions_root.iterdir()) if lctx.sessions_root.is_dir() else []:
        selection = folder / "selection.json"
        if selection.is_file():
            data = read_json(selection)
            if data.get("target_run") == run:
                seen.update(data.get("call_order", []))
    failures = failures_of(history, run)
    group = lambda u: hist.reference_group(history["uids"][u]["reference"])
    return sorted(failures, key=lambda u: (u in seen, group(u) not in VERIFIED,
                                           hashlib.sha256(f"{lctx.plan.evaluation['sample_seed']}:{u}".encode()).hexdigest()))


def implement(session, lctx, state, it, hypothesis, parent, runtime):
    """Implementation agent -> validated candidate registered in the campaign (idempotent per iteration)."""
    steps = it.setdefault("steps", {})
    if steps.get("candidate"):
        return steps["candidate"]
    registry = lctx.campaign.registry()["harnesses"]
    existing = {(e["prompt_sha256"], e["task_instructions_sha256"]) for e in registry.values()}
    origin = f"{state['session_id']}:{it['n']}"
    found = next((h for h, e in registry.items() if e.get("origin", {}).get("key") == origin), None)
    if found:
        steps["candidate"] = found
        session.save(state)
        return found
    parent_prompt, parent_task = lctx.campaign.prompt_text(parent), lctx.campaign.task_instructions(parent)
    brief = _campaign_brief(lctx, state)
    files = [("parent/prompt.txt", parent_prompt.encode("utf-8")),
             ("parent/task-instructions.txt", parent_task.encode("utf-8")),
             ("hypothesis.json", dumps({**hypothesis, "parent": parent})),
             ("campaign.json", dumps({k: brief[k] for k in ("campaign", "objective", "approach", "research_direction",
                                                             "allowed_changes", "solver", "past_campaigns")})),
             ("strategies.json", dumps(lctx.strategies())),
             ("experiments.json", dumps({"experiments": camp.experiments(lctx.campaign)}))]
    if lctx.plan.memory_read:
        files.append(("memory.json", dumps(mem.snapshot(lctx.campaign.memory_dir))))
    files += lctx.campaign.past_campaign_files()
    feedback = ""
    for attempt in range(1, lctx.plan.evaluation["implementation_attempts"] + 1):
        if not affordable(state, lctx, agent_calls=1):
            break
        label = f"i{it['n']:02d}-implement"
        prompt = lambda root: (roles.implementer_prompt(root, runtime.python, lctx.plan, parent, hypothesis)
                               + _past_note(lctx) + feedback)
        output = _control_call(session, lctx, state, runtime, "implementer", label, files, prompt,
                               roles.IMPLEMENTER_SCHEMA, roles.control_instructions("implementer"))
        if output is None:
            feedback = "\nThe previous attempt did not return a valid result.\n"
            continue
        problems = roles.implementation_problems(output, parent_prompt, parent_task, lctx.plan.allowed_changes,
                                                 lctx.leak, existing)
        steps.setdefault("implementation_attempts", []).append({"attempt": attempt, "problems": problems,
                                                                "change_summary": output["change_summary"]})
        session.save(state)
        if problems:
            feedback = "\nThe controller rejected the previous candidate: " + "; ".join(problems) + "\n"
            continue
        notes = (f"Hypothesis ({hypothesis['kind']}): {hypothesis['title']}. {output['change_summary']}")
        harness = camp.register_candidate(
            lctx.campaign, parent=parent, name=output["name"].strip(), prompt=output["prompt_text"],
            task_instructions=output["task_instructions_text"], objective=output["objective"].strip(),
            approach=output["approach"].strip(), notes=" ".join(notes.split())[:500], origin=origin)
        folder = session.dir / "iterations" / f"{it['n']:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        atomic_json(folder / "implementation.json", {"candidate": harness, "parent": parent, "hypothesis": hypothesis,
                                                     **{k: output[k] for k in ("name", "objective", "approach",
                                                                               "change_summary", "expected_benefits",
                                                                               "regression_risks",
                                                                               "embedded_instructions_observed")}})
        steps["candidate"] = harness
        session.save(state)
        return harness
    return None


def do_experiment(session, lctx, state, it, decision, runtime, solver_runtime):
    block = decision["experiment"]
    hypothesis = block["hypothesis"]
    parent = block["parent"] or state["incumbent"]["harness"]
    steps = it.setdefault("steps", {})
    harness = implement(session, lctx, state, it, hypothesis, parent, runtime)
    if harness is None:
        if "decision" not in steps:
            steps["decision"] = {"status": "failed", "reason": "no valid candidate within the implementation attempts"}
            camp.record_experiment(lctx.campaign, {
                "key": f"{state['session_id']}:{it['n']}", "time": camp.now(), "session": state["session_id"],
                "iteration": it["n"], "candidate": None, "parent": parent, "kind": hypothesis["kind"],
                "title": hypothesis["title"], "proposal_ref": block.get("proposal_ref"), "runs": {},
                "screening": None, "full": None, "decision": "failed", "reason": steps["decision"]["reason"]})
            session.save(state)
        return {"status": "failed", "summary": steps["decision"]["reason"], "decision": "failed"}
    return evaluate_candidate(session, lctx, state, it, harness, hypothesis["title"], hypothesis["kind"], parent,
                              block.get("proposal_ref"), runtime, solver_runtime, block["target_uids"],
                              block["control_uids"], skip_screening=lctx.policy["mode"] == "full")


def evaluate_candidate(session, lctx, state, it, harness, title, kind, parent, proposal_ref, runtime, solver_runtime,
                       targets=(), controls=(), skip_screening=False):
    """Screening (matched fresh baseline vs candidate) -> full Train gate when it advances -> decision -> review.
    `skip_screening`: a full-gate-only re-evaluation of an existing candidate."""
    steps = it.setdefault("steps", {})
    comparison = None
    if not skip_screening:
        if "screening" not in steps:
            comparison = screen(session, lctx, state, it, harness, solver_runtime, targets, controls)
            steps["screening"] = {"complete": comparison is not None}
            session.save(state)
        elif steps["screening"]["complete"]:
            history, _ = lctx.view()
            comparison = ev.compare(history, it["run_ids"]["baseline"], it["run_ids"]["candidate"],
                                    steps["cohort"]["uids"], steps["reference_run"])
    full, full_run = None, it.get("run_ids", {}).get("full")
    passed = skip_screening or (comparison is not None and
                                ev.screening_decision(comparison, lctx.plan.evaluation)[0] == "advance")
    if passed and "decision" not in steps:
        if full_run or affordable(state, lctx, solver_tasks=ev.FULL_TRAIN, full_evaluations=1):
            full, full_run = full_gate(session, lctx, state, it, harness, solver_runtime)
        else:
            state["messages"].append(f"iteration {it['n']}: full Train gate not affordable")
    elif passed and full_run:
        full = _full_summary(lctx, it, harness)
    if skip_screening and full_run and full is not None:
        comparison = _full_as_comparison(lctx, it, full_run)
        _save_iteration_file(session, it, "full_paired_comparison.json", comparison)
    decision = _decide(lctx, state, it, harness, comparison, full, full_run, title, kind, parent, proposal_ref,
                       screened=not skip_screening)
    session.save(state)
    review = _review(session, lctx, state, it, comparison, full_run, decision, title, runtime)
    return {"status": DONE, "decision": decision["status"],
            "summary": f"{harness}: {decision['status']} ({decision['reason'][:200]})" + (f"; review {review}" if review else "")}


def _full_as_comparison(lctx, it, full_run):
    """Full-gate-only evaluation: paired per-question comparison with an incumbent full run on all Train
    questions (under the full policy the most recent full run of the incumbent strategy)."""
    history, _ = lctx.view()
    uids = [u for s, u in lctx.dataset if s == "train"]
    baseline = it["incumbent_at_start"]["run"]
    if lctx.policy["fresh_incumbent_only"]:
        solver = lctx.campaign.config["solver"]
        fresh = ev.full_runs(history, it["incumbent_at_start"]["harness"], solver["model"], solver["effort"])
        baseline = fresh[-1]["run_id"] if fresh else baseline
    baseline = it.setdefault("run_ids", {}).setdefault("baseline", baseline)
    return ev.compare(history, baseline, full_run, uids)


def _review(session, lctx, state, it, comparison, full_run, decision, title, runtime):
    """Candidate review sub-session: causal analysis of gains, losses and persistent failures; its synthesis
    writes the tested conclusion and follow-up hypotheses to the campaign memory."""
    if comparison is None:
        return None
    steps = it["steps"]
    if "review" not in steps:
        uids = review_uids(comparison, steps.get("cohort", {}).get("targets", []),
                           lctx.plan.evaluation["max_review_questions"])
        if not uids:
            state["messages"].append(f"iteration {it['n']}: no reviewable question (no answered changes or failures)")
            return None
        if not affordable(state, lctx, agent_calls=len(uids) + 3):
            state["messages"].append(f"iteration {it['n']}: candidate review not affordable; decision recorded without it")
            return None
    else:
        uids = []
    baseline = it["run_ids"]["baseline"]
    candidates = [r for r in (it["run_ids"].get("candidate"), full_run) if r]
    candidates += [r for k, r in it["run_ids"].items() if k.startswith("full") and k != "full" and r not in candidates
                   and it.get("runs", {}).get(r, {}).get("status") == "complete"]
    start = it["incumbent_at_start"]["run"]
    reference = None if start in (baseline, *candidates) else start
    text = review_plan(lctx, it["n"], baseline, candidates, reference, uids, decision, title) if uids else None
    sub, sub_state = run_sub_session(session, lctx, state, it, "review", text, runtime)
    return f"{sub.id} ({sub_state['status']})"


def do_evaluate(session, lctx, state, it, decision, runtime, solver_runtime):
    block = decision["evaluate"]
    harness = block["strategy"] or state["incumbent"]["harness"]
    if state["incumbent"]["run"] is None:
        if harness != state["incumbent"]["harness"] or block["scope"] != "full":
            raise Blocked("The campaign has no baseline run yet; the first evaluation is a full run of "
                          f"{state['incumbent']['harness']}")
        return first_baseline(session, lctx, state, it, harness, solver_runtime)
    if harness == state["incumbent"]["harness"]:
        # Stability check of the incumbent: a fresh replicate; an observation, not a candidate decision.
        if block["scope"] == "full":
            uids = [u for s, u in lctx.dataset if s == "train"]
        else:
            history, _ = lctx.view()
            e = lctx.plan.evaluation
            uids = ev.screening_cohort(history, state["incumbent"]["run"], max_targets=e["max_screening_targets"],
                                       n_controls=e["screening_controls"], seed=e["sample_seed"])["uids"]
        run = _allocate(state, it, "replicate", harness, "rep", lctx)
        session.save(state)
        need = _tasks_left(lctx, it, run, uids)
        if not affordable(state, lctx, solver_tasks=need, full_evaluations=int(block["scope"] == "full")):
            return {"status": "skipped", "summary": f"replicate not affordable ({need} solver tasks)", "decision": "observation"}
        if not _execute(session, lctx, state, it, run, harness, uids, solver_runtime, full=block["scope"] == "full"):
            return {"status": "failed", "summary": f"replicate {run} did not complete", "decision": "observation"}
        history, _ = lctx.view()
        cmp = ev.compare(history, state["incumbent"]["run"], run, uids)
        flips = sum(r["change"] in ("gain", "loss") for r in cmp["rows"] if r["reference"] in VERIFIED)
        _save_iteration_file(session, it, "replicate_comparison.json", cmp)
        camp.record_experiment(lctx.campaign, {
            "key": f"{state['session_id']}:{it['n']}", "time": camp.now(), "session": state["session_id"],
            "iteration": it["n"], "candidate": None, "parent": harness, "kind": "stability",
            "title": block["purpose"][:200], "proposal_ref": None, "runs": {"replicate": run},
            "screening": {"verified_net": cmp["verified"]["net"]}, "full": None, "decision": "observation",
            "reason": f"replicate of the incumbent: {flips} verified outcome flip(s) on {cmp['questions']} questions"})
        return {"status": DONE, "summary": f"incumbent replicate {run}: {flips} verified flip(s)", "decision": "observation"}
    title = f"re-evaluation of {harness} ({block['scope']}): {block['purpose'][:150]}"
    parent = next(e["based_on"] for e in lctx.strategies()["strategies"] if e["strategy"] == harness)
    return evaluate_candidate(session, lctx, state, it, harness, title, "evaluation", parent, None, runtime,
                              solver_runtime, skip_screening=block["scope"] == "full")


def first_baseline(session, lctx, state, it, harness, solver_runtime):
    """The seed strategy's first full Train run. It becomes the campaign incumbent; an observation, not a
    candidate decision. A run that does not complete blocks the session (resume continues the same run)."""
    uids = [u for s, u in lctx.dataset if s == "train"]
    run = _allocate(state, it, "baseline", harness, "base", lctx)
    session.save(state)
    if not _execute(session, lctx, state, it, run, harness, uids, solver_runtime, full=True):
        raise Blocked(f"The first baseline run {run} did not complete; resume the session to continue it")
    history, _ = lctx.view()
    verified = ev.verified_correct(history, run)
    camp.set_incumbent(lctx.campaign, run, f"First full Train run of {harness} (session {state['session_id']}, "
                                           f"iteration {it['n']}): verified {verified}")
    state["incumbent"] = {"run": run, "harness": harness}
    if state["initial_incumbent"]["run"] is None:
        state["initial_incumbent"] = dict(state["incumbent"])
    camp.record_experiment(lctx.campaign, {
        "key": f"{state['session_id']}:{it['n']}", "time": camp.now(), "session": state["session_id"],
        "iteration": it["n"], "candidate": None, "parent": harness, "kind": "baseline",
        "title": f"first full Train run of {harness}", "proposal_ref": None, "runs": {"baseline": run},
        "screening": None, "full": {"summary": f"verified {verified} (of {ev.FULL_TRAIN})"},
        "decision": "observation", "reason": "first baseline; it becomes the incumbent"})
    session.save(state)
    return {"status": DONE, "summary": f"first baseline {run}: verified {verified}; now the incumbent",
            "decision": "observation"}


# --------------------------------------------------------------------------------------------- main loop
def stop_condition(session, lctx, state):
    left = remaining(state, lctx)
    if (session.dir / STOP_FILE).exists():
        return "stop requested (STOP file in the session folder)"
    if (lctx.plan.mode == "experiment" and state["iterations"] and state["iterations"][-1]["status"] == DONE
            and not state["iterations"][-1].get("decision", {}).get("controller")):
        return "experiment complete"
    if left["iterations"] <= 0:
        return "iteration limit reached"
    if state["no_promotion_streak"] >= lctx.plan.budget["patience"]:
        return f"{state['no_promotion_streak']} consecutive evaluations without promotion (patience)"
    if left["agent_calls"] < 1:
        return "agent-call budget exhausted"
    return None


def next_streak(lctx, action, outcome, streak):
    """Patience counts candidate decisions. A promotion resets it; investigations and incumbent evaluations
    ("observation") never count. Under the full policy a candidate re-evaluation that does not promote is a
    further replication step of an already counted candidate, so it leaves the streak unchanged."""
    decision = outcome.get("decision")
    if action not in ("experiment", "evaluate") or decision == "observation":
        return streak
    if decision == "accepted":
        return 0
    if action == "evaluate" and lctx.policy["mode"] == "full":
        return streak
    return streak + 1


def run(session, lctx, runtime, solver_runtime, log=print):
    """Run iterations until a stop condition; safe to call again to resume."""
    with session.lock(), campaign_lock(lctx.campaign, f"{session.id} {camp.now()}"):
        state = session.load()
        if state["status"] in ("stopped", "complete", "failed"):
            write_report(session, lctx, state)
            return state
        for call in state["calls"]:
            if call["status"] == "running":
                call["status"] = "interrupted"
        state["status"] = "running"
        session.save(state)
        try:
            while True:
                it = state["iterations"][-1] if state["iterations"] and state["iterations"][-1]["status"] != DONE \
                    else None
                if it is None:
                    reason = stop_condition(session, lctx, state)
                    if reason:
                        state["status"], state["stop_reason"] = "stopped", reason
                        break
                    it = {"n": len(state["iterations"]) + 1, "status": "planning", "action": None,
                          "incumbent_at_start": state["incumbent"]}
                    state["iterations"].append(it)
                    session.save(state)
                if it["action"] is None:
                    decision = _policy_decision(lctx, state)
                    if decision is None and lctx.plan.mode == "experiment":
                        decision = _explicit_decision(lctx, state)
                    reason = None
                    if decision is None:
                        decision, reason = plan_next(session, lctx, state, runtime, it)
                    if decision is None:
                        it.update(status=DONE, action="stop", outcome={"status": "stopped", "summary": reason})
                        state["status"], state["stop_reason"] = "stopped", reason
                        break
                    it.update(action=decision["action"], decision=decision, status="running")
                    session.save(state)
                    log(f"Iteration {it['n']}: {decision['action']} - {decision['rationale'][:160]}")
                outcome = _dispatch(session, lctx, state, it, runtime, solver_runtime)
                it.update(status=DONE, outcome=outcome)
                state["no_promotion_streak"] = next_streak(lctx, it["action"], outcome, state["no_promotion_streak"])
                session.save(state)
                write_report(session, lctx, state)
                log(f"Iteration {it['n']} done: {outcome.get('summary', '')[:200]}")
                if it["action"] == "stop":
                    state["status"], state["stop_reason"] = "stopped", outcome["summary"]
                    break
        except (Blocked, controller.Blocked) as exc:
            state["status"], state["stop_reason"] = "blocked", str(exc)
            state["messages"].append(f"Blocked: {exc}")
            session.save(state)
            write_report(session, lctx, state)
            raise
        except BaseException:
            state["status"] = "interrupted"
            session.save(state)
            write_report(session, lctx, state)
            raise
        session.save(state)
        write_report(session, lctx, state)
        return state


def _policy_decision(lctx, state):
    """Controller actions before any planner action. A campaign whose incumbent has no run yet starts with a full
    Train run of the seed strategy, which becomes the incumbent. Under the full evaluation policy, full Train
    replicates of the incumbent follow until there are baseline_replicates of them. Each replicate is tried once;
    a replicate that does not complete or is not affordable is not retried, and promotions then stay
    inconclusive until enough incumbent runs exist."""
    inc, solver = state["incumbent"], lctx.campaign.config["solver"]
    if inc["run"] is None:
        if not affordable(state, lctx, solver_tasks=ev.FULL_TRAIN, full_evaluations=1):
            raise Blocked(f"The campaign has no baseline run yet and the budget cannot afford one ({ev.FULL_TRAIN} "
                          "solver tasks and 1 full evaluation)")
        purpose = f"first baseline: full Train run of {inc['harness']}, which becomes the incumbent"
        return {"action": "evaluate", "controller": True, "rationale": f"controller: {purpose}",
                "assessment": "", "expected_benefit": "", "risks": "",
                "evaluate": {"strategy": inc["harness"], "scope": "full", "purpose": purpose}}
    need = lctx.policy["baseline_replicates"]
    tried = sum(1 for it in state["iterations"] if (it.get("decision") or {}).get("controller"))
    if not need or tried >= need:
        return None
    history, _ = lctx.view()
    fresh = ev.full_runs(history, inc["harness"], solver["model"], solver["effort"])
    if len(fresh) >= need or not affordable(state, lctx, solver_tasks=ev.FULL_TRAIN, full_evaluations=1):
        return None
    purpose = f"baseline replicate {len(fresh) + 1} of {need} required by the full evaluation policy"
    return {"action": "evaluate", "controller": True, "rationale": f"controller: {purpose}",
            "assessment": "", "expected_benefit": "", "risks": "",
            "evaluate": {"strategy": inc["harness"], "scope": "full", "purpose": purpose}}


def _explicit_decision(lctx, state):
    """mode: experiment - the plan's own hypothesis is the single action."""
    h = lctx.plan.hypothesis
    problems = roles.hypothesis_problems(h, lctx.leak)
    if problems:
        raise Blocked("The plan's hypothesis is not acceptable: " + "; ".join(problems))
    parent = h.get("parent")
    if parent is not None and parent not in {e["strategy"] for e in lctx.strategies()["strategies"]}:
        raise Blocked(f"hypothesis.parent {parent} is not a strategy of this campaign")
    return {"action": "experiment", "rationale": "explicitly selected hypothesis (mode: experiment)",
            "assessment": "", "expected_benefit": "", "risks": "",
            "experiment": {"source": "new", "proposal_ref": None, "parent": parent,
                           "hypothesis": {k: h[k] for k in ("title", "kind", "behaviour_change", "rationale")},
                           "target_uids": h["target_uids"], "control_uids": []}}


def _dispatch(session, lctx, state, it, runtime, solver_runtime):
    decision = it["decision"]
    if decision["action"] == "investigate":
        return do_investigate(session, lctx, state, it, decision, runtime)
    if decision["action"] == "experiment":
        return do_experiment(session, lctx, state, it, decision, runtime, solver_runtime)
    if decision["action"] == "evaluate":
        return do_evaluate(session, lctx, state, it, decision, runtime, solver_runtime)
    return {"status": "stopped", "summary": decision["stop"]["reason"]}


# ------------------------------------------------------------------------------------------------ reports
def write_report(session, lctx, state):
    used, limits = usage(state, lctx), state["limits"]
    p = lctx.plan
    lines = [f"# Campaign session `{state['session_id']}`", "",
             f"Campaign `{lctx.campaign.name}` · mode {p.mode} · status **{state['status']}**"
             + (f" ({state['stop_reason']})" if state["stop_reason"] else ""),
             f"Objective: {p.objective}", f"Research direction: {p.research_direction or 'none (planner judgment)'}",
             f"Solver (fixed): {p.solver_model} / {p.solver_effort}, {p.solver_concurrency} question(s) at once · "
             f"agents: {p.model} / {p.effort} · memory read "
             f"{'on' if p.memory_read else 'off'}, write {'on' if p.memory_write else 'off'}",
             f"Incumbent: `{state['incumbent']['run']}` ({state['incumbent']['harness']}); at start "
             f"`{state['initial_incumbent']['run']}`", "", "## Budget", "",
             "| Resource | Used | Limit |", "|---|---:|---:|",
             f"| Agent calls (planner, implementer, analysts, syntheses) | {used['agent_calls']} | {limits['max_agent_calls']} |",
             f"| Solver tasks (question executions) | {used['solver_tasks']} | {limits['max_solver_tasks']} |",
             f"| Full Train evaluations | {used['full_evaluations']} | {limits['max_full_evaluations']} |",
             f"| Iterations | {used['iterations']} | {limits['max_iterations']} |", "",
             "## Iterations", "", "| # | Action | Status | Outcome |", "|---:|---|---|---|"]
    for it in state["iterations"]:
        detail = (it.get("outcome") or {}).get("summary") or ""
        lines.append(f"| {it['n']} | {it.get('action') or '-'} | {it['status']} | {detail[:300]} |")
    for it in state["iterations"]:
        d = it.get("decision")
        if not d:
            continue
        lines += ["", f"### Iteration {it['n']}: {d['action']}", "", f"- Rationale: {d.get('rationale', '')}"]
        if d["action"] == "experiment":
            h = d["experiment"]["hypothesis"]
            lines += [f"- Hypothesis ({h['kind']}): {h['title']}: {h['behaviour_change']}",
                      f"- Candidate: {it.get('steps', {}).get('candidate') or '-'}; runs: {it.get('run_ids', {})}"]
        for key in ("investigation", "review"):
            if key in it.get("steps", {}):
                lines.append(f"- {key.capitalize()} session: `{it['steps'][key]['session']}` ({it['steps'][key]['status']})")
        if it.get("steps", {}).get("decision"):
            lines.append(f"- Decision: **{it['steps']['decision']['status']}**: {it['steps']['decision']['reason']}")
    lines += camp.experiments_markdown(camp.experiments(lctx.campaign))
    if state["messages"]:
        lines += ["", "## Controller messages", ""] + [f"- {m}" for m in state["messages"]]
    if state["calls"]:
        usage_rows = _usage({"calls": state["calls"]}, session.dir)
        lines += ["", "## Planner and implementer calls", "", *usage_table(usage_rows)]
    atomic_bytes(session.dir / "summary.md", ("\n".join(lines) + "\n").encode("utf-8"))


# -------------------------------------------------------------------------------------------------- check
def check(plan_path, *, campaign=None, dataset=None, roots=None, runtime=None, discover=True):
    """Model-free validation of a campaign plan: plan, campaign consistency, incumbent, budgets, a staged
    planner context (scanned) and its sandbox probe. Returns (report, blocking)."""
    plan = parse_plan(Path(plan_path).read_bytes())
    lctx = LoopContext(plan, campaign, dataset, roots)
    history, _ = lctx.view()
    blocking, notes = [], []
    pol = lctx.policy
    if pol["mode"] == "full":
        notes.append(f"Evaluation policy: full (every candidate on all {ev.FULL_TRAIN} Train questions; promotion "
                     f"needs >= {pol['min_full_runs']} full runs of candidate and incumbent; "
                     f"{pol['baseline_replicates']} full incumbent run(s) first)")
        floor = max(pol["baseline_replicates"], 1) + pol["min_full_runs"]
        if plan.budget["max_full_evaluations"] < floor or plan.budget["max_solver_tasks"] < floor * ev.FULL_TRAIN:
            blocking.append(f"the full evaluation policy needs at least {floor} full Train evaluations "
                            f"({floor * ev.FULL_TRAIN} solver tasks) for one promotable candidate")
    if lctx.campaign.past_campaigns():
        notes.append("Past campaigns readable by the planner and implementer (memory, experiment decisions and "
                     f"strategies; read-only): {', '.join(lctx.campaign.past_campaigns())}")
    incumbent = incumbent_of(lctx, history)
    if plan.baseline is not None and plan.baseline != incumbent["run"]:
        blocking.append(f"baseline {plan.baseline} is not the campaign incumbent {incumbent['run']}")
    if incumbent["run"] is None:
        notes.append(f"No incumbent run yet: the first iteration runs {incumbent['harness']} on all {ev.FULL_TRAIN} "
                     "Train questions (controller action) and that run becomes the incumbent")
        if plan.budget["max_full_evaluations"] < 1 or plan.budget["max_solver_tasks"] < ev.FULL_TRAIN:
            blocking.append(f"the first baseline needs 1 full Train evaluation ({ev.FULL_TRAIN} solver tasks)")
    state = new_state("check", lctx, incumbent)
    files = planner_files(lctx, state, history)
    probe_root = lctx.staging_root / ".checks" / f"campaign-{utc_stamp()}-{os.urandom(3).hex()}"
    try:
        scope = probe_root / "planner"
        for rel, data in files:
            (scope / rel).parent.mkdir(parents=True, exist_ok=True)
            (scope / rel).write_bytes(data)
        scanned = scan(probe_root, lctx.forbidden())
        if scanned["hits"]:
            blocking.append(f"Contamination: {len(scanned['hits'])} Validation/companion UID hits in the planner context")
        staged = sorted(p.relative_to(scope).as_posix() for p in scope.rglob("*") if p.is_file())
        staged_text = "".join((scope / f).read_text(encoding="utf-8", errors="replace") for f in staged)
        probe = None
        if runtime is not None or (discover and os.name == "nt"):
            try:
                rt = runtime or _probe_runtime()
                targets = isolation.probe_targets([scope], scope, probe_root, lctx.staging_root,
                                                  [*lctx.campaign.foreign_files(), lctx.campaign.memory_dir / "lessons.json"],
                                                  [], rt.home, rt.python)
                probe = isolation.run_probe(rt.codex, rt.python, rt.env, [scope], scope, targets,
                                            runner=getattr(rt, "sandbox_runner", None) or __import__("subprocess").run)
                if not probe["passed"]:
                    blocking.append("Isolation probe did not pass for the planner scope")
            except (ValueError, OSError) as exc:
                notes.append(f"Probe not run: {exc}")
        else:
            notes.append("Model-free probe not run (requires native Windows and the Codex CLI)")
    finally:
        shutil.rmtree(probe_root, ignore_errors=True)
    run = incumbent["run"]
    failures = failures_of(history, run) if run else []
    cohort = ev.screening_cohort(history, run, max_targets=plan.evaluation["max_screening_targets"],
                                 n_controls=plan.evaluation["screening_controls"],
                                 seed=plan.evaluation["sample_seed"]) if run else {"targets": [], "controls": [], "uids": []}
    report = {"plan": str(plan_path), "plan_sha256": plan.sha256, "mode": plan.mode, "campaign": lctx.campaign.name,
              "objective": plan.objective, "research_direction": plan.research_direction,
              "allowed_changes": plan.allowed_changes, "solver": {"model": plan.solver_model, "effort": plan.solver_effort,
                                                                  "concurrency": plan.solver_concurrency},
              "agent": {"model": plan.model, "effort": plan.effort, "timeout_seconds": plan.timeout_seconds,
                        "concurrency": plan.concurrency},
              "memory": {"read": plan.memory_read, "write": plan.memory_write,
                         "lessons": len(mem.read(lctx.campaign.memory_dir)[0]["lessons"])},
              "incumbent": incumbent, "runs": [r["run_id"] for r in history["runs"]],
              "incumbent_score": next((r["train"] for r in history["runs"] if r["run_id"] == run), None),
              "incumbent_by_reference": next((r["train_by_reference"] for r in history["runs"]
                                              if r["run_id"] == run), None),
              "incumbent_failures": len(failures), "screening_cohort": {k: len(cohort[k]) for k in ("targets", "controls", "uids")},
              "budget": plan.budget, "evaluation": plan.evaluation, "investigation": plan.investigation,
              "costs": lctx.costs(), "strategies": [e["strategy"] for e in lctx.strategies()["strategies"]],
              "planner_context_files": staged, "planner_context_bytes": len(staged_text.encode("utf-8")),
              "scan": {k: v for k, v in scanned.items() if k != "hits"}, "scan_hits": scanned["hits"], "probe": probe,
              "sessions_root": str(isolation.plain_path(lctx.sessions_root)), "staging_root": str(lctx.staging_root),
              "notes": notes, "hypothesis": plan.hypothesis}
    if plan.hypothesis:
        problems = roles.hypothesis_problems(plan.hypothesis, lctx.leak)
        blocking += [f"hypothesis: {p}" for p in problems]
    return report, blocking


def _probe_runtime():
    home = isolation.optimizer_home()
    from ..runtime import executable, options, python_runtime
    import subprocess
    codex = executable(options(), os.environ.get("CODEX_BIN"))
    return controller.Runtime(codex, python_runtime(), home, isolation.agent_env(home), "probe-only",
                              sandbox_runner=subprocess.run)
