"""Train-only historical view across run packages: run catalog, per-question outcome matrix and a
deterministic historical-success selector. Generated on demand from the canonical packages and the frozen
scorer; nothing here is a second source of truth, and nothing makes a model call."""
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import sys

from ..run_format import load_run
from score import INPUTS, evaluate, evaluate_selection, rows
from .plan import EFFORTS, PlanError, parse_plan

HISTORY_FORMAT = "history-v1"
SELECTOR_VERSION = "historical-success-selector-v3"
SPLIT = "train"
# Execution dimension of one run x question cell. The verdict dimension (original/reviewed) is filled only
# when the run produced a structured answer (answered or unresolved).
EXECUTION = ("answered", "unresolved", "execution_failure", "not_attempted", "not_selected")
OUTCOMES = ("correct", "incorrect", "unresolved", "execution_failure", "not_evaluated")
SYMBOLS = {"correct": "+", "incorrect": "x", "unresolved": "?", "execution_failure": "!", "not_evaluated": "."}
SOURCE_FILES = ("config.json", "manifest.json", "evidence.json", "results.jsonl")
DIMENSIONS = ("harness", "model", "effort")
SELECTION_POLICY = (
    "Targets: Train UIDs the target run selected and did not answer reviewed-correct (incorrect, unresolved or "
    "execution failure). Successes: other runs reviewed-correct on the UID, each labelled by the configuration "
    "dimensions it differs in from the target (harness, model, effort, or a combination). Single-factor "
    "comparisons come first: one harness-only (closest prompt relative in the strategy based_on tree first, "
    "then the run with most Train questions correct where the target is not), "
    "one model-only and one effort-only success when available. "
    "Remaining slots: same model as the target first, then closest reasoning effort, then run ID; distinct "
    "harnesses first; one slot reserved for an other-model success when both kinds exist. Controls: other runs "
    "that answered incorrectly or unresolved, ordered by same model, same harness as the target, closest effort, "
    "then run ID. Tags and comparison labels describe outcomes and configurations only; they are not causal "
    "conclusions.")
REFERENCE_GROUPS = ("verified/unchanged", "verified/corrected", "mechanical_only", "open")


def file_sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def registered_runs(runs_root):
    """Run IDs of the generated public index, in index order; for a {run_id: folder} mapping, its keys."""
    if isinstance(runs_root, dict):
        return list(runs_root)
    return [entry["run_id"] for entry in json.loads((Path(runs_root) / "index.json").read_text(encoding="utf-8"))]


def run_folder(runs_root, run):
    """The package folder of `run`: runs_root is a runs directory or a {run_id: folder} mapping (campaigns)."""
    return Path(runs_root[run]) if isinstance(runs_root, dict) else Path(runs_root) / run


def outcome(cell):
    if cell["execution"] in ("not_attempted", "not_selected"):
        return "not_evaluated"
    if cell["execution"] in ("unresolved", "execution_failure"):
        return cell["execution"]
    return "correct" if cell["reviewed_correct"] else "incorrect"


def _verdicts(folder, package, answered, dataset):
    """Frozen-scorer verdicts for the answered selection rows (all of them for a complete run)."""
    if not answered:
        return {}
    if package["state"] == "complete":
        _, details = evaluate(folder, dataset, check_recorded=True)
    else:
        keys = {(r["split"], r["uid"]) for r in answered}
        selection = [row for row in package["manifest"]["selection"] if (row["split"], row["uid"]) in keys]
        _, details = evaluate_selection(folder.name, {"selection": selection}, answered, dataset)
    return {row["uid"]: row for row in details if row["split"] == SPLIT}


