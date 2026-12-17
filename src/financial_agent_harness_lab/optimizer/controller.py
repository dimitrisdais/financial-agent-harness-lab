"""Session lifecycle for analysis mode: stage, probe, review UIDs, synthesise, report, resume."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

from ..runtime import executable, options, python_runtime, run_probe as runtime_probe
from .files import atomic_bytes, atomic_json, unlink
from score import ROOT, load_dataset
from . import isolation
from .agent import observed_command_outputs, run_call
from .census import build_census, encode, load_packages, select_reviews
from .findings import SYNTHESIS_SCHEMA, UID_FINDING_SCHEMA, assess_finding, assess_synthesis
from .plan import parse_plan
from .prompts import DEVELOPER_INSTRUCTIONS, INSTRUCTIONS_VERSION, probe_prompt, synthesis_prompt, uid_prompt
from .report import write_reports
from .staging import forbidden_uids, scan, sha, stage_all, verify_staging

PROBE_SCHEMA = {"type": "object", "properties": {"done": {"type": "boolean"}}, "required": ["done"],
                "additionalProperties": False}
DONE = "completed"


class Blocked(ValueError):
    """A fail-closed condition that stops before any (further) model call."""


def utc_stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ").lower()


def read_json(path):
    return json.loads(path.read_bytes())


def integrity_snapshot(runs, runs_root):
    from .history import run_folder
    files = [ROOT / "data/train.jsonl", ROOT / "data/validation.jsonl", ROOT / "scripts/score.py",
             ROOT / "scripts/numerical_match.py", *sorted((ROOT / "solver").rglob("*.*"))]
    for run in runs:
        files += [run_folder(runs_root, run) / n for n in ("config.json", "manifest.json", "evidence.json",
                                                           "results.jsonl", "scores.json", "token_usage.json")]
    return {str(p.relative_to(ROOT) if p.is_relative_to(ROOT) else p): sha(p.read_bytes()) for p in files if p.is_file()}


SYNTHESIS_SCOPES = ["synthesis", "shared"]


class Context:
    """Everything derived deterministically from the plan and canonical data (no model calls).

    Pairwise mode. The targeted mode (targeted.TargetedContext) implements the same interface: kind,
    census_file, involved_runs, runs_for, stage, write_synthesis_base, uid_prompt, assess, synthesis_call,
    accept_synthesis, write_reports, save_context, instructions and instructions_version."""
    kind = "pairwise"
    census_file = "paired_census.json"
    synthesis_scopes = SYNTHESIS_SCOPES
    synthesis_artifacts = ("synthesis_output.json", "failure_taxonomy.json", "hypotheses.json")
    instructions, instructions_version = DEVELOPER_INSTRUCTIONS, INSTRUCTIONS_VERSION
    uid_schema = UID_FINDING_SCHEMA

    def __init__(self, plan, dataset=None, packages=None, sessions_root=None, campaign=None):
        from . import campaign as camp
        self.plan = plan
        self.campaign = campaign or camp.load(plan.campaign)
        problems = self.campaign.check_fixed(agent=(plan.model, plan.effort))
        if problems:
            raise ValueError("; ".join(problems))
        self.runs_root = runs_root = self.campaign.run_folders()  # only this campaign's runs
        unknown = [r for r in plan.runs if r not in runs_root]
        if unknown:
            raise ValueError(f"Not runs of campaign {self.campaign.name}: {', '.join(unknown)}")
        self.dataset = dataset or load_dataset()
        loaded = packages or {}
        missing = [r for r in plan.runs if r not in loaded]
        if missing:
            with camp.activated(self.campaign):
                loaded = {**loaded, **load_packages(missing, self.dataset, runs_root)}
        self.packages = {r: loaded[r] for r in plan.runs}
        self.census = build_census(plan, self.dataset, runs_root, self.packages)
        self.selection = select_reviews(self.census["groups"], plan.review_groups, plan.max_deep_reviews,
                                        plan.sample_seed)
        self.planned_calls = len(self.selection["call_order"]) + 1
        if not self.selection["call_order"]:
            raise ValueError("The selection is empty; adjust analysis.review_groups")
        if self.planned_calls > self.plan.max_calls:
            raise ValueError(f"Planned calls ({self.planned_calls}) exceed agent.max_calls ({self.plan.max_calls})")
        self.forbidden = forbidden_uids(self.dataset, list(runs_root.values()))

    @property
    def involved_runs(self):
        return self.plan.runs

    def runs_for(self, uid):
        return self.plan.runs

    def stage(self, staging):
        return stage_all(staging, self.plan, self.dataset, self.census, self.packages, self.selection, self.runs_root)

    def write_synthesis_base(self, staging):
        atomic_bytes(staging / "synthesis" / "census.json", encode(self.census))
        atomic_bytes(staging / "synthesis" / "selection.json", encode(self.selection))

    def synthesis_probe_denied(self, staging):
        return [staging / "uids" / self.selection["call_order"][0] / "record.json"]

    def save_context(self, directory):
        pass

    def uid_prompt(self, uid, staging, python):
        return uid_prompt(self.plan, uid, self.census["uids"][uid], staging, uid_scopes(uid), python)

    def assess(self, finding, uid, staging):
        return assess_finding(finding, uid, self.plan.runs, staging, uid_scopes(uid), self.census["uids"][uid])

    def synthesis_call(self, staging, python, session_id):
        return SYNTHESIS_SCHEMA, synthesis_prompt(self.plan, staging, SYNTHESIS_SCOPES, python), \
            (DEVELOPER_INSTRUCTIONS, INSTRUCTIONS_VERSION)

    def accept_synthesis(self, session, state, output, inputs):
        established = {u for u in self.selection["call_order"] if state["uids"][u]["finding_status"] == "established"}
        assess_synthesis(output, self.plan.max_hypotheses, established, set(self.selection["call_order"]),
                         set(self.census["uids"]), self.plan.runs)
        analysis = session.dir / "analysis"
        atomic_json(analysis / "synthesis_output.json", output)
        atomic_json(analysis / "failure_taxonomy.json", {"taxonomy": output["taxonomy"]})
        atomic_json(analysis / "hypotheses.json", {"hypotheses": output["hypotheses"],
                                                   "note": "Predictions to test, not realized improvements."})

    def write_reports(self, session_dir, state):
        write_reports(session_dir, self, state)

    def check_details(self):
        return {"mode": "pairwise", "totals": self.census["totals"], "counts": self.census["counts"],
                "unmatched": self.census["unmatched"]}


def make_context(plan, sessions_root=None, **shared):
    """The analysis context for the plan's mode. Every plan resolves its runs, strategies, memory and sessions
    from its campaign (shared["campaign"] or the campaign named in the plan)."""
    if plan.mode == "targeted":
        from .targeted import TargetedContext
        return TargetedContext(plan, sessions_root=sessions_root, **shared)
    if plan.mode == "review":
        from .review import ReviewContext
        return ReviewContext(plan, sessions_root=sessions_root, **shared)
    if plan.mode != "analyze":
        raise ValueError(f"mode: {plan.mode} is a campaign workflow; run it with the campaign controller")
    shared.pop("memory_dir", None)
    return Context(plan, sessions_root=sessions_root, **shared)


def plan_campaign(plan, shared=None):
    """The campaign of a plan (an explicit shared["campaign"] wins; tests pass temporary campaigns)."""
    from . import campaign as camp
    if shared and shared.get("campaign") is not None:
        return shared["campaign"]
    return camp.load(plan.campaign)


def plan_roots(plan, roots, shared=None):
    """(sessions_root, staging_root): campaign sessions live in the campaign folder; staging stays outside the
    repository, one folder per session."""
    if roots is not None:
        return roots
    return plan_campaign(plan, shared).sessions_dir, isolation.staging_root()


def uid_scopes(uid):
    return [f"uids/{uid}", "shared"]


def write_synthesis_base(staging, ctx):
    ctx.write_synthesis_base(staging)


def probe_scope_list(ctx, staging, session_dir, optimizer_home, python):
    order = ctx.selection["call_order"]
    scopes = []
    for i, uid in enumerate(order):
        other = [staging / "uids" / order[(i + 1) % len(order)] / "record.json"] if len(order) > 1 else []
        other.append(staging / "synthesis" / "census.json")
        scopes.append((f"uid-{uid}", uid_scopes(uid), other))
    scopes.append(("synthesis", ctx.synthesis_scopes, ctx.synthesis_probe_denied(staging)))
    from .history import run_folder
    runs = [run_folder(ctx.runs_root, r) for r in ctx.involved_runs]
    others = [Path(f) for r, f in ctx.runs_root.items() if r not in ctx.involved_runs]
    foreign = ctx.foreign_files() if hasattr(ctx, "foreign_files") else []
    out = []
    for name, rel, other_files in scopes:
        roots = [staging / r for r in rel]
        other_files = [*other_files, *foreign]
        if others:
            other_files = [*other_files, others[0] / "config.json"]
        targets = isolation.probe_targets(roots, roots[0], session_dir, staging, other_files, runs,
                                          optimizer_home, python)
        out.append((name, roots, targets))
    return out


def probe_all(ctx, staging, session_dir, codex, python, env, optimizer_home, runner=subprocess.run):
    """Model-free sandbox probes, agent.concurrency at a time: the same number of MXC sandboxes the
    reviews will run side by side, so --check exercises concurrent sandboxes before any model call."""
    scopes = probe_scope_list(ctx, staging, session_dir, optimizer_home, python)
    probe = lambda scope: isolation.run_probe(codex, python, env, scope[1], scope[1][0], scope[2], runner=runner)
    with ThreadPoolExecutor(max_workers=ctx.plan.concurrency, thread_name_prefix="probe") as pool:
        return dict(zip((name for name, _, _ in scopes), pool.map(probe, scopes)))


def home_snapshot(home):
    """Names, sizes and modification times under the optimizer CODEX_HOME (contents are never read)."""
    snapshot = {}
    for path in sorted(home.rglob("*")) if home.is_dir() else ():
        try:
            if path.is_file():
                info = path.stat()
                snapshot[path.relative_to(home).as_posix()] = (info.st_size, info.st_mtime_ns)
        except OSError:
            continue
    return snapshot


def home_changes(before, after):
    return {"created": sorted(set(after) - set(before)), "deleted": sorted(set(before) - set(after)),
            "modified": sorted(k for k in set(before) & set(after) if before[k] != after[k])}


def probe_verdict(results, live_probe=None):
    if all(r["passed"] for r in results.values()):
        return "model-free probe passed"
    failed_available = [n for n, r in results.items() if r["available"] and not r["passed"]]
    if failed_available:
        raise Blocked(f"Isolation probe FAILED for {failed_available[:3]}; refusing to run. See security/ probe files.")
    if live_probe and live_probe.get("passed"):
        return "model-free probe unavailable; user-approved live probe passed"
    raise Blocked("The model-free sandbox probe could not run. Re-run with --execute --security-probe to approve "
                  "one live probe call (counted separately from agent.max_calls), or fix the local Codex sandbox.")


class Session:
    def __init__(self, directory):
        self.dir = directory
        self.state_path = directory / "state.json"

    @property
    def id(self):
        return self.dir.name

    def load(self):
        return read_json(self.state_path)

    def save(self, state):
        atomic_json(self.state_path, state)

    @contextmanager
    def lock(self):
        path = self.dir / ".lock"
        with path.open("a+b") as handle:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise Blocked(f"Session {self.id} is already running") from exc
            else:
                import fcntl
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise Blocked(f"Session {self.id} is already running") from exc
            yield


class Runtime:
    """Local executables and environment for live calls; replaced by fakes in tests."""

    def __init__(self, codex, python, home, env, cli_version, invoke=subprocess.run, sandbox_runner=subprocess.run):
        self.codex, self.python, self.home, self.env = codex, python, home, env
        self.cli_version, self.invoke, self.sandbox_runner = cli_version, invoke, sandbox_runner


def discover_runtime(require_auth=True):
    home = isolation.optimizer_home()
    problems = isolation.home_problems(home, require_auth=require_auth)
    if problems:
        raise Blocked("; ".join(problems))
    if os.name != "nt":
        raise Blocked("Live analysis requires native Windows MXC")
    codex = executable(options(), os.environ.get("CODEX_BIN"))
    python = python_runtime()
    if ROOT.is_relative_to(python.parent) or home.is_relative_to(python.parent):
        raise Blocked("The Python runtime directory contains the repository or the optimizer home")
    env = isolation.agent_env(home)
    with tempfile.TemporaryDirectory(prefix="fahl-opt-") as work:
        version = runtime_probe([str(codex), "--version"], env, work, "Codex version check").strip()
        if require_auth:
            runtime_probe([str(codex), "login", "status"], env, work, "Codex login status (optimizer home)")
    return Runtime(codex, python, home, env, version)


def new_state(session_id, ctx):
    return {"format": "analysis-session-v1", "session_id": session_id, "experiment_id": ctx.plan.experiment_id,
            "plan_sha256": ctx.plan.sha256, "created_at": utc_stamp(), "status": "staged", "mode": ctx.kind,
            "runs": list(ctx.involved_runs), "instructions_version": ctx.instructions_version,
            "budget": {"max_calls": ctx.plan.max_calls, "calls_started": 0, "security_probe_calls": 0,
                       "solver_calls": 0},
            "uids": {uid: {"status": "pending", "attempts": 0, "finding_status": None}
                     for uid in ctx.selection["call_order"]},
            "synthesis": {"status": "pending", "attempts": 0}, "calls": [], "live_probe": None, "messages": []}


def session_paths(uids):
    """Session-relative paths the controller may write (attempt numbers up to 99), for the preflight."""
    paths = ["analysis/archive/synthesis-attempt-99/synthesis_output.json", "codex/security-probe/attempt-99/invocation.json"]
    for uid in uids:
        paths += [f"codex/uid-{uid}/attempt-99/{name}" for name in
                  ("invocation.json", "output.schema.json", "last_message.json", "events.jsonl")]
        paths += [f"security/probe-uid-{uid}.json", f"analysis/per_uid/{uid}.json",
                  f"analysis/archive/per_uid/{uid}.attempt-99.json",
                  f"analysis/archive/per_uid/{uid}.attempt-99.citation-check-v1-99.json",
                  f"analysis/archive/synthesis-attempt-99/inputs/{uid}.json"]
    return paths


def _writable_retry(function, path, _):
    # OneDrive marks synced folders read-only, which makes os.rmdir fail with "Access is denied".
    os.chmod(path, stat.S_IWRITE)
    function(path)


def remove_tree(path):
    if path.exists():
        shutil.rmtree(path, onexc=_writable_retry)


def path_preflight(sessions_root, session_id, uids):
    """Write and read back a file as long as the longest session path, before anything is staged.

    The session tree uses extended-length paths, so this normally passes however deep the repository is;
    it turns any remaining filesystem limit into a clear error instead of a half-created session.
    """
    longest = max(len(rel) for rel in session_paths(uids))
    plain = len(str(isolation.plain_path(sessions_root)))
    total = plain + 1 + len(session_id) + 1 + longest
    test = sessions_root / f".preflight-{os.urandom(3).hex()}"
    # Same total length as the longest real path: <root>/<test dir>/<filler dirs>/<file>.
    budget = total - plain - 1 - len(test.name) - 1
    parts = []
    while budget > 60:
        parts.append("d" * 50)
        budget -= 51
    target = test.joinpath(*parts, "f" * max(budget, 1))
    created = [p for p in (sessions_root, *sessions_root.parents) if not p.exists()]
    try:
        target.parent.mkdir(parents=True)
        atomic_json(target, {"preflight": True})
        read_json(target)
    except OSError as exc:
        raise Blocked(f"The sessions directory cannot hold paths of {total} characters ({exc.strerror}). "
                      "Move the repository to a shorter path") from exc
    finally:
        remove_tree(test)
        for folder in created:  # leave no trace when the root did not exist yet (e.g. --check)
            try:
                os.chmod(folder, stat.S_IWRITE)
                folder.rmdir()
            except OSError:
                break
    return total


def staging_path_check(staging, final=None):
    """Staged files are read by Codex, MXC and the agent's shell, which may not support long paths.

    `final` is where the files will live in a real session (for --check, which stages elsewhere).
    """
    prefix = len(str(final or staging))
    longest = max((prefix + 1 + len(p.relative_to(staging).as_posix()) for p in staging.rglob("*")), default=0)
    if longest > isolation.MAX_PATH:
        raise Blocked(f"A staged path has {longest} characters (limit {isolation.MAX_PATH}); "
                      "set a shorter OPTIMIZER_STAGING_DIR in .env.optimizer")
    return longest


def create_session(plan_path, roots=None, shared=None):
    """`roots` is (sessions_root, staging_root); defaults: the campaign's sessions folder and the staging root."""
    raw = plan_path.read_bytes()
    plan = parse_plan(raw)
    sessions_root, staging_root = plan_roots(plan, roots, shared)
    ctx = make_context(plan, sessions_root, **(shared or {}))
    session_id = f"{plan.experiment_id}-{utc_stamp()}-{os.urandom(3).hex()}"
    directory = sessions_root / session_id
    staging = staging_root / session_id
    path_preflight(sessions_root, session_id, ctx.selection["call_order"])
    directory.mkdir(parents=True)
    atomic_bytes(directory / "plan.md", raw)
    atomic_bytes(directory / "plan.sha256", (plan.sha256 + "\n").encode())
    atomic_bytes(directory / "selection.json", encode(ctx.selection))
    (directory / "analysis").mkdir()
    atomic_bytes(directory / "analysis" / ctx.census_file, encode(ctx.census))
    entries = ctx.stage(staging)
    ctx.save_context(directory)
    staging_path_check(staging)
    ctx.write_synthesis_base(staging)
    result = scan(staging, ctx.forbidden)
    manifest = {"format": "input-manifest-v1", "controller_only": True, "staging": str(staging),
                "plan_sha256": plan.sha256, "runs": list(ctx.involved_runs), "split": "train",
                "train_uids_staged": ctx.selection["call_order"], "files": entries, "scan": result}
    atomic_json(directory / "input_manifest.json", manifest)
    session = Session(directory)
    state = new_state(session_id, ctx)
    if result["hits"]:
        state["status"] = "blocked_contamination"
        session.save(state)
        raise Blocked(f"Staged content names {len(result['hits'])} Validation/companion UID(s); see input_manifest.json")
    session.save(state)
    return session, ctx


