"""Standalone solver runs of a campaign harness, outside the optimization workflow.

New run (full split by default; --uid or --limit for a subset):
    python -B scripts/solve.py --campaign my_campaign --harness C1 --split validation --concurrency 8 --execute
Complete an interrupted or partial run (Train or Validation package of the campaign):
    python -B scripts/solve.py --campaign my_campaign --resume m004-c1-val --concurrency 8 --execute
Without --execute a new run is only prepared (no model call) and an existing run is verified and reported.

Train runs are written to experiments/campaigns/<campaign>/runs/ (where later campaign sessions also see them).
Validation runs are written to experiments/campaigns_validation/<campaign>/runs/, outside every campaign folder:
the optimizer lists, stages and loads runs only from experiments/campaigns/<campaign>/, and its agents run in a
sandbox that denies the repository.

Packages are prepared from the campaign's registered harness exactly like the campaign controller's runs (same
snapshot, launch template and frozen runner material), executed by the unchanged run_solver.execute and scored
by the frozen scorer when complete; the run-package format, traces and evidence are identical. No optimizer
agent, memory update or experiment decision is involved. Each run is recorded as manually initiated in
manual_runs.jsonl next to its runs/ folder, and its default ID starts with "m".
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import run_solver  # noqa: E402  (the frozen runner; unchanged)
from score import INPUTS, SPLITS, digest, load_dataset, rows  # noqa: E402
from financial_agent_harness_lab.run_format import (RUN_ID, finalize, load_run, prepare_inputs,  # noqa: E402
                                                    write_header, write_snapshot)
from financial_agent_harness_lab.runtime import options, portable_launch, preflight  # noqa: E402
from financial_agent_harness_lab.optimizer import campaign as camp, evaluation as ev, isolation  # noqa: E402
from financial_agent_harness_lab.optimizer.files import _retry  # noqa: E402

VALIDATION_ROOT = ROOT / "experiments" / "campaigns_validation"
MANUAL_LOG = "manual_runs.jsonl"
MANUAL_ID = re.compile(r"m([0-9]{3,})-")
CONTROLLER_ID = re.compile(r"x[0-9]{3,}-")
SPLIT_TAG = {"train": "train", "validation": "val"}
MAX_CONCURRENCY = 8
VERIFIED = "verified"


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Locations:
    """Where one campaign's standalone runs live: Train in the campaign, Validation in campaigns_validation."""

    def __init__(self, campaign, validation_root=VALIDATION_ROOT):
        self.campaign = campaign
        self.validation_dir = Path(validation_root) / campaign.name

    def runs_dir(self, split):
        if split == "train":
            return self.campaign.runs_dir
        return isolation.long_path(self.validation_dir / "runs")

    def log(self, split):
        return (self.campaign.root if split == "train" else self.validation_dir) / MANUAL_LOG

    def find(self, run):
        """(split location, folder) of an existing package of this campaign."""
        if not RUN_ID.fullmatch(run or ""):
            raise ValueError(f"Invalid run ID: {run!r}")
        for split in ("train", "validation"):
            folder = self.runs_dir(split) / run
            if (folder / "evidence.json").is_file():
                return split, folder
        raise ValueError(f"Run {run} not found in {self.campaign.name} (Train runs or campaigns_validation)")

    def used_ids(self):
        found = set()
        for split in ("train", "validation"):
            folder = self.runs_dir(split)
            if folder.is_dir():
                found |= {p.name for p in folder.iterdir() if p.is_dir() and not p.name.startswith(".")}
            log = self.log(split)
            if log.is_file():
                found |= {json.loads(line)["run_id"] for line in log.read_text(encoding="utf-8").splitlines()
                          if line.strip()}
        return found

    def new_id(self, harness, split, requested=None):
        used = self.used_ids()
        if requested:
            if not RUN_ID.fullmatch(requested) or CONTROLLER_ID.match(requested):
                raise ValueError("--run-id uses lowercase letters, digits and hyphens and cannot use the "
                                 "controller's x<NNN>- prefix")
            if requested in used:
                raise ValueError(f"Run {requested} already exists; use --resume to continue it")
            return requested
        number = max((int(m.group(1)) for r in used if (m := MANUAL_ID.match(r))), default=0) + 1
        return f"m{number:03d}-{harness.lower()}-{SPLIT_TAG[split]}"

    def record(self, split, entry):
        path = self.log(split)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")