def run_view(folder, dataset, package=None):
    """Catalog entry and Train cells for one canonical package (complete, partial or failed)."""
    folder = Path(folder)
    package = package or load_run(folder, dataset)
    config, manifest = package["config"], package["manifest"]
    snapshots = package["evidence"]["snapshots"]
    selected = {row["uid"] for row in manifest["selection"] if row["split"] == SPLIT}
    attempts = defaultdict(list)
    for attempt in package["attempts"]:
        if attempt["split"] == SPLIT and not attempt["companion"]:
            attempts[attempt["uid"]].append(attempt)
    answered = [row for row in rows(folder / "results.jsonl") if row["split"] == SPLIT]
    results = {row["uid"]: row for row in answered}
    verdicts = _verdicts(folder, package, answered, dataset)
    train = sorted(uid for split, uid in dataset if split == SPLIT)
    cells = {}
    for uid in train:
        tried = sorted(attempts[uid], key=lambda a: a["attempt_id"])
        cell = {"execution": None, "original_correct": None, "reviewed_correct": None, "reviewed_match": None,
                "answer": None, "attempt_id": None, "attempt_path": None, "snapshot": None, "prompt_sha256": None,
                "attempts": [a["attempt_id"] for a in tried],
                "failed_attempts": [a["attempt_id"] for a in tried if a["status"] not in ("ok", "unresolved")],
                "token_usage": None}
        if uid not in selected:
            cell["execution"] = "not_selected"
        elif uid in results:
            result = results[uid]
            scored = next(a for a in tried if a["path"] == result["workspace"])
            verdict = verdicts[uid]
            cell.update(execution="answered" if result["status"] == "ok" else "unresolved",
                        original_correct=verdict["original"]["correct"],
                        reviewed_correct=verdict["reviewed"]["correct"],
                        reviewed_match=verdict["reviewed"]["match"], answer=result["answer"],
                        attempt_id=scored["attempt_id"], attempt_path=scored["path"], snapshot=scored["snapshot"],
                        prompt_sha256=snapshots[scored["snapshot"]]["prompt.txt"],
                        token_usage=(scored.get("events") or {}).get("token_usage"))
        else:
            cell["execution"] = "execution_failure" if tried else "not_attempted"
        cell["outcome"] = outcome(cell)
        cells[uid] = cell
    counts = {name: sum(c["execution"] == name for c in cells.values()) for name in EXECUTION}
    usage = [c["token_usage"] for c in cells.values() if c["token_usage"]]
    keys = sorted({k for u in usage for k in u})
    used = sorted({c["snapshot"] for c in cells.values() if c["snapshot"]})
    entry = {
        "run_id": folder.name, "harness": config["harness"], "strategy": config.get("name"),
        "model": config["model"], "effort": config["reasoning_effort"], "package_state": package["state"],
        "train": {"questions": len(train), "selected": len(selected), **counts,
                  "evaluated": counts["answered"] + counts["unresolved"],
                  "original_correct": sum(bool(c["original_correct"]) for c in cells.values()),
                  "reviewed_correct": sum(bool(c["reviewed_correct"]) for c in cells.values())},
        "train_token_usage": {"attributed_questions": len(usage),
                              "totals": {k: sum(u.get(k, 0) for u in usage) for k in keys} if usage else None},
        "snapshots": {s: snapshots[s]["prompt.txt"] for s in used},
        "source_sha256": {name: file_sha256(folder / name) for name in SOURCE_FILES if (folder / name).is_file()},
    }
    return entry, cells


def reference_info(record):
    review = record["review"]
    return {"status": review["status"], "label_change": review.get("label_change")}


def reference_group(ref):
    return ref["status"] if ref["status"] != "verified" else f"verified/{ref['label_change']}"


def comparison(base, run):
    """Configuration dimensions in which `run` differs from `base`: 'harness', 'model+effort', ..."""
    return "+".join(d for d in DIMENSIONS if run[d] != base[d]) or "same_config"


