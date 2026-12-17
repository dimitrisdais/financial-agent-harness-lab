"""Lightweight semantic memory: short, evidence-linked lessons plus an append-only change log.

<campaign>/memory/lessons.json   active lessons (rewritten atomically)
<campaign>/memory/changes.jsonl  every applied or rejected operation, with previous and new content

Python validates and applies every update; there is no approval gate and no Git requirement. One writer at a
time (a lock file). Lessons never cite other lessons: memory is not independent evidence.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re

from . import files

FORMAT = "lessons-v1"
KINDS = ("observation", "diagnosis", "hypothesis", "tested_conclusion")
OPERATIONS = ("add", "revise", "retire", "skip")
CONTENT_KEYS = ("kind", "text", "scope", "support", "evidence")
SCOPE_KEYS = ("strategies", "models", "efforts")
MAX_TEXT, MAX_SUPPORT, MAX_REASON, MAX_EVIDENCE = 600, 300, 300, 12
LESSON_ID = re.compile(r"L[0-9]{3,}")
UID = re.compile(r"[a-f0-9]{32}")


class LessonStoreError(ValueError):
    pass


class MemoryLocked(LessonStoreError):
    pass


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def paths(directory):
    directory = Path(directory)
    return directory / "lessons.json", directory / "changes.jsonl", directory / ".lock"


def empty():
    return {"format": FORMAT, "lessons": []}


def read(directory):
    """(memory dict, sha256 of lessons.json bytes or None). A missing file is an empty memory."""
    lessons, _, _ = paths(directory)
    if not lessons.is_file():
        return empty(), None
    raw = lessons.read_bytes()
    data = json.loads(raw.decode("utf-8"))
    if data.get("format") != FORMAT or not isinstance(data.get("lessons"), list):
        raise LessonStoreError(f"{lessons} is not {FORMAT}")
    return data, hashlib.sha256(raw).hexdigest()


def changes(directory):
    _, log, _ = paths(directory)
    if not log.is_file():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


class Context:
    """What evidence references are checked against: registered runs, Train UIDs, strategies, sessions."""

    def __init__(self, runs, train_uids, strategies, models, efforts, sessions_root, current=None):
        self.current = current or {}  # {session_id: findings dict} for a session whose reports are not written yet
        self.runs, self.train_uids = set(runs), set(train_uids)
        self.strategies, self.models, self.efforts = set(strategies), set(models), set(efforts)
        self.sessions_root = Path(sessions_root) if sessions_root else None

    def session_findings(self, session):
        """findings.json of a Train session, or None when the session is not available locally."""
        if session in self.current:
            return self.current[session]
        if not self.sessions_root or not re.fullmatch(r"[A-Za-z0-9_.-]+", session):
            return None
        path = self.sessions_root / session / "analysis" / "findings.json"
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))


def build_context(runs_root, dataset, sessions_root, solver=None, current=None):
    """Context from the registered runs, the Train split, harnesses.json and the sessions root. `runs_root` is
    the original runs directory or a campaign's {run_id: folder} mapping; `solver` the campaign solver folder."""
    from .history import registered_runs
    from .plan import EFFORTS, MODEL_ALLOWLIST
    from .strategies import SOLVER
    harnesses = json.loads(((solver or SOLVER) / "harnesses.json").read_text(encoding="utf-8"))["harnesses"]
    return Context(registered_runs(runs_root), [uid for split, uid in dataset if split == "train"], harnesses,
                   MODEL_ALLOWLIST, EFFORTS, sessions_root, current)


def campaign_context(campaign, dataset, current=None):
    """Evidence context of one campaign: only its own runs, strategies and sessions are valid references."""
    return build_context(campaign.run_folders(), dataset, campaign.sessions_dir, campaign.solver_dir, current)


def check_evidence(ref, ctx):
    """(errors, unavailable) for one evidence reference."""
    if not isinstance(ref, dict):
        return ["evidence entries must be objects"], []
    if "lesson" in ref or any(isinstance(v, str) and LESSON_ID.fullmatch(v) for v in ref.values()):
        return ["lessons cannot cite other lessons as evidence"], []
    keys = set(ref)
    if keys in ({"run"}, {"run", "uid"}):
        errors = [] if ref["run"] in ctx.runs else [f"unknown run {ref['run']!r}"]
        if "uid" in ref and ref["uid"] not in ctx.train_uids:
            errors.append(f"uid {ref['uid']!r} is not a Train question")
        return errors, []
    if keys == {"strategy"}:
        return ([] if ref["strategy"] in ctx.strategies else [f"unknown strategy {ref['strategy']!r}"]), []
    if keys == {"session", "finding", "status"}:
        if ref["status"] != "established":
            return ["only established findings may support a lesson; mention unverified ones as open leads"], []
        if not (isinstance(ref["finding"], str) and UID.fullmatch(ref["finding"])):
            return [f"finding must be a question UID, got {ref['finding']!r}"], []
        found = ctx.session_findings(str(ref["session"]))
        if found is None:
            return [], [f"session {ref['session']} is not available locally"]
        if found.get("split") != "train":
            return [f"session {ref['session']} is not a Train session"], []
        if ref["finding"] not in found.get("established", []):
            return [f"finding {ref['finding'][:8]} is not established in session {ref['session']}"], []
        return [], []
    return [f"unsupported evidence reference keys {sorted(keys)}; use run(+uid), strategy, "
            "or session+finding+status"], []


