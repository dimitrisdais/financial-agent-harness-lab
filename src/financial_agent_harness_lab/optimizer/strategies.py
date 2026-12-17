"""Strategy intentions (solver/strategies.json): why each public strategy exists and what it was built on.

Checked against solver/harnesses.json (read by the frozen runner) and the prompt files. The published entries are
hand-written; the campaign controller adds entries when it registers or promotes a candidate."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SOLVER = ROOT / "solver"  # the default baseline; campaigns pass their own solver folder
FORMAT = "strategies-v1"
EVIDENCE = ("prompt_diff", "documentation", "both", "unknown")
KEYS = {"strategy", "name", "prompt_sha256", "based_on", "based_on_evidence", "objective", "approach",
        "historical_name", "sources", "notes"}
MAX_OBJECTIVE, MAX_APPROACH, MAX_NOTES = 300, 400, 600


def _text(entry, key, limit, errors, required=True):
    value = entry.get(key)
    if value is None and not required:
        return
    if not isinstance(value, str) or not value.strip() or "\n" in value or len(value) > limit:
        errors.append(f"{entry.get('strategy')}: {key} must be one line of 1-{limit} characters")


def validate(data, solver=SOLVER):
    """List of problems (empty when valid). Prompt hashes must match harnesses.json and the prompt files."""
    harnesses = json.loads((solver / "harnesses.json").read_text(encoding="utf-8"))["harnesses"]
    errors = []
    if data.get("format") != FORMAT:
        return [f"format must be {FORMAT}"]
    entries = data.get("strategies")
    if not isinstance(entries, list):
        return ["strategies must be a list"]
    ids = [e.get("strategy") for e in entries]
    if sorted(ids) != sorted(harnesses) or len(set(ids)) != len(ids):
        errors.append(f"strategies must list each harness once: expected {sorted(harnesses)}, got {ids}")
    for entry in entries:
        name = entry.get("strategy")
        if set(entry) != KEYS:
            errors.append(f"{name}: keys must be {sorted(KEYS)}")
            continue
        known = harnesses.get(name)
        if known:
            if entry["name"] != known["name"]:
                errors.append(f"{name}: name differs from harnesses.json")
            prompt = hashlib.sha256((solver / "harnesses" / f"{name}.txt").read_bytes()).hexdigest()
            if entry["prompt_sha256"] != known["prompt_sha256"] or prompt != known["prompt_sha256"]:
                errors.append(f"{name}: prompt_sha256 does not match harnesses.json and the prompt file")
        parent = entry["based_on"]
        if not (parent is None or parent in harnesses and parent != name
                or isinstance(parent, str) and parent.startswith("archive:")):
            errors.append(f"{name}: based_on must be null, another public strategy or 'archive:<name>'")
        if entry["based_on_evidence"] not in EVIDENCE:
            errors.append(f"{name}: based_on_evidence must be one of {', '.join(EVIDENCE)}")
        if parent is None and entry["based_on_evidence"] != "unknown":
            errors.append(f"{name}: an unknown parent needs based_on_evidence 'unknown'")
        _text(entry, "objective", MAX_OBJECTIVE, errors)
        _text(entry, "approach", MAX_APPROACH, errors)
        _text(entry, "notes", MAX_NOTES, errors, required=False)
        if not isinstance(entry["sources"], list) or not all(isinstance(s, str) for s in entry["sources"]):
            errors.append(f"{name}: sources must be a list of paths")
    by_id = {e.get("strategy"): e for e in entries}
    for name in by_id:
        seen, current = set(), name
        while current in by_id and current not in seen:
            seen.add(current)
            current = by_id[current].get("based_on")
        if current in seen:
            errors.append(f"{name}: based_on chain has a cycle")
    incumbent = data.get("incumbent") or {}
    if "run" not in incumbent or not (incumbent["run"] is None or isinstance(incumbent["run"], str)):
        errors.append("incumbent.run must name a run ID (null before the first baseline run)")
    return errors


def load(solver=SOLVER):
    path = solver / "strategies.json"
    raw = path.read_bytes()
    data = json.loads(raw.decode("utf-8"))
    errors = validate(data, solver)
    if errors:
        raise ValueError("Invalid solver/strategies.json: " + "; ".join(errors))
    return {**data, "sha256": hashlib.sha256(raw).hexdigest()}


def lineage(data, name):
    """Strategy followed by its public ancestors, e.g. S5 -> ['S5', 'S4', 'S3', 'S2', 'S1', 'archive:V001']."""
    by_id = {e["strategy"]: e for e in data["strategies"]}
    chain = [name]
    while chain[-1] in by_id and by_id[chain[-1]]["based_on"]:
        chain.append(by_id[chain[-1]]["based_on"])
    return chain


def strategies_markdown(data):
    lines = ["", "## Strategy intentions", "",
             f"From `solver/strategies.json` (sha256 `{data['sha256'][:16]}…`). Incumbent: `{data['incumbent']['run'] or 'no run yet'}`. "
             f"{data['incumbent']['note']}", "",
             "| Strategy | Historical | Based on (evidence) | Objective | Approach |", "|---|---|---|---|---|"]
    for e in data["strategies"]:
        lines.append(f"| {e['strategy']} {e['name']} | {e['historical_name'] or 'unknown'} | "
                     f"{e['based_on'] or 'unknown'} ({e['based_on_evidence']}) | {e['objective']} | {e['approach']} |")
    return lines
