"""Deterministic paired census and seeded deep-review selection (no model calls)."""
from collections import defaultdict
import json
from pathlib import Path
import random
import sys

from ..run_format import load_run
from score import evaluate, rows
from .plan import GROUPS

TRUNCATION_ORDER = ("shared_correct", "shared_incorrect", "fix", "regression")
CALL_ORDER = ("regression", "fix", "shared_incorrect", "shared_correct")


def transition(baseline_correct, comparison_correct):
    if baseline_correct and comparison_correct:
        return "shared_correct"
    if baseline_correct:
        return "regression"
    if comparison_correct:
        return "fix"
    return "shared_incorrect"


def load_packages(runs, dataset, runs_root):
    packages = {}
    for run in runs:
        folder = Path(runs_root[run]) if isinstance(runs_root, dict) else runs_root / run
        if not (folder / "config.json").is_file():
            raise ValueError(f"Run package not found: {run}")
        package = load_run(folder, dataset)
        if package["state"] != "complete":
            raise ValueError(f"{run}: analysis requires a complete canonical run (state {package['state']})")
        packages[run] = package
    return packages


def run_rows(folder, package, dataset):
    """Train-only per-UID facts for one run, verified against the frozen scorer."""
    _, details = evaluate(folder, dataset, check_recorded=True)
    verdicts = {row["uid"]: row for row in details if row["split"] == "train"}
    results = {row["uid"]: row for row in rows(folder / "results.jsonl") if row["split"] == "train"}
    snapshots = package["evidence"]["snapshots"]
    attempts = defaultdict(list)
    for attempt in package["attempts"]:
        if attempt["split"] == "train" and not attempt["companion"]:
            attempts[attempt["uid"]].append(attempt)
    output = {}
    for uid, result in results.items():
        selected = next(a for a in attempts[uid] if a["path"] == result["workspace"])
        usage = (selected.get("events") or {}).get("token_usage")
        output[uid] = {
            "status": result["status"],
            "answer": result["answer"],
            "reviewed_correct": result["reviewed_correct"],
            "original_correct": result["original_correct"],
            "reviewed_match": verdicts[uid]["reviewed"]["match"],
            "original_match": verdicts[uid]["original"]["match"],
            "workspace": result["workspace"],
            "attempt_id": selected["attempt_id"],
            "snapshot": selected["snapshot"],
            "snapshot_prompt_sha256": snapshots[selected["snapshot"]]["prompt.txt"],
            "attempts": sorted(a["attempt_id"] for a in attempts[uid]),
            "failed_attempts": sorted(a["attempt_id"] for a in attempts[uid] if a["status"] not in ("ok", "unresolved")),
            "token_usage": usage,
        }
    return output


def build_census(plan, dataset, runs_root, packages=None):
    packages = packages or load_packages(plan.runs, dataset, runs_root)
    per_run = {run: run_rows(Path(runs_root[run]) if isinstance(runs_root, dict) else runs_root / run, packages[run], dataset)
               for run in plan.runs}
    base, other = plan.runs
    matched = sorted(set(per_run[base]) & set(per_run[other]))
    if not matched:
        raise ValueError("The two runs share no Train UIDs")
    uids = {}
    groups = {group: [] for group in GROUPS}
    for uid in matched:
        group = transition(per_run[base][uid]["reviewed_correct"], per_run[other][uid]["reviewed_correct"])
        groups[group].append(uid)
        uids[uid] = {"group": group, "runs": {run: per_run[run][uid] for run in plan.runs}}
    unmatched = {run: sorted(set(per_run[run]) - set(matched)) for run in plan.runs}
    totals = {run: {"questions": len(matched),
                    "reviewed_correct": sum(per_run[run][u]["reviewed_correct"] for u in matched),
                    "original_correct": sum(per_run[run][u]["original_correct"] for u in matched)}
              for run in plan.runs}
    configs = {run: packages[run]["config"] for run in plan.runs}
    return {"format": "paired-census-v1", "baseline": base, "comparison": other, "split": "train",
            "configs": configs, "totals": totals, "counts": {g: len(v) for g, v in groups.items()},
            "groups": groups, "unmatched": unmatched, "uids": uids}


def _sample(uids, k, seed, tag):
    ordered = sorted(uids)
    if k == "all" or k >= len(ordered):
        return ordered
    return sorted(random.Random(f"{seed}:{tag}").sample(ordered, k))


def select_reviews(groups, review_groups, max_reviews, seed):
    """Sort, sample per group, then truncate in fixed reverse priority. Fully deterministic."""
    chosen = {g: _sample(groups[g], review_groups[g], seed, g) for g in GROUPS}
    quota_omitted = {g: sorted(set(groups[g]) - set(chosen[g])) for g in GROUPS}
    excess = sum(map(len, chosen.values())) - max_reviews
    truncated = {g: [] for g in GROUPS}
    for group in TRUNCATION_ORDER:
        if excess <= 0:
            break
        keep = max(0, len(chosen[group]) - excess)
        kept = _sample(chosen[group], keep, seed, f"{group}:truncate")
        truncated[group] = sorted(set(chosen[group]) - set(kept))
        excess -= len(chosen[group]) - len(kept)
        chosen[group] = kept
    order = [uid for group in CALL_ORDER for uid in chosen[group]]
    return {"format": "review-selection-v1", "seed": seed, "python_version": sys.version,
            "review_groups": review_groups, "max_deep_reviews": max_reviews,
            "group_sizes": {g: len(groups[g]) for g in GROUPS},
            "selected": {g: chosen[g] for g in GROUPS}, "call_order": order,
            "omitted_by_group_quota": quota_omitted, "omitted_by_truncation": truncated,
            "rationale": {g: (f"all {len(groups[g])}" if len(chosen[g]) == len(groups[g])
                              else f"{len(chosen[g])} of {len(groups[g])} by seeded sample of sorted UIDs")
                          for g in GROUPS}}


def encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()