def build_history(dataset, runs_root, run_ids=None, packages=None):
    """Catalog plus full outcome matrix for the given runs (default: every registered run)."""
    runs_root = runs_root if isinstance(runs_root, dict) else Path(runs_root)
    run_ids = list(run_ids or registered_runs(runs_root))
    catalog, matrix = [], {}
    for run in run_ids:
        entry, cells = run_view(run_folder(runs_root, run), dataset, (packages or {}).get(run))
        catalog.append(entry)
        matrix[run] = cells
    uids = {}
    for split, uid in sorted(dataset):
        if split != SPLIT:
            continue
        outcomes = {run: matrix[run][uid] for run in run_ids}
        correct = [run for run in run_ids if outcomes[run]["outcome"] == "correct"]
        uids[uid] = {"reference": reference_info(dataset[split, uid]), "correct_runs": correct,
                     "outcome_counts": {name: sum(c["outcome"] == name for c in outcomes.values())
                                        for name in OUTCOMES},
                     "outcomes": outcomes}
    for entry in catalog:
        groups = defaultdict(lambda: {"questions": 0, "correct": 0})
        for info in uids.values():
            group = groups[reference_group(info["reference"])]
            group["questions"] += 1
            group["correct"] += info["outcomes"][entry["run_id"]]["outcome"] == "correct"
        entry["train_by_reference"] = {g: groups[g] for g in sorted(groups, key=_group_order)}
    return {"format": HISTORY_FORMAT, "split": SPLIT, "dataset_sha256": INPUTS[f"data/{SPLIT}.jsonl"],
            "outcome_definitions": {
                "correct": "answered and reviewed-correct",
                "incorrect": "answered, reviewed-incorrect",
                "unresolved": "the solver returned UNRESOLVED (scored as a miss)",
                "execution_failure": "selected and attempted, but no attempt produced a structured answer",
                "not_evaluated": "not selected by the run, or selected but never attempted"},
            "runs": catalog, "uids": uids}


def _group_order(group):
    return (REFERENCE_GROUPS.index(group) if group in REFERENCE_GROUPS else len(REFERENCE_GROUPS), group)


def _effort_distance(a, b):
    return abs(EFFORTS.index(a) - EFFORTS.index(b)) if a in EFFORTS and b in EFFORTS else len(EFFORTS)


def _pick(candidates, limit, chosen):
    """Distinct harnesses first, then the remaining candidates, preserving the given order."""
    seen = {c["harness"] for c in chosen}
    for c in candidates:
        if len(chosen) < limit and c["harness"] not in seen and c not in chosen:
            chosen.append(c)
            seen.add(c["harness"])
    for c in candidates:
        if len(chosen) < limit and c not in chosen:
            chosen.append(c)


def _item(run, cell, reason, base):
    return {"run_id": run["run_id"], "harness": run["harness"], "model": run["model"], "effort": run["effort"],
            "comparison": comparison(base, run), "outcome": cell["outcome"], "answer": cell["answer"], "attempt_id": cell["attempt_id"],
            "attempt_path": cell["attempt_path"], "snapshot": cell["snapshot"],
            "prompt_sha256": cell["prompt_sha256"], "attempts": cell["attempts"], "reason": reason}


def strategy_distance(parents, a, b):
    """Steps between two strategies in the based_on tree (None when unrelated or unknown)."""
    def chain(name):
        path = [name]
        while parents.get(path[-1]) and len(path) <= len(parents):
            path.append(parents[path[-1]])
        return path
    left, right = chain(a), chain(b)
    common = [x for x in left if x in right]
    return left.index(common[0]) + right.index(common[0]) if common else None


