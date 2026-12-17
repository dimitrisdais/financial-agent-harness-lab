"""Offline test campaigns with real run packages.

The tests need complete run packages, but must not depend on any earlier experiment. `build_campaign` creates
a campaign from the default baseline (solver/) in a temporary folder and produces complete canonical run-v1
packages with the frozen runner (run_solver.execute). The solver's `codex exec` is replaced by `FakeSolver`,
which answers from a fixed synthetic answer table: no model call is made.

The synthetic baseline answers about two thirds of the Train questions correctly, gives a wrong number for the
rest and abstains on two questions, so packages contain correct, incorrect and unresolved outcomes. Prompt
markers change the fake answers: FAKE-BETTER fixes every failed verified question, FAKE-ONE fixes the first one,
FAKE-WORSE breaks every correct verified question.
"""
import atexit
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from financial_agent_harness_lab.optimizer import campaign as camp, evaluation as ev, isolation  # noqa: E402
from financial_agent_harness_lab.runtime import python_runtime  # noqa: E402

BASE = "x001-s1-base"  # the template campaign's incumbent: S1 on all Train questions
SOLVER = {"solver_model": "gpt-6-luna", "solver_effort": "high"}
AGENTS = {"agent_model": "gpt-6-sol", "agent_effort": "medium"}


def correct_answer(record):
    """An answer the scorer accepts in reviewed mode."""
    review = record["review"]
    if review["status"] == "verified":
        return review["answer"]
    if review["status"] == "open" and review["alternatives"]:
        return review["alternatives"][0]["answer"]
    return str(record["qa"]["answer"])


def baseline_answers(dataset):
    """{uid: answer} for every Train question: deterministic mix of correct, wrong and UNRESOLVED answers."""
    answers = {}
    train = sorted(uid for split, uid in dataset if split == "train")
    for i, uid in enumerate(train):
        if i in (5, 17):
            answers[uid] = "UNRESOLVED"
        elif i % 3 == 0:
            answers[uid] = "0"
        else:
            answers[uid] = correct_answer(dataset["train", uid])
    return answers


class FakeSolver:
    """Stands in for the solver's `codex exec` (patched into recording.subprocess.run)."""

    def __init__(self, dataset, interrupt_after=None, fail_first=(), delay=0.0, answers=None):
        self.dataset, self.calls, self.interrupt_after = dataset, 0, interrupt_after
        self.fail_first, self.delay = set(fail_first), delay  # CLI failure on a question's first call
        self.lock, self.running, self.max_running, self.per_uid = threading.Lock(), 0, 0, {}
        self.saved = answers or baseline_answers(dataset)
        verified = lambda u: dataset["train", u]["review"]["status"] == "verified"
        correct = lambda u: self.saved[u] == correct_answer(dataset["train", u])
        self.fixable = sorted(u for u in self.saved if not correct(u) and verified(u))
        self.correct = sorted(u for u in self.saved if correct(u) and verified(u))

    def __call__(self, argv, *, cwd, input, env, stdout, stderr, timeout):
        uid = json.loads((Path(cwd) / "task.json").read_bytes())["uid"]
        with self.lock:
            self.calls += 1
            calls, self.per_uid[uid] = self.calls, self.per_uid.get(uid, 0) + 1
            first = self.per_uid[uid] == 1
            self.running += 1
            self.max_running = max(self.max_running, self.running)
        try:
            time.sleep(self.delay)
            if self.interrupt_after is not None and calls > self.interrupt_after:
                raise KeyboardInterrupt("simulated interruption")
            if first and uid in self.fail_first:
                stderr.write(b"simulated CLI failure\n")
                return SimpleNamespace(returncode=1)
            return self._answer(uid, input, cwd, stdout)
        finally:
            with self.lock:
                self.running -= 1

    def _answer(self, uid, input, cwd, stdout):
        prompt = input.decode("utf-8")
        answer = self.saved.get(uid, "0")
        if ("train", uid) in self.dataset:
            reference = correct_answer(self.dataset["train", uid])
            if "FAKE-BETTER" in prompt and uid in self.fixable:
                answer = reference
            if "FAKE-ONE" in prompt and self.fixable and uid == self.fixable[0]:
                answer = reference
            if "FAKE-WORSE" in prompt and uid in self.correct:
                answer = "0"
            if "FAKE-REGRESS" in prompt and self.correct and uid == self.correct[0]:
                answer = "0"
        (Path(cwd) / "answer.json").write_text(json.dumps({"answer": answer, "brief_work": "fake"}), encoding="utf-8")
        stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":8,"output_tokens":2}}\n')
        return SimpleNamespace(returncode=0)


