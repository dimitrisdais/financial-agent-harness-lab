"""Trusted candidate evaluation (code, not an agent).

Candidate and baseline runs are canonical run-v1 packages in the campaign's runs folder. They are prepared
exactly like `scripts/run_solver.py prepare` (same snapshot, launch template and runner material), executed by
the unchanged `run_solver.execute`, and scored by the frozen scorer. Comparisons are paired on matched
question cohorts, reported per reference category, and decided on verified references only.
"""
import hashlib
import json
from pathlib import Path
import re
import tempfile

from ..run_format import finalize, load_run, prepare_inputs, write_header, write_snapshot
from ..runtime import portable_launch
from . import campaign as camp, files as fileops, history as hist
from score import INPUTS, ROOT

PLACEHOLDER = b"{python_executable}"
RUNTIME_PLACEHOLDER = b"<PYTHON_EXE>"
VERIFIED = ("verified/unchanged", "verified/corrected")
RUN_NUMBER = re.compile(r"x([0-9]{3,})-")
FULL_TRAIN = 60


def digest(data):
    return hashlib.sha256(data).hexdigest()


def runner_material():
    """The runner files frozen into every snapshot; run_solver.execute re-checks them before each run."""
    material = {}
    for path in [ROOT / "scripts/run_solver.py", ROOT / "scripts/score.py", ROOT / "scripts/numerical_match.py",
                 *sorted((ROOT / "src/financial_agent_harness_lab").glob("*.py"))]:
        material[f"runner/{path.name}.txt"] = path.read_bytes()
    return material


def solver_material(campaign, harness):
    """(prompt with the runtime placeholder, task instructions, answer schema), checked against the registry."""
    registry = campaign.registry()
    entry = registry["harnesses"][harness]
    template = (campaign.solver_dir / "harnesses" / f"{harness}.txt").read_bytes()
    instructions = campaign.task_instructions(harness).encode("utf-8")
    schema = (ROOT / "solver" / "answer.schema.json").read_bytes()
    expected_instructions = entry.get("task_instructions_sha256", registry.get("task_instructions_sha256"))
    if (digest(template) != entry["prompt_sha256"] or digest(instructions) != expected_instructions
            or digest(schema) != registry["schema_sha256"]):
        raise ValueError(f"{harness}: campaign solver files do not match their registry checksums")
    if template.count(PLACEHOLDER) != 1:
        raise ValueError(f"{harness}: unexpected Python placeholder count")
    return template.replace(PLACEHOLDER, RUNTIME_PLACEHOLDER), instructions, schema


def next_run_number(campaign):
    used = [int(m.group(1)) for run in campaign.run_folders() if (m := RUN_NUMBER.match(run))]
    return max(used, default=0) + 1


def run_id(number, harness, kind):
    return f"x{number:03d}-{harness.lower()}-{kind}"


def prepare_run(campaign, run, harness, uids, dataset):
    """Prepare a canonical package (idempotent: an existing package with the same frozen settings is kept)."""
    folder = campaign.runs_dir / run
    solver = campaign.config["solver"]
    config = {"run_id": run, "name": campaign.registry()["harnesses"][harness]["name"], "harness": harness,
              "model": solver["model"], "reasoning_effort": solver["effort"], "dataset": "reviewed-v1"}
    order = [uid for split, uid in dataset if split == "train"]
    selection = [("train", uid) for uid in order if uid in set(uids)]
    if len(selection) != len(set(uids)):
        raise ValueError("Every evaluated UID must be a Train question")
    manifest = {"dataset_sha256": INPUTS, "selection": [{"split": s, "uid": u} for s, u in selection]}
    if folder.exists():
        existing = json.loads((folder / "config.json").read_bytes()), json.loads((folder / "manifest.json").read_bytes())
        if existing != (config, manifest):
            raise ValueError(f"{run} already exists with different settings")
        return folder
    prompt, instructions, schema = solver_material(campaign, harness)
    plan = portable_launch(config["model"], config["reasoning_effort"], instructions)
    payloads = {uid: digest(json.dumps(prepare_inputs(dataset[s, uid]), ensure_ascii=False, indent=2).encode())
                for s, uid in selection}
    campaign.runs_dir.mkdir(parents=True, exist_ok=True)
    with camp.activated(campaign), tempfile.TemporaryDirectory(dir=campaign.runs_dir, prefix=".prepare-") as tmp:
        staged = Path(tmp) / run
        staged.mkdir()
        material = {"prompt.txt": prompt, "answer.schema.json": schema, "task-instructions.txt": instructions,
                    "launch.template.json": (json.dumps(plan, ensure_ascii=False, indent=2) + "\n").encode(),
                    **runner_material()}
        snap, files = write_snapshot(staged, material)
        write_header(staged, config, manifest, plan, {snap: files}, payloads=payloads, default_snapshot=snap)
        finalize(staged, dataset)
        fileops._retry(lambda: staged.rename(folder))
    return folder