def selection_for(dataset, split, uids=None, limit=None):
    keys = [key for key in dataset if key[0] == split]
    if uids:
        if limit is not None:
            raise ValueError("--limit cannot be combined with --uid")
        wanted = list(dict.fromkeys(uids))
        missing = [u for u in wanted if (split, u) not in dataset]
        if missing:
            raise ValueError(f"UID(s) not in the {split} split: {', '.join(missing)}")
        keys = [key for key in keys if key[1] in set(wanted)]
    elif limit is not None:
        if limit < 1:
            raise ValueError("--limit must be positive")
        keys = keys[:limit]
    return keys


def prepare(campaign, folder, harness, selection, dataset):
    """A canonical run-v1 package, prepared like the controller's (evaluation.prepare_run) for any one split."""
    registry = campaign.registry()["harnesses"]
    if harness not in registry:
        raise ValueError(f"Unknown harness {harness} in {campaign.name} (registered: {', '.join(registry)})")
    if folder.exists():
        raise ValueError(f"{folder.name} already exists; use --resume to continue it")
    solver = campaign.config["solver"]
    config = {"run_id": folder.name, "name": registry[harness]["name"], "harness": harness,
              "model": solver["model"], "reasoning_effort": solver["effort"], "dataset": "reviewed-v1"}
    manifest = {"dataset_sha256": INPUTS, "selection": [{"split": s, "uid": u} for s, u in selection]}
    prompt, instructions, schema = ev.solver_material(campaign, harness)
    plan = portable_launch(config["model"], config["reasoning_effort"], instructions)
    payloads = {uid: digest(json.dumps(prepare_inputs(dataset[s, uid]), ensure_ascii=False, indent=2).encode())
                for s, uid in selection}
    folder.parent.mkdir(parents=True, exist_ok=True)
    with camp.activated(campaign), tempfile.TemporaryDirectory(dir=folder.parent, prefix=".prepare-") as tmp:
        staged = Path(tmp) / folder.name
        staged.mkdir()
        material = {"prompt.txt": prompt, "answer.schema.json": schema, "task-instructions.txt": instructions,
                    "launch.template.json": (json.dumps(plan, ensure_ascii=False, indent=2) + "\n").encode(),
                    **ev.runner_material()}
        snap, files = write_snapshot(staged, material)
        write_header(staged, config, manifest, plan, {snap: files}, payloads=payloads, default_snapshot=snap)
        finalize(staged, dataset)
        _retry(lambda: staged.rename(folder))
    return config


def execute(campaign, folder, dataset, runtime_factory, concurrency, retry_failed=False):
    """Run pending questions with the frozen runner; one automatic retry pass for failed questions."""
    with camp.activated(campaign):
        state = run_solver.execute(folder, dataset, runtime_factory(), retry_failed=retry_failed,
                                   concurrency=concurrency)
        if state != "complete" and not retry_failed:
            state = run_solver.execute(folder, dataset, runtime_factory(), retry_failed=True,
                                       concurrency=concurrency)
    return state


def summary(campaign, folder, dataset):
    """State and scores of a package from its stored artifacts (verified evidence, frozen-scorer results)."""
    with camp.activated(campaign):
        package = load_run(folder, dataset)
    selection = package["manifest"]["selection"]
    out = {"run_id": folder.name, "harness": package["config"]["harness"], "state": package["state"],
           "selected": {s: sum(r["split"] == s for r in selection) for s in SPLITS}}
    answered = rows(folder / "results.jsonl") if (folder / "results.jsonl").is_file() else []
    out["answered"] = {s: sum(r["split"] == s for r in answered) for s in SPLITS}
    if package["scores"]:
        modes = package["scores"]["reference_modes"]
        out["scores"] = {s: modes[s] for s in SPLITS if modes[s]["questions"]}
        for split in out["scores"]:
            scored = [r for r in answered if r["split"] == split]
            verified = [r for r in scored if dataset[split, r["uid"]]["review"]["status"] == VERIFIED]
            out["scores"][split]["verified"] = sum(bool(r.get("reviewed_correct")) for r in verified)
            out["scores"][split]["verified_questions"] = len(verified)
    return out