def solver_runtime():
    """A runtime factory for run_solver.execute (no Codex CLI, no MXC)."""
    rt = SimpleNamespace(python=python_runtime(), codex=Path("codex.exe"), env={}, metadata={},
                         verify=lambda full=False: None)
    return lambda: rt


def make_run(campaign, run, harness, dataset, uids=None, solver=None):
    """Prepare and execute one complete Train package of `harness` with the fake solver."""
    uids = uids or [u for s, u in dataset if s == "train"]
    ev.prepare_run(campaign, run, harness, uids, dataset)
    with patch("financial_agent_harness_lab.recording.subprocess.run", side_effect=solver or FakeSolver(dataset)):
        state = ev.execute_run(campaign, run, dataset, solver_runtime()())
    if state != "complete":
        raise RuntimeError(f"fixture run {run} is {state}")
    return campaign.run_dir(run)


def add_candidate(campaign, name, marker, parent="S1"):
    """Register a candidate whose prompt carries a FakeSolver marker; returns its harness ID."""
    prompt = campaign.prompt_text(parent).replace("{python_executable}", "{python_executable}\n" + marker, 1)
    return camp.register_candidate(campaign, parent=parent, name=name, prompt=prompt,
                                   task_instructions=campaign.task_instructions(parent),
                                   objective=f"Test candidate {marker}.", approach="Fake marker.",
                                   notes=None, origin=f"fixture:{name}")


def build_campaign(campaigns_dir, dataset, name="t1", baseline=True, **options):
    """A campaign from the default seed; with `baseline`, its incumbent is a complete full Train run BASE."""
    campaign = camp.init_campaign(name, "default", description="test", campaigns_dir=campaigns_dir,
                                  **{**SOLVER, **AGENTS, **options})
    if baseline:
        make_run(campaign, BASE, "S1", dataset)
        camp.set_incumbent(campaign, BASE, "fixture baseline")
    return campaign


CANDIDATE_RUN = "x002-c1-full"  # the "pair" template: C1 on all Train questions
PAIR_MARKERS = "FAKE-BETTER FAKE-REGRESS"  # C1 fixes every verified failure and breaks one correct answer
_TEMPLATES = {}


def template(dataset, kind="basic"):
    """A campaigns folder built once per test process and shared read-only: "basic" holds campaign t1 with its
    S1 baseline BASE; "pair" also holds candidate C1 (PAIR_MARKERS) and its full run CANDIDATE_RUN. Tests that
    change a campaign work on a `clone`."""
    if kind not in _TEMPLATES:
        folder = Path(tempfile.mkdtemp(prefix=f"fahl-fixture-{kind}-"))
        atexit.register(shutil.rmtree, isolation.long_path(folder), True)
        campaign = build_campaign(folder, dataset)
        if kind == "pair":
            make_run(campaign, CANDIDATE_RUN, add_candidate(campaign, "Better", PAIR_MARKERS), dataset)
        _TEMPLATES[kind] = folder
    return camp.load("t1", _TEMPLATES[kind])