def select_evidence(history, target, max_successes=3, max_controls=2, parents=None):
    """Deterministic historical evidence for every Train failure of the target run. `parents` maps each
    strategy to its based_on parent; harness-only comparisons then prefer the closest prompt relative."""
    runs = {r["run_id"]: r for r in history["runs"]}
    if target not in runs:
        raise ValueError(f"Target run not in the history: {target}")
    if max_successes < 0 or max_controls < 0:
        raise ValueError("Selection caps must be non-negative")
    base = runs[target]
    others = [r for r in history["runs"] if r["run_id"] != target]
    # Complementarity: Train questions a run answers correctly that the target does not (data-driven, no
    # preferred strategy). Used to break ties between equally close single-factor comparisons.
    complement = {r["run_id"]: sum(info["outcomes"][r["run_id"]]["outcome"] == "correct"
                                   and info["outcomes"][target]["outcome"] != "correct"
                                   for info in history["uids"].values()) for r in others}
    targets, not_evaluated = [], []
    for uid, info in history["uids"].items():
        cell = info["outcomes"][target]
        if cell["outcome"] == "correct":
            continue
        if cell["outcome"] == "not_evaluated":
            not_evaluated.append(uid)
            continue

        def order(run):
            return (run["model"] != base["model"], _effort_distance(run["effort"], base["effort"]), run["run_id"])

        def reason(run, kind):
            parts = ["same model" if run["model"] == base["model"] else f"other model ({run['model']})",
                     "same harness" if run["harness"] == base["harness"] else f"harness {run['harness']}",
                     f"effort {run['effort']}"]
            return f"{kind}: " + ", ".join(parts)

        successes = sorted((r for r in others if info["outcomes"][r["run_id"]]["outcome"] == "correct"), key=order)
        same = [r for r in successes if r["model"] == base["model"]]
        other = [r for r in successes if r["model"] != base["model"]]
        chosen = []
        def closeness(run):
            steps = strategy_distance(parents or {}, base["harness"], run["harness"])
            return (steps is None, steps or 0)

        for dimension in DIMENSIONS:
            single = min((r for r in successes if comparison(base, r) == dimension),
                         key=lambda r: (closeness(r), -complement[r["run_id"]], order(r)), default=None)
            if single and len(chosen) < max_successes:
                chosen.append(single)
        has_other = any(r["model"] != base["model"] for r in chosen)
        reserve = 1 if same and other and max_successes > 1 and not has_other else 0
        _pick(same, max_successes - reserve, chosen)
        _pick(other, max_successes, chosen)
        _pick(same, max_successes, chosen)
        failures = sorted((r for r in others
                           if info["outcomes"][r["run_id"]]["outcome"] in ("incorrect", "unresolved")),
                          key=lambda r: (r["model"] != base["model"], r["harness"] != base["harness"],
                                         _effort_distance(r["effort"], base["effort"]), r["run_id"]))
        controls = failures[:max_controls]
        tags = []
        if not successes:
            tags.append("never_solved_elsewhere")
        elif not same:
            tags.append("solved_only_by_other_models")
        if any(r["harness"] == base["harness"] for r in successes):
            tags.append("solved_by_same_harness_other_config")
        if cell["outcome"] in ("unresolved", "execution_failure"):
            tags.append(f"target_{cell['outcome']}")
        if cell["attempt_id"] and cell["attempts"] and cell["attempt_id"] != cell["attempts"][0]:
            tags.append("target_scored_attempt_is_retry")
        if cell["original_correct"] and not cell["reviewed_correct"]:
            tags.append("original_correct_reviewed_incorrect")
        ref = info["reference"]
        if ref["status"] != "verified":
            tags.append(f"reference_{ref['status']}")
        elif ref["label_change"] == "corrected":
            tags.append("reference_corrected")
        targets.append({
            "uid": uid, "target_outcome": cell["outcome"], "reference": ref, "tags": tags,
            "target": _item(base, cell, "target run's scored attempt", base),
            "success_counts": {"total": len(successes), "same_model": len(same), "other_model": len(other),
                               "by_comparison": _count(comparison(base, r) for r in successes)},
            "selected_successes": [_item(r, info["outcomes"][r["run_id"]], reason(r, "success"), base)
                                   for r in chosen],
            "omitted_successes": [{"run_id": r["run_id"], "reason": "over max_successes cap"}
                                  for r in successes if r not in chosen],
            "selected_controls": [_item(r, info["outcomes"][r["run_id"]], reason(r, "failed control"), base)
                                  for r in controls],
            "omitted_controls": [{"run_id": r["run_id"], "reason": "over max_controls cap"}
                                 for r in failures[max_controls:]],
        })
    return {"format": SELECTOR_VERSION, "split": SPLIT, "target_run": target, "strategy_parents": parents,
            "complementary_correct": complement,
            "target_config": {k: base[k] for k in ("harness", "model", "effort")},
            "caps": {"max_successes": max_successes, "max_controls": max_controls},
            "policy": SELECTION_POLICY, "python_version": sys.version.split()[0],
            "dataset_sha256": history["dataset_sha256"],
            "run_sources": {r["run_id"]: r["source_sha256"] for r in history["runs"]},
            "targets": targets, "not_evaluated_by_target": not_evaluated}


def _count(labels):
    counts = defaultdict(int)
    for label in labels:
        counts[label] += 1
    return {k: counts[k] for k in sorted(counts, key=lambda k: (k.count("+"), DIMENSIONS.index(k.split("+")[0])
                                                                if k != "same_config" else -1, k))}