def session_directory(reference, sessions_root):
    """A session ID under the sessions root, or a path to a session directory."""
    path = Path(reference)
    if path.is_absolute() or len(path.parts) > 1:
        return isolation.long_path(path)
    if sessions_root is None:
        raise ValueError("Give the session path, or --campaign with a session ID")
    return sessions_root / reference


def open_session(reference, roots=None, shared=None):
    directory = session_directory(reference, roots[0] if roots else None)
    if not (directory / "state.json").is_file():
        raise ValueError(f"Session not found: {directory}")
    raw = (directory / "plan.md").read_bytes()
    plan = parse_plan(raw)
    sessions_root = roots[0] if roots else directory.parent  # opened from its campaign's sessions folder
    if plan.sha256 != (directory / "plan.sha256").read_text(encoding="utf-8").strip():
        raise Blocked("Frozen plan copy changed")
    ctx = make_context(plan, sessions_root, **(shared or {}))
    if encode(ctx.census) != (directory / "analysis" / ctx.census_file).read_bytes():
        raise Blocked("Canonical data no longer reproduces the session census")
    saved = read_json(directory / "selection.json")
    if {k: v for k, v in saved.items() if k != "python_version"} != \
            {k: v for k, v in ctx.selection.items() if k != "python_version"}:
        raise Blocked("Selection no longer reproduces the saved selection")
    return Session(directory), ctx