def clone(source, target):
    """Copy a campaign folder. Run package files are hard links (tests replace such files, never edit them)."""
    src, dst = isolation.long_path(source), isolation.long_path(target)
    shutil.copytree(src, dst, ignore=lambda d, names: ["runs"] if os.path.normcase(d) == os.path.normcase(str(src))
                    else [])

    def link(a, b):
        try:
            os.link(a, b)
        except OSError:
            shutil.copy2(a, b)
    if (src / "runs").is_dir():
        shutil.copytree(src / "runs", dst / "runs", copy_function=link)


# ------------------------------------------------------------------------------------------- fake sandbox
def grants(argv):
    profile = next(a for a in argv if a.startswith("permissions="))
    return [Path(json.loads(f'"{m}"')) for m in re.findall(r'"((?:[^"\\]|\\.)+)" = "read"', profile)]


def fake_sandbox(argv, **kwargs):
    """Emulate MXC: reads allowed only under granted roots; writes and network denied."""
    allowed = grants(argv)
    spec = json.loads(argv[-1])
    inside = lambda p: any(Path(p).resolve().is_relative_to(g.resolve()) for g in allowed)
    out = {"read": {p: "allowed" if inside(p) else "denied:PermissionError" for p in spec["read"]},
           "list": {p: "allowed" if inside(p) else "denied:PermissionError" for p in spec["list"]},
           "write": {p: "denied:PermissionError" for p in spec["write"]}, "network": "denied:PermissionError",
           "utf8_sample": isolation.UTF8_SAMPLE}
    line = isolation.PROBE_MARKER + json.dumps(out, ensure_ascii=False) + "\n"
    return SimpleNamespace(returncode=0, stdout=line.encode("utf-8"))


# ------------------------------------------------------------------------------------------- plans
def pairwise_plan(experiment="01_pairwise", runs=(BASE, CANDIDATE_RUN), max_calls=25, groups=None,
                  max_deep_reviews=20, max_hypotheses=5, campaign="t1"):
    """A pairwise analyze plan over two runs of the "pair" template campaign."""
    groups = groups or {"regression": "all", "fix": "all", "shared_incorrect": "all", "shared_correct": 5}
    lines = ["---", f"experiment_id: {experiment}", "mode: analyze", f"campaign: {campaign}", "runs:",
             *[f"  - {r}" for r in runs], "dataset: reviewed-v1", "split: train", "agent:",
             f"  model: {AGENTS['agent_model']}", f"  effort: {AGENTS['agent_effort']}",
             f"  max_calls: {max_calls}", "  timeout_seconds: 900", "analysis:", "  review_groups:",
             *[f"    {k}: {v}" for k, v in groups.items()], f"  max_deep_reviews: {max_deep_reviews}",
             "  sample_seed: 42", f"  max_hypotheses: {max_hypotheses}", "---", "", "# Objective", "",
             "Compare the two runs on matched Train questions and explain the paired fixes, regressions",
             "and shared errors from the financial sources and the observable work.", ""]
    return "\n".join(lines).encode("utf-8")


def targeted_plan(uids, experiment="02_targeted", target=BASE, max_calls=8, campaign="t1"):
    """A targeted, memory-aware plan on `uids` of the template campaign's `target` run."""
    lines = ["---", f"experiment_id: {experiment}", "mode: targeted", f"campaign: {campaign}",
             "objective: Find credible, general behaviour changes for the target run.",
             "approach: Diagnose Train failures against historical contrasts, then synthesise proposals.",
             f"target_run: {target}", "uids:", *[f"  - {u}" for u in uids], "dataset: reviewed-v1",
             "split: train", "agent:", f"  model: {AGENTS['agent_model']}", f"  effort: {AGENTS['agent_effort']}",
             f"  max_calls: {max_calls}", "  timeout_seconds: 1200", "  concurrency: 4", "selection:",
             "  max_successes: 3", "  max_controls: 2", "analysis:", "  max_proposals: 3", "memory:",
             "  read: true", "  write: true", "---", "", "# Objective", "",
             "Compare the target run with the selected historical runs, propose at most three general",
             "behaviour changes the evidence supports, then propose selective memory updates.", ""]
    return "\n".join(lines).encode("utf-8")