def check_content(content, ctx):
    """(errors, unavailable) for the lesson fields a proposal supplies."""
    errors, unavailable = [], []
    if not isinstance(content, dict) or set(content) != set(CONTENT_KEYS):
        return [f"lesson must have exactly the keys {', '.join(CONTENT_KEYS)}"], []
    if content["kind"] not in KINDS:
        errors.append(f"kind must be one of {', '.join(KINDS)}")
    for key, limit in (("text", MAX_TEXT), ("support", MAX_SUPPORT)):
        value = content[key]
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            errors.append(f"{key} must be 1-{limit} characters")
    scope = content["scope"]
    if not isinstance(scope, dict) or set(scope) != set(SCOPE_KEYS):
        errors.append(f"scope must have exactly the keys {', '.join(SCOPE_KEYS)} (empty list = any)")
    else:
        for key, allowed in (("strategies", ctx.strategies), ("models", ctx.models), ("efforts", ctx.efforts)):
            if not isinstance(scope[key], list) or not set(scope[key]) <= allowed:
                errors.append(f"scope.{key} must list known values: {sorted(allowed)}")
    evidence = content["evidence"]
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= MAX_EVIDENCE:
        errors.append(f"evidence must list 1-{MAX_EVIDENCE} references")
    else:
        for ref in evidence:
            bad, missing = check_evidence(ref, ctx)
            errors += bad
            unavailable += missing
    if content["kind"] == "tested_conclusion" and not any("session" in r for r in evidence or []
                                                          if isinstance(r, dict)):
        errors.append("a tested_conclusion must cite the session that evaluated the change")
    return errors, unavailable


def check(directory, ctx):
    """Re-validate the stored memory. Missing sessions are reported as unavailable evidence, not errors."""
    data, digest = read(directory)
    errors, unavailable, ids = [], [], set()
    log = changes(directory)
    last = {}
    for entry in log:
        if entry.get("status") == "applied" and entry.get("id"):
            last[entry["id"]] = entry
    for lesson in data["lessons"]:
        lid = lesson.get("id")
        if not isinstance(lid, str) or not LESSON_ID.fullmatch(lid) or lid in ids:
            errors.append(f"bad or repeated lesson id {lid!r}")
        ids.add(lid)
        content = {k: lesson.get(k) for k in CONTENT_KEYS}
        bad, missing = check_content(content, ctx)
        errors += [f"{lid}: {e}" for e in bad]
        unavailable += [f"{lid}: {m}" for m in missing]
        logged = last.get(lid)
        if not logged or logged.get("new") != lesson:
            errors.append(f"{lid}: active content does not match the change log")
    for lid, entry in last.items():
        if entry["op"] != "retire" and lid not in ids:
            errors.append(f"{lid}: in the change log but missing from lessons.json")
    return {"sha256": digest, "lessons": len(data["lessons"]), "changes": len(log),
            "errors": errors, "unavailable": unavailable}


@contextmanager
def lock(directory, holder):
    """Single writer: refuse while another session holds the memory lock."""
    _, _, path = paths(directory)
    Path(directory).mkdir(parents=True, exist_ok=True)
    try:
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise MemoryLocked(f"memory is locked by: {path.read_text(encoding='utf-8', errors='replace')!r}; "
                           f"remove {path} only if that writer is no longer running") from None
    try:
        os.write(handle, holder.encode("utf-8"))
        os.close(handle)
        yield
    finally:
        files.unlink(path)


def _next_id(data, log):
    used = [int(x["id"][1:]) for x in data["lessons"]]
    used += [int(e["id"][1:]) for e in log if e.get("status") == "applied" and e.get("id")]
    return f"L{max(used, default=0) + 1:03d}"