def experiment_history(plans_dir, sessions_root):
    """Plans and Train analysis sessions with their intention, status and report paths (no new registry)."""
    plans = []
    for path in sorted(Path(plans_dir).glob("*.md")):
        raw = path.read_bytes()
        entry = {"file": path.name, "sha256": hashlib.sha256(raw).hexdigest()}
        try:
            plan = parse_plan(raw)
            entry.update(experiment_id=plan.experiment_id, runs=list(plan.runs), objective=plan.objective,
                         approach=plan.approach, memory={"read": plan.memory_read, "write": plan.memory_write})
        except PlanError as exc:
            entry["error"] = str(exc)
        plans.append(entry)
    by_hash = {p["sha256"]: p["file"] for p in plans}
    sessions = []
    root = Path(sessions_root) if sessions_root else None
    for folder in sorted(root.iterdir()) if root and root.is_dir() else []:
        state_path = folder / "state.json"
        if not state_path.is_file():
            continue
        state = json.loads(state_path.read_text(encoding="utf-8"))
        findings_path = folder / "analysis" / "findings.json"
        findings = json.loads(findings_path.read_text(encoding="utf-8")) if findings_path.is_file() else {}
        sessions.append({
            "session_id": state["session_id"], "experiment_id": state.get("experiment_id"),
            "plan_file": by_hash.get(state.get("plan_sha256")), "status": state.get("status"),
            "created_at": state.get("created_at"), "runs": state.get("runs"),
            "split": findings.get("split", SPLIT), "instructions_version": state.get("instructions_version"),
            "calls_started": (state.get("budget") or {}).get("calls_started"),
            "established": len(findings.get("established", [])), "unverified": len(findings.get("unverified", [])),
            "summary": "analysis/summary.md" if (folder / "analysis" / "summary.md").is_file() else None})
    return {"plans": plans, "sessions": sessions}


def experiments_markdown(history):
    lines = ["", "## Experiments (plans and Train analysis sessions)", "", "| Plan | Experiment | Runs | Objective |",
             "|---|---|---|---|"]
    for p in history["plans"]:
        lines.append(f"| `{p['file']}` | {p.get('experiment_id', 'invalid: ' + p.get('error', ''))} | "
                     f"{' vs '.join(p.get('runs', []))} | {p.get('objective') or 'not stated'} |")
    lines += ["", "| Session | Plan | Status | Findings (established/unverified) | Summary |", "|---|---|---|---|---|"]
    for s in history["sessions"]:
        lines.append(f"| `{s['session_id']}` | {s['plan_file'] or 'unknown'} | {s['status']} | "
                     f"{s['established']}/{s['unverified']} | {s['summary'] or '-'} |")
    if not history["sessions"]:
        lines.append("| - | - | - | - | - |")
    return lines


def short(uid):
    return uid[:8]