def describe(info):
    lines = [f"{info['run_id']} ({info['harness']}): {info['state']}"]
    for split in SPLITS:
        if info["selected"][split]:
            line = f"  {split}: {info['answered'][split]}/{info['selected'][split]} answered"
            s = (info.get("scores") or {}).get(split)
            if s:
                line += (f"; original {s['original']}/{s['questions']}, reviewed {s['reviewed']}/{s['questions']}, "
                         f"verified {s['verified']}/{s['verified_questions']}")
            lines.append(line)
    return "\n".join(lines)


def main(argv=None, *, campaigns_dir=None, validation_root=VALIDATION_ROOT, runtime_factory=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--campaign", required=True, help="campaign name under experiments/campaigns")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--harness", help="registered harness of the campaign (e.g. S1, C1) for a new run")
    target.add_argument("--resume", metavar="RUN", help="continue an existing run of the campaign")
    parser.add_argument("--split", choices=SPLITS, help="dataset split of a new run (default: train)")
    parser.add_argument("--uid", action="append", help="run only these UIDs of the split (repeatable)")
    parser.add_argument("--limit", type=int, help="run only the first N questions of the split")
    parser.add_argument("--run-id", help="ID of a new run (default: m<NNN>-<harness>-<train|val>)")
    parser.add_argument("--concurrency", type=int, default=1, help=f"questions solved at once (1-{MAX_CONCURRENCY})")
    parser.add_argument("--execute", action="store_true", help="run the solver (live model calls)")
    parser.add_argument("--retry-failed", action="store_true",
                        help="retry failed questions straight away (otherwise one retry pass follows the first)")
    parser.add_argument("--codex-bin")
    args = parser.parse_args(argv)
    try:
        if not 1 <= args.concurrency <= MAX_CONCURRENCY:
            raise ValueError(f"--concurrency must be 1-{MAX_CONCURRENCY}")
        campaign = camp.load(args.campaign, campaigns_dir)
        problems = campaign.check()
        if problems:
            raise ValueError("Campaign is inconsistent: " + "; ".join(problems))
        where = Locations(campaign, validation_root)
        dataset = load_dataset()
        if args.resume:
            if any(v is not None for v in (args.split, args.uid, args.limit, args.run_id)):
                raise ValueError("--resume keeps the frozen settings and selection; --split, --uid, --limit and "
                                 "--run-id are rejected")
            split, folder = where.find(args.resume)
        else:
            split = args.split or "train"
            selection = selection_for(dataset, split, args.uid, args.limit)
            run = where.new_id(args.harness, split, args.run_id)
            folder = where.runs_dir(split) / run
            config = prepare(campaign, folder, args.harness, selection, dataset)
            where.record(split, {"run_id": run, "event": "prepared", "time": now(), "initiated": "manual",
                                 "tool": "scripts/solve.py", "campaign": campaign.name, "harness": args.harness,
                                 "model": config["model"], "reasoning_effort": config["reasoning_effort"],
                                 "split": split, "questions": len(selection),
                                 "subset": bool(args.uid or args.limit)})
            print(f"Prepared {run}: {campaign.name} {args.harness}, {split}, {len(selection)} question(s) "
                  f"in {isolation.plain_path(folder.parent)}")
        info = summary(campaign, folder, dataset)
        if args.execute and info["state"] != "complete":
            factory = runtime_factory or (lambda: preflight(options(), args.codex_bin))
            try:
                state = execute(campaign, folder, dataset, factory, args.concurrency, args.retry_failed)
            finally:
                where.record(split, {"run_id": folder.name, "event": "executed", "time": now(),
                                     "initiated": "manual", "state": summary(campaign, folder, dataset)["state"]})
            info = summary(campaign, folder, dataset)
            print(describe(info))
            if state != "complete":
                print(f"Incomplete: resume with --campaign {campaign.name} --resume {folder.name} --execute")
                return 1
            return 0
        print(describe(info))
        return 0
    except (OSError, ValueError, KeyError) as exc:
        print(f"solve error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
