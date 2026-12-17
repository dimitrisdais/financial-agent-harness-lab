"""Build Train-only, allowlisted staging inputs from canonical run packages.

The originals are read here, outside any agent sandbox. Mixed-split files are rebuilt as
filtered Train-only copies; the agent never sees the source files. Provenance is kept in a
controller-only manifest stored with the session, not in staging.
"""
import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from ..evidence import package_path
from . import citecheck
from score import INPUTS, ROOT, rows

RENAMED = {"AGENTS.md": "solver-AGENTS.md.txt"}
SNAPSHOT_STAGED = ("prompt.txt", "task-instructions.txt", "answer.schema.json", "launch.template.json")
UID_TEXT = re.compile(r"[0-9a-f]{32}")
CITATION_TOOL = "shared/tools/citecheck.py"  # the controller's own checker, staged verbatim for the agent


def sha(data):
    return hashlib.sha256(data).hexdigest()


def dumps(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


class Stager:
    def __init__(self, root):
        self.root = root
        self.entries = []

    def write(self, relative, data, source, source_sha, transform):
        pure = PurePosixPath(relative)
        if pure.is_absolute() or ".." in pure.parts:
            raise ValueError(f"Invalid staging path {relative}")
        path = self.root.joinpath(*pure.parts)
        if path.exists():
            raise ValueError(f"Staging collision at {relative}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.entries.append({"staged": relative, "staged_sha256": sha(data), "source": source,
                             "source_sha256": source_sha, "transform": transform})


def repo_relative(path):
    """Repository-relative provenance path (controller-only manifest). Campaign packages may use extended-length
    paths; those are compared in their ordinary form."""
    from .isolation import plain_path
    plain = Path(plain_path(path)).resolve()
    try:
        return plain.relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return plain.as_posix()


def _folder(runs_root, run):
    return Path(runs_root[run]) if isinstance(runs_root, dict) else runs_root / run


def train_record_bytes(dataset, uid):
    return dumps(dataset["train", uid])