def staging_dir(session):
    return Path(read_json(session.dir / "input_manifest.json")["staging"])


def _record_call(state, kind, uid, attempt, call_dir, version=INSTRUCTIONS_VERSION):
    state["budget"]["calls_started"] += kind != "security_probe"
    state["budget"]["security_probe_calls"] += kind == "security_probe"
    entry = {"kind": kind, "uid": uid, "attempt": attempt, "dir": str(call_dir.relative_to(call_dir.parents[2])),
             "status": "running", "started_at": utc_stamp(), "instructions_version": version}
    state["calls"].append(entry)
    return entry


def _finish_interrupted(state):
    for call in state["calls"]:
        if call["status"] == "running":
            call["status"] = "interrupted"


def _remaining(state):
    return state["budget"]["max_calls"] - state["budget"]["calls_started"]


def live_security_probe(session, ctx, runtime):
    staging = staging_dir(session)
    state = session.load()
    probe_dir = staging / "probe"
    probe_dir.mkdir(exist_ok=True)
    (probe_dir / "probe.py").write_text(isolation.PROBE_CODE, encoding="utf-8")
    name, roots, targets = probe_scope_list(ctx, staging, session.dir, runtime.home, runtime.python)[-1]
    roots = [probe_dir, *roots]
    present = [(k, p, e) for k, p, e, _ in targets if Path(p).exists()]
    missing = [str(p) for k, p, _, required in targets if required and not Path(p).exists()]
    spec = {"read": [str(p) for k, p, _ in present if k == "read"], "list": [str(p) for k, p, _ in present if k == "list"],
            "write": [str(p) for k, p, _ in present if k == "write"]}
    (probe_dir / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    attempt = state["budget"]["security_probe_calls"] + 1
    call_dir = session.dir / "codex" / "security-probe" / f"attempt-{attempt:02}"
    entry = _record_call(state, "security_probe", None, attempt, call_dir)
    session.save(state)
    meta, _ = run_call(call_dir, kind="security_probe", codex=runtime.codex, model=ctx.plan.model,
                       effort=ctx.plan.effort, instructions=DEVELOPER_INSTRUCTIONS, read_roots=roots,
                       python=runtime.python, schema=PROBE_SCHEMA,
                       prompt=probe_prompt(runtime.python, "probe.py", "spec.json"), cwd=probe_dir, env=runtime.env,
                       timeout=ctx.plan.timeout_seconds, cli_version=runtime.cli_version, invoke=runtime.invoke)
    output = "\n".join(observed_command_outputs(call_dir / "events.jsonl"))
    result = isolation.evaluate_probe(output, 0, present, missing)
    result["source"] = "observed command output in the event log"
    entry["status"] = meta["status"]
    state["live_probe"] = result
    session.save(state)
    (session.dir / "security").mkdir(exist_ok=True)
    atomic_json(session.dir / "security" / "probe-live.json", result)
    shutil.rmtree(probe_dir)
    return result


REGENERATE = "needs_regeneration"
SYNTHESIS_ARTIFACTS = ("synthesis_output.json", "failure_taxonomy.json", "hypotheses.json")


def _archive_json(session, relative, value):
    path = session.dir / "analysis" / "archive" / relative
    if path.exists():
        raise Blocked(f"Archive entry already exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, value)


def _free_archive_name(session, stem):
    archive, n = session.dir / "analysis" / "archive", 1
    while (archive / f"{stem}{'' if n == 1 else f'-{n}'}.json").exists():
        n += 1
    return f"{stem}{'' if n == 1 else f'-{n}'}.json"


def reassess_findings(session, ctx, state, staging, write=True):
    """Re-run the deterministic citation and encoding checks on saved findings (no model calls).

    A finding whose text carries encoding damage is archived and its UID returns to pending, so the next
    --execute reviews only that UID again. With write=False nothing is written (for --resume --check).
    """
    per_uid = session.dir / "analysis" / "per_uid"
    notes = []
    for uid in ctx.selection["call_order"]:
        path, info = per_uid / f"{uid}.json", state["uids"][uid]
        if info["status"] != DONE or not path.is_file():
            continue
        record = read_json(path)
        fresh = ctx.assess(record["finding"], uid, staging)
        if all(record.get(k, [] if k == "corrections" else None) == v for k, v in fresh.items() if k != "checker_version"):
            continue  # a newer checker that reaches the same verdicts changes nothing on disk
        old, new = record["status"], fresh["status"]
        previous = copy.deepcopy(record)
        record.update(fresh)
        info["finding_status"] = new
        if new != REGENERATE:
            # The model's finding is unchanged; only the deterministic assessment differs. Keep the old one.
            archived = _free_archive_name(session, f"per_uid/{uid}.attempt-{info['attempts']:02}."
                                                   f"{previous.get('checker_version', 'citation-check-v1')}")
            added = len(fresh["corrections"]) - len(previous.get("corrections", []))
            notes.append(f"{uid}: citation re-check ({fresh['checker_version']}) status {old} -> {new}"
                         + (f", {added} deterministic citation correction(s)" if added else "")
                         + f"; previous assessment kept at analysis/archive/{archived}")
            if write:
                _archive_json(session, archived, previous)
                atomic_json(path, record)
            continue
        info["status"] = "pending"
        notes.append(f"{uid}: saved finding contains encoding-damaged text "
                     f"({len(fresh['corrupted_text'])} field(s)); the record is archived and the UID reviewed again")
        if write:
            _archive_json(session, f"per_uid/{uid}.attempt-{info['attempts']:02}.json", record)
            unlink(path)
    state["messages"] += notes
    return notes


def synthesis_inputs(session, ctx, state):
    """What the synthesis call sees for each UID (None while any UID is pending); its fingerprint decides
    whether a completed synthesis is current."""
    per_uid = session.dir / "analysis" / "per_uid"
    inputs = {}
    for uid in ctx.selection["call_order"]:
        path = per_uid / f"{uid}.json"
        if state["uids"][uid]["status"] != DONE or not path.is_file():
            return None
        record = read_json(path)
        inputs[uid] = {"uid": uid, "group": record["group"], "status": record["status"],
                       "invalid_citations": record["invalid_citations"],
                       "scorer_disagreements": record["scorer_disagreements"], "finding": record["finding"]}
        if record.get("corrections"):  # only when present, so fingerprints of earlier syntheses stay valid
            inputs[uid]["citation_corrections"] = record["corrections"]
    return inputs


def version_notes(state, version=INSTRUCTIONS_VERSION):
    """Resuming with newer analysis instructions is allowed but never silent: each call records its version."""
    created = state.get("instructions_version")
    if created and created != version:
        note = (f"Session created with {created}; calls started from now on use {version} "
                "(recorded per call in state.json and the usage table)")
        if note not in state["messages"]:
            return [note]
    return []


def fingerprint(inputs):
    return sha(json.dumps(inputs, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _recorded_synthesis_inputs(state, staging):
    recorded = state["synthesis"].get("input_sha256")
    if recorded:
        return recorded
    # Sessions from before fingerprints: the inputs the synthesis call actually read are still staged.
    folder = staging / "synthesis" / "findings"
    return fingerprint({p.stem: read_json(p) for p in sorted(folder.glob("*.json"))}) if folder.is_dir() else None


def check_synthesis_current(session, ctx, state, staging, write=True):
    """Mark a completed synthesis stale when its per-UID inputs changed; archive it for audit."""
    synthesis = state["synthesis"]
    if synthesis["status"] != DONE:
        return []
    inputs = synthesis_inputs(session, ctx, state)
    if inputs is not None and fingerprint(inputs) == _recorded_synthesis_inputs(state, staging):
        return []
    attempt = synthesis["attempts"]
    synthesis["status"] = "stale"
    synthesis.setdefault("superseded", []).append({"attempt": attempt, "marked_stale_at": utc_stamp(),
                                                   "input_sha256": _recorded_synthesis_inputs(state, staging)})
    note = (f"Synthesis attempt {attempt} is stale (its per-UID inputs changed); it is archived under "
            f"analysis/archive/synthesis-attempt-{attempt:02}/ and synthesised again")
    state["messages"].append(note)
    if write:
        analysis = session.dir / "analysis"
        for name in ctx.synthesis_artifacts:
            if (analysis / name).is_file():
                _archive_json(session, f"synthesis-attempt-{attempt:02}/{name}", read_json(analysis / name))
                unlink(analysis / name)
        for path in sorted((staging / "synthesis" / "findings").glob("*.json")):
            _archive_json(session, f"synthesis-attempt-{attempt:02}/inputs/{path.name}", read_json(path))
    return [note]


def planned_resume_calls(ctx, state):
    pending = [u for u in ctx.selection["call_order"] if state["uids"][u]["status"] != DONE]
    synthesis = 0 if state["synthesis"]["status"] == DONE else 1
    return {"uid_reviews": pending, "synthesis": synthesis, "total": len(pending) + synthesis,
            "remaining_budget": _remaining(state)}


def resume_check(session, ctx):
    """What --resume --execute would do, without writing anything or calling a model."""
    state = copy.deepcopy(session.load())
    staging = staging_dir(session)
    verify_staging(staging, read_json(session.dir / "input_manifest.json")["files"])
    notes = version_notes(state, ctx.instructions_version)
    notes += reassess_findings(session, ctx, state, staging, write=False)
    notes += check_synthesis_current(session, ctx, state, staging, write=False)
    return state, notes, planned_resume_calls(ctx, state)


def run_session(session, ctx, runtime, *, security_probe=False):
    """Execute pending calls sequentially within budget. Safe to call again on resume."""
    with session.lock():
        state = session.load()
        if state["status"] == "blocked_contamination":
            raise Blocked("Session is blocked: staged contamination was detected")
        staging = staging_dir(session)
        verify_staging(staging, read_json(session.dir / "input_manifest.json")["files"])
        before = integrity_snapshot(ctx.involved_runs, ctx.runs_root)
        _finish_interrupted(state)
        state["messages"] += version_notes(state, ctx.instructions_version)
        reassess_findings(session, ctx, state, staging)
        check_synthesis_current(session, ctx, state, staging)
        session.save(state)
        (session.dir / "security").mkdir(exist_ok=True)
        results = probe_all(ctx, staging, session.dir, runtime.codex, runtime.python, runtime.env, runtime.home,
                            runner=runtime.sandbox_runner)
        for name, result in results.items():
            atomic_json(session.dir / "security" / f"probe-{name}.json", result)
        if security_probe:
            if all(r["available"] for r in results.values()):
                raise Blocked("The model-free probe ran; a live security probe is neither needed nor allowed")
            if not state.get("live_probe"):
                session.save(state)
                live_security_probe(session, ctx, runtime)
                state = session.load()
        state["isolation"] = probe_verdict(results, state.get("live_probe"))
        state["status"] = "reviewing"
        session.save(state)
        review_pending(session, ctx, runtime, state, staging)
        if all(state["uids"][u]["status"] == DONE for u in ctx.selection["call_order"]) \
                and state["synthesis"]["status"] != DONE:
            if _remaining(state) < 1:
                state["messages"].append("Budget reached before synthesis")
            else:
                synthesise(session, ctx, runtime, state, staging)
        state["status"] = ("complete" if state["synthesis"]["status"] == DONE else "incomplete")
        ctx.write_reports(session.dir, state)
        after = integrity_snapshot(ctx.involved_runs, ctx.runs_root)
        if after != before:
            state["status"] = "failed_integrity"
            session.save(state)
            raise Blocked("Protected dataset, scorer, solver or run files changed during the session")
        session.save(state)
        return state


def _launch_review(session, ctx, runtime, state, staging, uid):
    """Main thread only: count the call against the budget and record it before its process starts."""
    info = state["uids"][uid]
    info["attempts"] += 1
    call_dir = session.dir / "codex" / f"uid-{uid}" / f"attempt-{info['attempts']:02}"
    entry = _record_call(state, "uid_review", uid, info["attempts"], call_dir, ctx.instructions_version)
    session.save(state)
    roots = [staging / s for s in uid_scopes(uid)]
    call = dict(kind="uid_review", codex=runtime.codex, model=ctx.plan.model, effort=ctx.plan.effort,
                instructions=ctx.instructions, read_roots=roots, python=runtime.python, schema=ctx.uid_schema,
                prompt=ctx.uid_prompt(uid, staging, runtime.python),
                cwd=roots[0], env=runtime.env, timeout=ctx.plan.timeout_seconds, cli_version=runtime.cli_version,
                invoke=runtime.invoke)
    return entry, call_dir, call


def _accept_review(session, ctx, state, staging, uid, entry, meta, output):
    """Main thread only: judge one finished call and save the state."""
    info = state["uids"][uid]
    entry["status"] = meta["status"]
    if meta["status"] == DONE:
        try:
            assessment = ctx.assess(output, uid, staging)
        except ValueError as exc:
            entry.update(status="invalid_output", error=str(exc))
        else:
            record = {"uid": uid, "group": ctx.census["uids"][uid]["group"], "call": entry["dir"],
                      "instructions_version": ctx.instructions_version, "finding": output, **assessment}
            info["finding_status"] = assessment["status"]
            if assessment["status"] == REGENERATE:
                # Not judged: the raw output stays in the call directory; the UID stays pending.
                entry["finding_status"] = REGENERATE
                state["messages"].append(f"{uid}: output contains encoding-damaged text; it will be regenerated on resume")
            else:
                (session.dir / "analysis" / "per_uid").mkdir(parents=True, exist_ok=True)
                atomic_json(session.dir / "analysis" / "per_uid" / f"{uid}.json", record)
                info["status"] = DONE
    elif meta.get("error"):
        entry["error"] = meta["error"]
    session.save(state)


def review_pending(session, ctx, runtime, state, staging):
    """Review pending UIDs in call order with up to agent.concurrency Codex processes at once.

    Worker threads only run `codex exec` into their own call directory. This thread alone counts the budget,
    writes state.json and judges results, so concurrency 1 behaves exactly like the former sequential loop.
    A call is counted when it starts, so in-flight calls are already reserved; a new call starts only while
    the remaining budget covers it plus the synthesis. Results are accepted in completion order (call order on
    ties) and reports are sorted, so their content does not depend on timing. On Ctrl-C or an unexpected
    error nothing new starts, the running calls are awaited and recorded, and the error is re-raised; a call
    that never reports back stays "running" and is marked interrupted and retried on resume.
    """
    order = ctx.selection["call_order"]
    pending = [u for u in order if state["uids"][u]["status"] != DONE]
    running = {}
    pool = ThreadPoolExecutor(max_workers=ctx.plan.concurrency, thread_name_prefix="uid-review")
    try:
        while pending or running:
            while pending and len(running) < ctx.plan.concurrency:
                synthesis_reserve = 1 if state["synthesis"]["status"] != DONE else 0
                if _remaining(state) < 1 + synthesis_reserve:
                    state["messages"].append(f"Budget reached before reviewing {pending[0]}")
                    pending = []
                    break
                uid = pending.pop(0)
                entry, call_dir, call = _launch_review(session, ctx, runtime, state, staging, uid)
                running[pool.submit(run_call, call_dir, **call)] = (uid, entry)
            if not running:
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in sorted(done, key=lambda f: order.index(running[f][0])):
                uid, entry = running.pop(future)
                _accept_review(session, ctx, state, staging, uid, entry, *future.result())
    except BaseException:
        for future in sorted(running, key=lambda f: order.index(running[f][0])):
            uid, entry = running[future]
            try:
                meta, output = future.result()
            except Exception:  # noqa: BLE001 - the original error is re-raised below
                continue
            _accept_review(session, ctx, state, staging, uid, entry, meta, output)
        raise
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def synthesise(session, ctx, runtime, state, staging):
    findings_dir = staging / "synthesis" / "findings"
    if findings_dir.exists():
        shutil.rmtree(findings_dir)
    findings_dir.mkdir()
    inputs = synthesis_inputs(session, ctx, state)
    for uid, payload in inputs.items():
        atomic_json(findings_dir / f"{uid}.json", payload)
    hits = scan(staging / "synthesis", ctx.forbidden)["hits"]
    if hits:
        raise Blocked("Synthesis inputs name Validation/companion UIDs")
    state["synthesis"]["attempts"] += 1
    call_dir = session.dir / "codex" / "synthesis" / f"attempt-{state['synthesis']['attempts']:02}"
    schema, prompt, (instructions, version) = ctx.synthesis_call(staging, runtime.python, session.id)
    entry = _record_call(state, "synthesis", None, state["synthesis"]["attempts"], call_dir, version)
    state["synthesis"]["input_sha256"] = None
    session.save(state)
    roots = [staging / s for s in ctx.synthesis_scopes]
    meta, output = run_call(call_dir, kind="synthesis", codex=runtime.codex, model=ctx.plan.model,
                            effort=ctx.plan.effort, instructions=instructions, read_roots=roots,
                            python=runtime.python, schema=schema, prompt=prompt, cwd=roots[0],
                            env=runtime.env, timeout=ctx.plan.timeout_seconds, cli_version=runtime.cli_version,
                            invoke=runtime.invoke)
    entry["status"] = meta["status"]
    if meta["status"] != DONE:
        return
    try:
        ctx.accept_synthesis(session, state, output, inputs)
    except ValueError as exc:
        entry.update(status="invalid_output", error=str(exc))
        return
    state["synthesis"].update(status=DONE, input_sha256=fingerprint(inputs), instructions_version=version)


def check_plan(plan_path, roots=None, sandbox_runner=subprocess.run, discover=True, shared=None):
    """Everything `--check` reports, with zero model calls. Returns (report dict, blocking list)."""
    plan = parse_plan(plan_path.read_bytes())
    sessions_root, staging_root = plan_roots(plan, roots, shared)
    ctx = make_context(plan, sessions_root, **(shared or {}))
    blocking, notes = [], list(isolation.state_warnings(staging_root))
    home = isolation.optimizer_home()
    home_issues = isolation.home_problems(home)
    probes, home_effect = {}, None
    check_root = staging_root / ".checks" / f"check-{utc_stamp()}-{os.urandom(3).hex()}"
    try:
        staging, session_dir = check_root / "staging", check_root / "session"
        session_dir.mkdir(parents=True)
        (session_dir / "plan.md").write_bytes(plan.raw)
        session_id = f"{plan.experiment_id}-{utc_stamp()}-{os.urandom(3).hex()}"
        try:
            longest_session = path_preflight(sessions_root, session_id, ctx.selection["call_order"])
        except Blocked as exc:
            blocking.append(str(exc))
            longest_session = None
        ctx.stage(staging)
        try:
            longest_staged = staging_path_check(staging, staging_root / session_id)
        except Blocked as exc:
            blocking.append(str(exc))
            longest_staged = None
        ctx.write_synthesis_base(staging)
        scanned = scan(staging, ctx.forbidden)
        if scanned["hits"]:
            blocking.append(f"Contamination: {len(scanned['hits'])} Validation/companion UID hits in staging")
        if discover and os.name == "nt":
            try:
                codex = executable(options(), os.environ.get("CODEX_BIN"))
                home_before = home_snapshot(home)
                probes = probe_all(ctx, staging, session_dir, codex, python_runtime(), isolation.agent_env(home),
                                   home, runner=sandbox_runner)
                home_effect = home_changes(home_before, home_snapshot(home))
            except ValueError as exc:
                notes.append(f"Probe not run: {exc}")
        else:
            notes.append("Model-free probe not run (requires native Windows and the Codex CLI)")
        failing = {n: r for n, r in probes.items() if not r["passed"]}
        if failing:
            blocking.append(f"Isolation probe did not pass for {len(failing)} of {len(probes)} scopes")
        files = sum(1 for p in staging.rglob("*") if p.is_file())
        staged_bytes = sum(p.stat().st_size for p in staging.rglob("*") if p.is_file())
    finally:
        shutil.rmtree(check_root, ignore_errors=True)
    report = {"plan": str(plan_path), "plan_sha256": plan.sha256, "experiment_id": plan.experiment_id,
              "runs": list(plan.runs), "objective": plan.objective, "approach": plan.approach,
              "memory": {"read": plan.memory_read, "write": plan.memory_write}, "agent": {"model": plan.model, "effort": plan.effort,
                                                 "max_calls": plan.max_calls, "timeout_seconds": plan.timeout_seconds,
                                                 "concurrency": plan.concurrency},
              **ctx.check_details(), "selection": ctx.selection, "staged_bytes": staged_bytes,
              "memory_dir": str(getattr(ctx, "memory_dir", "")) or None, "planned_calls": {"uid_reviews": len(ctx.selection["call_order"]),
                                                            "synthesis": 1, "total": ctx.planned_calls,
                                                            "retry_allowance": plan.max_calls - ctx.planned_calls},
              "staged_files": files, "scan": {k: v for k, v in scanned.items() if k != "hits"},
              "scan_hits": scanned["hits"], "probes": probes, "probe_home_changes": home_effect,
              "optimizer_home": str(home),
              "optimizer_home_issues": home_issues, "sessions_root": str(isolation.plain_path(sessions_root)),
              "longest_paths": {"session": longest_session, "staged": longest_staged},
              "staging_root": str(staging_root), "notes": notes}
    return report, blocking