def history_markdown(history, selection=None, extras=None):
    """`extras`: (key, renderer) pairs for optional sections such as strategies, memory and experiments."""
    runs = history["runs"]
    lines = ["# Historical overview (Train only)", "",
             f"Generated from {len(runs)} canonical run packages and the frozen scorer; Train dataset sha256 "
             f"`{history['dataset_sha256'][:16]}…`. No Validation data is read into this view.", "",
             "## Run catalog", "",
             "| # | Run | Harness | Model | Effort | Reviewed | Original | Evaluated | Unresolved | Exec. failures "
             "| Not evaluated | Train output tokens |",
             "|---:|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for i, r in enumerate(runs, 1):
        t = r["train"]
        tokens = (r["train_token_usage"]["totals"] or {}).get("output_tokens")
        lines.append(f"| {i} | `{r['run_id']}` | {r['harness']} | {r['model']} | {r['effort']} | "
                     f"{t['reviewed_correct']}/{t['questions']} | {t['original_correct']}/{t['questions']} | "
                     f"{t['evaluated']} | {t['unresolved']} | {t['execution_failure']} | "
                     f"{t['not_selected'] + t['not_attempted']} | "
                     f"{'unknown' if tokens is None else f'{tokens:,}'} |")
    groups = [g for g in REFERENCE_GROUPS if any(g in r["train_by_reference"] for r in runs)]
    lines += ["", "### Train score by reference quality", "",
              "Reviewed-correct per reference status (the frozen scorer's verdicts, regrouped). Weaker references "
              "(`mechanical_only`, `open`) are kept in every score; analysts judge the soundness of the reasoning "
              "instead of trusting the verdict alone.", "",
              "| Run | " + " | ".join(f"{g} ({runs[0]['train_by_reference'].get(g, {}).get('questions', 0)})"
                                     for g in groups) + " |",
              "|---|" + "---:|" * len(groups)]
    for r in runs:
        lines.append(f"| `{r['run_id']}` | " + " | ".join(
            str(r["train_by_reference"].get(g, {}).get("correct", 0)) for g in groups) + " |")
    lines += ["", "## Outcome matrix", "",
              "Columns follow the catalog numbering. `+` correct, `x` incorrect, `?` unresolved, `!` execution "
              "failure, `.` not evaluated (reviewed references).", "",
              "| UID | Reference | " + " | ".join(str(i) for i in range(1, len(runs) + 1)) + " | Correct |",
              "|---|---|" + "---|" * len(runs) + "---:|"]
    for uid, info in history["uids"].items():
        ref = info["reference"]
        label = ref["status"] if ref["status"] != "verified" else f"verified/{ref['label_change']}"
        cells = " | ".join(SYMBOLS[info["outcomes"][r["run_id"]]["outcome"]] for r in runs)
        lines.append(f"| `{short(uid)}` | {label} | {cells} | {len(info['correct_runs'])} |")
    if selection:
        lines += selection_markdown(selection)
    for key, render in extras or ():
        if history.get(key) is not None:
            lines += render(history[key])
    return "\n".join(lines) + "\n"


def selection_markdown(selection):
    lines = ["", f"## Historical-success selection for `{selection['target_run']}`", "",
             f"Selector `{selection['format']}`; caps {selection['caps']['max_successes']} successes and "
             f"{selection['caps']['max_controls']} failed controls per UID.", "", selection["policy"], "",
             "| UID | Target outcome | Reference | Correct elsewhere (same/other model) | By comparison | Tags |",
             "|---|---|---|---|---|---|"]
    for t in selection["targets"]:
        c = t["success_counts"]
        ref = t["reference"]
        lines.append(f"| `{short(t['uid'])}` | {t['target_outcome']} | {ref['status']}/{ref['label_change']} | "
                     f"{c['total']} ({c['same_model']}/{c['other_model']}) | "
                     f"{', '.join(f'{k} {v}' for k, v in c['by_comparison'].items()) or '-'} | "
                     f"{', '.join(t['tags']) or '-'} |")
    for t in selection["targets"]:
        tgt = t["target"]
        lines += ["", f"### `{t['uid']}`", "",
                  f"- Target: `{tgt['run_id']}` attempt `{tgt['attempt_id']}` (attempts {', '.join(tgt['attempts']) or '-'}), "
                  f"snapshot `{tgt['snapshot']}`, answer `{tgt['answer']}`"]
        for item in t["selected_successes"]:
            lines.append(f"- Success `{item['run_id']}` [differs in: {item['comparison']}] attempt "
                         f"`{item['attempt_id']}`, snapshot `{item['snapshot']}`, answer `{item['answer']}` "
                         f"({item['reason']})")
        if not t["selected_successes"]:
            lines.append("- No historical run answered this UID reviewed-correct.")
        for item in t["selected_controls"]:
            lines.append(f"- Control `{item['run_id']}` ({item['outcome']}) [differs in: {item['comparison']}] "
                         f"attempt `{item['attempt_id']}`, "
                         f"answer `{item['answer']}` ({item['reason']})")
        if t["omitted_successes"]:
            lines.append("- Omitted successes (cap): " + ", ".join(f"`{o['run_id']}`" for o in t["omitted_successes"]))
    if selection["not_evaluated_by_target"]:
        lines += ["", "Not evaluated by the target run: " +
                  ", ".join(f"`{short(u)}`" for u in selection["not_evaluated_by_target"])]
    return lines


def encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