def _append(log_path, entry):
    with open(log_path, "a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def apply(directory, proposals, ctx, origin, write=True):
    """Validate and apply proposals in order. `origin` is {"session": id-or-None, "split": "train",
    "instructions_version": str-or-None, "actor": str}. Every proposal is logged as applied or rejected.
    With write=False nothing is written and the would-be results are returned (memory.write off)."""
    if origin.get("split", "train") != "train":
        raise LessonStoreError("only Train sessions may write memory")
    lessons_path, log_path, _ = paths(directory)
    results = []
    with lock(directory, f"{origin.get('session') or origin.get('actor')} {now()}") if write else _nolock():
        data, _ = read(directory)
        log = changes(directory)
        for proposal in proposals:
            entry = _one(data, log, proposal, ctx, origin)
            results.append(entry)
            if write:
                if entry["status"] == "applied":
                    files.atomic_json(lessons_path, data)
                _append(log_path, entry)
            log.append(entry)
    return results


@contextmanager
def _nolock():
    yield


def _one(data, log, proposal, ctx, origin):
    """Apply one proposal to `data` in memory; return its change-log entry."""
    entry = {"time": now(), "session": origin.get("session"), "actor": origin.get("actor"),
             "op": None, "id": None, "previous": None, "new": None, "reason": None, "status": "rejected",
             "errors": [], "unavailable": []}

    def reject(*errors):
        entry["errors"] = list(errors)
        return entry

    if not isinstance(proposal, dict) or proposal.get("op") not in OPERATIONS:
        return reject(f"op must be one of {', '.join(OPERATIONS)}")
    op, reason = proposal["op"], proposal.get("reason")
    entry.update(op=op, reason=reason)
    if not isinstance(reason, str) or not reason.strip() or len(reason) > MAX_REASON:
        return reject(f"reason must be 1-{MAX_REASON} characters")
    allowed = {"add": {"op", "reason", "lesson"}, "revise": {"op", "reason", "id", "base_version", "lesson"},
               "retire": {"op", "reason", "id", "base_version"}, "skip": {"op", "reason"}}[op]
    if set(proposal) != allowed:
        return reject(f"{op} takes exactly the keys {', '.join(sorted(allowed))}")
    if op == "skip":
        entry["status"] = "applied"
        return entry
    current = None
    if op in ("revise", "retire"):
        current = next((x for x in data["lessons"] if x["id"] == proposal["id"]), None)
        entry["id"] = proposal["id"]
        if current is None:
            return reject(f"no active lesson {proposal['id']!r}")
        if proposal["base_version"] != current["version"]:
            return reject(f"{current['id']} is at version {current['version']}, not {proposal['base_version']}")
        entry["previous"] = current
    if op == "retire":
        data["lessons"].remove(current)
        entry["status"] = "applied"
        return entry
    errors, unavailable = check_content(proposal["lesson"], ctx)
    entry["unavailable"] = unavailable
    if unavailable:
        errors.append("evidence must be available when a lesson is created or revised")
    if errors:
        return reject(*errors)
    lesson = {"id": current["id"] if current else _next_id(data, log),
              "version": current["version"] + 1 if current else 1,
              **{k: proposal["lesson"][k] for k in CONTENT_KEYS},
              "origin": {"session": origin.get("session"), "actor": origin.get("actor"),
                         "instructions_version": origin.get("instructions_version"), "created": entry["time"]}}
    if current:
        data["lessons"][data["lessons"].index(current)] = lesson
    else:
        data["lessons"].append(lesson)
    entry.update(id=lesson["id"], new=lesson, status="applied")
    return entry


def snapshot(directory):
    """What a session records about the memory it read: content and hash."""
    data, digest = read(directory)
    return {"sha256": digest, "lessons": data["lessons"]}


def memory_markdown(data):
    lines = ["", "## Semantic memory", ""]
    if not data["lessons"]:
        return lines + ["No active lessons."]
    for lesson in data["lessons"]:
        scope = "; ".join(f"{k}: {', '.join(v)}" for k, v in lesson["scope"].items() if v) or "any"
        refs = ", ".join(_ref(r) for r in lesson["evidence"])
        lines += [f"- **{lesson['id']} v{lesson['version']} ({lesson['kind']})** [{scope}] {lesson['text']} "
                  f"*Support:* {lesson['support']} *Evidence:* {refs}"]
    return lines


def _ref(ref):
    if "session" in ref:
        return f"`{ref['session'][:24]}…/{ref['finding'][:8]}`"
    if "strategy" in ref:
        return f"`{ref['strategy']}`"
    return f"`{ref['run']}`" + (f"/`{ref['uid'][:8]}`" if "uid" in ref else "")