def stage_run_shared(stager, run, folder, package, census, snapshot_ids):
    base = f"shared/runs/{run}"
    for name in ("config.json",):
        data = (folder / name).read_bytes()
        stager.write(f"{base}/{name}", data, repo_relative(folder / name), sha(data), "copy")
    scores_path, usage_path, results_path, evidence_path = (folder / n for n in
        ("scores.json", "token_usage.json", "results.jsonl", "evidence.json"))
    scores = json.loads(scores_path.read_bytes())
    stager.write(f"{base}/scores.train.json",
                 dumps({"policy": scores["policy"], "reference_modes": {"train": scores["reference_modes"]["train"]}}),
                 repo_relative(scores_path), sha(scores_path.read_bytes()), "filter:train-split-only")
    usage = json.loads(usage_path.read_bytes())
    stager.write(f"{base}/token_usage.train.json", dumps({"train": usage["train"]}),
                 repo_relative(usage_path), sha(usage_path.read_bytes()), "filter:train-split-only")
    train_rows = [row for row in rows(results_path) if row["split"] == "train"]
    stager.write(f"{base}/results.train.jsonl",
                 b"".join((json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n").encode() for r in train_rows),
                 repo_relative(results_path), sha(results_path.read_bytes()), "filter:train-rows-only")
    catalog = package["evidence"]
    train_paths = {a["path"] for a in package["attempts"] if a["split"] == "train" and not a["companion"]}
    filtered = {"format": catalog["format"], "run_id": catalog["run_id"], "state": catalog["state"],
                "default_snapshot": catalog["default_snapshot"] if catalog["default_snapshot"] in snapshot_ids else None,
                "snapshots": {k: v for k, v in catalog["snapshots"].items() if k in snapshot_ids},
                "train_attempts": [e for e in catalog["attempts"] if e["path"] in train_paths],
                "train_retry_links": {k: v for k, v in catalog["retry_links"].items() if k in train_paths},
                "withheld_mixed_fields": ["coverage", "sources", "payload_sha256", "frozen"]}
    stager.write(f"{base}/evidence.train.json", dumps(filtered), repo_relative(evidence_path),
                 sha(evidence_path.read_bytes()), "filter:train-attempts-and-used-snapshots")
    for snapshot in sorted(snapshot_ids):
        for name in SNAPSHOT_STAGED:
            source = package_path(folder, f"solver/snapshots/{snapshot}/{name}")
            if source.is_file():
                data = source.read_bytes()
                stager.write(f"{base}/snapshots/{snapshot}/{name}", data, repo_relative(source), sha(data), "copy")


def stage_uid(stager, uid, runs, dataset, census, packages, runs_root):
    base = f"uids/{uid}"
    record = train_record_bytes(dataset, uid)
    stager.write(f"{base}/record.json", record, "data/train.jsonl", INPUTS["data/train.jsonl"],
                 "extract:train-record")
    row = census["uids"][uid]
    stager.write(f"{base}/census.json", dumps({"uid": uid, "baseline": census["baseline"],
                                               "comparison": census.get("comparison"), **row}),
                 "derived", None, "derived:paired-census-row")
    for run in runs:
        folder = _folder(runs_root, run)
        result = next(r for r in rows(folder / "results.jsonl") if r["split"] == "train" and r["uid"] == uid)
        stager.write(f"{base}/runs/{run}/result.json", dumps(result), repo_relative(folder / "results.jsonl"),
                     sha((folder / "results.jsonl").read_bytes()), "filter:one-train-row")
        for attempt in packages[run]["attempts"]:
            if attempt["uid"] != uid or attempt["split"] != "train" or attempt["companion"]:
                continue
            source_dir = package_path(folder, attempt["path"])
            for path in sorted(source_dir.iterdir()):
                if path.is_symlink() or not path.is_file():
                    raise ValueError(f"Unexpected non-file trace entry: {path.name}")
                data = path.read_bytes()
                name = RENAMED.get(path.name, path.name)
                stager.write(f"{base}/runs/{run}/attempts/{attempt['attempt_id']}/{name}", data,
                             repo_relative(path), sha(data),
                             "copy:renamed-instruction-file" if name != path.name else "copy")


def forbidden_uids(dataset, runs_root):
    """Validation UIDs and the companion UIDs found in any run package. `runs_root` is a runs directory or an
    iterable of package folders (campaigns pass their own folders plus the original runs directory)."""
    validation = {uid for split, uid in dataset if split == "validation"}
    companion = set()
    folders = runs_root.iterdir() if isinstance(runs_root, Path) else runs_root
    for folder in folders:
        folder = Path(folder)
        trace = folder / "traces" / "companion"
        if trace.is_dir():
            companion.update(p.name for p in trace.iterdir() if UID_TEXT.fullmatch(p.name))
    train = {uid for split, uid in dataset if split == "train"}
    if companion & train:
        raise ValueError("Companion UIDs overlap the Train split; staging cannot classify them")
    return {"validation": validation, "companion": companion}


def scan(root, forbidden):
    """Fail closed if any staged path or content names a Validation or companion UID."""
    every = forbidden["validation"] | forbidden["companion"]
    pattern = re.compile("|".join(sorted(every)), re.I) if every else None
    hits = []
    files = 0
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            hits.append({"path": path.relative_to(root).as_posix(), "reason": "symlink"})
            continue
        if not path.is_file():
            continue
        files += 1
        rel = path.relative_to(root).as_posix()
        text = rel + "\n" + path.read_bytes().decode("utf-8", errors="replace")
        if pattern:
            for match in {m.group(0).lower() for m in pattern.finditer(text)}:
                kind = "validation" if match in forbidden["validation"] else "companion"
                hits.append({"path": rel, "reason": f"{kind} UID", "uid": match})
    return {"files_scanned": files, "validation_uids": len(forbidden["validation"]),
            "companion_uids": len(forbidden["companion"]), "hits": hits}


def stage_all(staging, plan, dataset, census, packages, selection, runs_root):
    if staging.exists():
        raise ValueError(f"Staging directory already exists: {staging}")
    staging.mkdir(parents=True)
    stager = Stager(staging)
    selected = selection["call_order"]
    for uid in selected:
        stage_uid(stager, uid, plan.runs, dataset, census, packages, runs_root)
    for run in plan.runs:
        used = {a["snapshot"] for a in packages[run]["attempts"] if a["split"] == "train" and not a["companion"]}
        stage_run_shared(stager, run, _folder(runs_root, run), packages[run], census, used)
    tool = Path(citecheck.__file__)
    stager.write(CITATION_TOOL, tool.read_bytes(), repo_relative(tool), sha(tool.read_bytes()), "copy:controller-citation-tool")
    (staging / "synthesis").mkdir()
    return stager.entries


def verify_staging(staging, entries):
    """Detect any change to staged inputs since the manifest was written."""
    expected = {e["staged"]: e["staged_sha256"] for e in entries}
    actual = {}
    for path in staging.rglob("*"):
        if path.is_file():
            rel = path.relative_to(staging).as_posix()
            if not rel.startswith(("synthesis/", "probe/")):
                actual[rel] = sha(path.read_bytes())
    if actual != expected:
        changed = sorted(set(actual) ^ set(expected) | {k for k in actual if k in expected and actual[k] != expected[k]})
        raise ValueError(f"Staged inputs changed since staging: {changed[:5]}")