def execute_run(campaign, run, dataset, runtime, retry_failed=False, concurrency=1, attempt_limit=None):
    """Run pending questions with the frozen runner (`concurrency` at once; at most `attempt_limit` attempts in
    the package afterwards); returns the package state."""
    import run_solver  # scripts/ is on sys.path for every entry point
    folder = campaign.runs_dir / run
    with camp.activated(campaign):
        return run_solver.execute(folder, dataset, runtime, retry_failed=retry_failed, concurrency=concurrency,
                                  attempt_limit=attempt_limit)


def package_attempts(campaign, run):
    """Attempts recorded in a package (every executed solver task: answers, failures, interruptions, retries)."""
    path = campaign.runs_dir / run / "evidence.json"
    return len(json.loads(path.read_bytes()).get("attempts", [])) if path.is_file() else 0


def package_state(campaign, run, dataset):
    with camp.activated(campaign):
        return load_run(campaign.run_dir(run), dataset)


def failed_questions(package):
    """Selected questions without a structured answer (retry candidates)."""
    answered = {a["uid"] for a in package["attempts"] if a["status"] in ("ok", "unresolved")}
    return [row["uid"] for row in package["manifest"]["selection"] if row["uid"] not in answered]


# ---------------------------------------------------------------------------------------------- cohorts
def _order_key(seed, uid):
    return hashlib.sha256(f"{seed}:{uid}".encode()).hexdigest()


def screening_cohort(history, incumbent_run, *, target_uids=(), control_uids=(), max_targets, n_controls, seed):
    """Matched screening cohort: incumbent failures (requested targets first, then the others, verified before
    weaker references) plus a seeded sample of incumbent-correct regression controls (requested first)."""
    cells = {uid: info["outcomes"][incumbent_run] for uid, info in history["uids"].items()}
    groups = {uid: hist.reference_group(info["reference"]) for uid, info in history["uids"].items()}
    failures = [u for u, c in cells.items() if c["outcome"] in ("incorrect", "unresolved", "execution_failure")]
    correct = [u for u, c in cells.items() if c["outcome"] == "correct"]
    rank = lambda u: (groups[u] not in VERIFIED, _order_key(seed, u))
    targets = [u for u in target_uids if u in failures]
    targets += sorted((u for u in failures if u not in targets), key=rank)
    targets = targets[:max_targets]
    controls = [u for u in control_uids if u in correct]
    controls += sorted((u for u in correct if u not in controls), key=rank)
    controls = controls[:n_controls]
    return {"targets": targets, "controls": controls, "uids": sorted(targets + controls),
            "requested_targets_ignored": [u for u in target_uids if u not in failures],
            "policy": "incumbent failures (requested first, verified first) + seeded incumbent-correct controls"}


# ------------------------------------------------------------------------------------------- comparisons
def _correct(cell):
    return cell["outcome"] == "correct"


def compare(history, baseline_run, candidate_run, uids, reference_run=None):
    """Paired outcomes of two runs on the same UIDs, per reference category. `reference_run` (a historical run
    of the baseline configuration) gives the observed baseline instability on the cohort."""
    rows, groups = [], {}
    for uid in uids:
        info = history["uids"][uid]
        group = hist.reference_group(info["reference"])
        b, c = info["outcomes"][baseline_run], info["outcomes"][candidate_run]
        r = info["outcomes"][reference_run] if reference_run else None
        change = ("gain" if _correct(c) and not _correct(b) else "loss" if _correct(b) and not _correct(c)
                  else "both_correct" if _correct(b) else "both_incorrect")
        rows.append({"uid": uid, "reference": group, "baseline": b["outcome"], "candidate": c["outcome"],
                     "historical": r["outcome"] if r else None, "change": change,
                     "baseline_answer": b["answer"], "candidate_answer": c["answer"]})
        g = groups.setdefault(group, {"questions": 0, "baseline_correct": 0, "candidate_correct": 0, "gains": 0,
                                      "losses": 0})
        g["questions"] += 1
        g["baseline_correct"] += _correct(b)
        g["candidate_correct"] += _correct(c)
        g["gains"] += change == "gain"
        g["losses"] += change == "loss"
    verified = [r for r in rows if r["reference"] in VERIFIED]
    gains = sum(r["change"] == "gain" for r in verified)
    losses = sum(r["change"] == "loss" for r in verified)
    unstable = [r["uid"] for r in verified if r["historical"] is not None
                and (r["historical"] == "correct") != (r["baseline"] == "correct")]
    return {"baseline_run": baseline_run, "candidate_run": candidate_run, "reference_run": reference_run,
            "questions": len(rows), "by_reference": dict(sorted(groups.items(), key=lambda kv: hist._group_order(kv[0]))),
            "verified": {"questions": len(verified), "baseline_correct": sum(r["baseline"] == "correct" for r in verified),
                         "candidate_correct": sum(r["candidate"] == "correct" for r in verified),
                         "gains": gains, "losses": losses, "net": gains - losses},
            "weak_reference_changes": [r["uid"] for r in rows if r["reference"] not in VERIFIED
                                       and r["change"] in ("gain", "loss")],
            "baseline_instability": {"reference_run": reference_run, "verified_flips": len(unstable),
                                     "uids": unstable,
                                     "note": "fresh baseline vs historical run of the same configuration"},
            "execution_failures": {"baseline": sum(r["baseline"] == "execution_failure" for r in rows),
                                   "candidate": sum(r["candidate"] == "execution_failure" for r in rows)},
            "rows": rows}


def full_runs(history, harness, model, effort, exclude=()):
    """Complete runs of one configuration that evaluated every Train question (`exclude`: run IDs left out,
    e.g. a historical baseline copy under the full evaluation policy)."""
    return [r for r in history["runs"] if (r["harness"], r["model"], r["effort"]) == (harness, model, effort)
            and r["package_state"] == "complete" and r["train"]["selected"] == FULL_TRAIN
            and r["run_id"] not in exclude]


def verified_correct(history, run):
    return sum(info["outcomes"][run]["outcome"] == "correct" for info in history["uids"].values()
               if hist.reference_group(info["reference"]) in VERIFIED)


def full_comparison(history, candidate_harness, incumbent_harness, model, effort, exclude=()):
    """Mean verified-correct of every full Train run of the candidate vs the incumbent configuration."""
    def summary(harness):
        runs = full_runs(history, harness, model, effort, exclude)
        scores = {r["run_id"]: verified_correct(history, r["run_id"]) for r in runs}
        totals = {r["run_id"]: r["train"]["reviewed_correct"] for r in runs}
        by_ref = {r["run_id"]: r["train_by_reference"] for r in runs}
        mean = sum(scores.values()) / len(scores) if scores else None
        return {"runs": scores, "reviewed_total": totals, "by_reference": by_ref, "verified_mean": mean}
    cand, inc = summary(candidate_harness), summary(incumbent_harness)
    gain = None if cand["verified_mean"] is None or inc["verified_mean"] is None else \
        round(cand["verified_mean"] - inc["verified_mean"], 2)
    return {"candidate": cand, "incumbent": inc, "verified_gain": gain,
            "verified_questions": sum(hist.reference_group(i["reference"]) in VERIFIED for i in history["uids"].values())}


def screening_decision(comparison, settings):
    net = comparison["verified"]["net"]
    flips = comparison["baseline_instability"]["verified_flips"]
    detail = (f"verified net {net:+d} ({comparison['verified']['gains']} gains, {comparison['verified']['losses']} "
              f"losses) on {comparison['questions']} matched questions; baseline instability {flips} verified flip(s)")
    if comparison["execution_failures"]["candidate"] > max(2, comparison["questions"] // 5):
        return "failed", f"candidate execution failures ({comparison['execution_failures']['candidate']}); {detail}"
    if net >= settings["min_screening_gain"]:
        return "advance", detail
    if net <= 0:
        return "rejected", detail
    return "inconclusive", detail


def promotion_decision(full, settings):
    gain = full["verified_gain"]
    detail = (f"full Train verified mean {full['candidate']['verified_mean']} vs incumbent "
              f"{full['incumbent']['verified_mean']} (of {full['verified_questions']}); gain {gain}")
    if gain is None:
        return "inconclusive", "no complete full Train run to compare; " + detail
    if gain >= settings["min_promotion_gain"]:
        return "accepted", detail
    if gain <= 0:
        return "rejected", detail
    return "inconclusive", detail


def comparison_markdown(comparison):
    lines = [f"Matched cohort: {comparison['questions']} questions; baseline `{comparison['baseline_run']}`, "
             f"candidate `{comparison['candidate_run']}`.", "",
             "| Reference | Questions | Baseline correct | Candidate correct | Gains | Losses |", "|---|---:|---:|---:|---:|---:|"]
    for group, g in comparison["by_reference"].items():
        lines.append(f"| {group} | {g['questions']} | {g['baseline_correct']} | {g['candidate_correct']} | "
                     f"{g['gains']} | {g['losses']} |")
    v = comparison["verified"]
    lines += ["", f"Verified: net {v['net']:+d} ({v['gains']} gains, {v['losses']} losses). Baseline instability "
                  f"versus the historical run: {comparison['baseline_instability']['verified_flips']} verified flip(s)."]
    return lines

