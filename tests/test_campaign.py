"""Offline tests for campaigns and the long-running campaign controller (optimizer/loop.py).

Codex (planner, implementer, analysts, syntheses), the sandbox and the financial solver are faked: no model
calls and no real solver executions. The fake solver (tests/fixtures.py) repeats a fixed synthetic answer table
unless the candidate prompt carries a marker (FAKE-BETTER fixes verified failures, FAKE-ONE fixes one, FAKE-WORSE
breaks answers).
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import score
from score import load_dataset
from financial_agent_harness_lab.run_format import load_run
from financial_agent_harness_lab.optimizer import (campaign as camp, controller, evaluation as ev, history as hist,
                                                   isolation, loop, memory as mem, roles)
from financial_agent_harness_lab.optimizer.plan import PlanError, parse_plan
from financial_agent_harness_lab.optimizer.staging import scan
from financial_agent_harness_lab.runtime import python_runtime
from fixtures import BASE, FakeSolver, build_campaign, clone, fake_sandbox, make_run, template
from tiers import slow

UID_RE = re.compile(r"[0-9a-f]{32}")
PROTECTED = [ROOT / "solver" / "harnesses.json", ROOT / "solver" / "strategies.json",
             ROOT / "solver" / "harnesses" / "S1.txt", ROOT / "solver" / "task-instructions" / "S1.txt",
             ROOT / "scripts" / "score.py", ROOT / "scripts" / "run_solver.py",
             ROOT / "data" / "train.jsonl", ROOT / "data" / "validation.jsonl"]


def digest_files(paths):
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths if p.is_file()}


def tree_stats(folder):
    """{relative path: (size, mtime)} — changes whenever a (hard-linked) file is edited in place."""
    base = isolation.long_path(folder)
    return {os.path.relpath(os.path.join(d, n), base): (os.stat(os.path.join(d, n)).st_size,
                                                        os.stat(os.path.join(d, n)).st_mtime_ns)
            for d, _, names in os.walk(base) for n in names}


def plan_text(campaign="t1", mode="autonomous", budget=None, evaluation=None, extra="", solver_concurrency=None,
              baseline=BASE):
    b = {"max_iterations": 6, "max_agent_calls": 80, "max_solver_tasks": 400, "max_full_evaluations": 2,
         "patience": 3, **(budget or {})}
    e = {"screening_controls": 4, "max_screening_targets": 6, "min_screening_gain": 2, "min_promotion_gain": 2,
         "sample_seed": 7, "max_review_questions": 3, "implementation_attempts": 2, **(evaluation or {})}
    block = lambda name, d: f"{name}:\n" + "".join(f"  {k}: {v}\n" for k, v in d.items())
    return (f"---\nexperiment_id: t_{mode}\nmode: {mode}\ncampaign: {campaign}\n"
            + (f"baseline: {baseline}\n" if baseline else "") +
            "dataset: reviewed-v1\nsplit: train\nobjective: Improve verified Train accuracy.\n"
            "research_direction: null\nallowed_changes:\n  harness_prompt: true\n  task_instructions: true\n"
            "  model_configuration: false\n  solver_orchestration: false\n  tools: false\n"
            "solver:\n  model: gpt-6-luna\n  effort: high\n"
            + (f"  concurrency: {solver_concurrency}\n" if solver_concurrency is not None else "") +
            "agent:\n  model: gpt-6-sol\n  effort: medium\n  timeout_seconds: 600\n  concurrency: 2\n"
            "memory:\n  read: true\n  write: true\n" + block("budget", b) + block("evaluation", e)
            + "investigation:\n  max_questions: 3\n  max_proposals: 2\n  max_successes: 3\n  max_controls: 2\n"
            + extra + "---\n\n# Test campaign\n\nOffline test.\n")


# ------------------------------------------------------------------------------------------------ fakes
def decision(action, **block):
    out = {"assessment": "a", "action": action, "rationale": f"fake {action}", "expected_benefit": "e", "risks": "r",
           "embedded_instructions_observed": [],
           "investigate": {"run": None, "uids": [], "focus": "f"},
           "experiment": {"source": "new", "proposal_ref": None, "parent": None,
                          "hypothesis": {"title": "State the basis of each figure", "kind": "exploration",
                                         "behaviour_change": "b", "rationale": "r"},
                          "target_uids": [], "control_uids": []},
           "evaluate": {"strategy": "S1", "scope": "full", "purpose": "p"}, "stop": {"reason": "fake stop"}}
    for key, value in block.items():
        out[key] = {**out[key], **value}
    return out


def citation(staging, uid):
    question = json.loads((staging / "uids" / uid / "record.json").read_bytes())["qa"]["question"][:40]
    return {"path": f"uids/{uid}/record.json", "line": None, "json_pointer": "/qa/question", "quote": question}


class FakeAgents:
    """Planner, implementer, targeted and review analysts and syntheses."""

    def __init__(self, decisions, marker="FAKE-BETTER", bad_implementation_once=False):
        self.decisions, self.marker, self.bad_once = list(decisions), marker, bad_implementation_once
        self.calls, self.planner_contexts = [], []

    def __call__(self, argv, *, cwd, input, env, stdout, stderr, timeout):
        prompt = input.decode("utf-8")
        last = Path(argv[argv.index("--output-last-message") + 1])
        first = prompt.splitlines()[0]
        self.calls.append(first)
        cwd = Path(cwd)
        if first.startswith("# Task: choose the next research action"):
            self.planner_contexts.append({p.relative_to(cwd).as_posix(): p.read_bytes()
                                          for p in cwd.rglob("*") if p.is_file()})
            output = self.decisions.pop(0) if self.decisions else decision("stop")
        elif first.startswith("# Task: implement one hypothesis"):
            parent = (cwd / "parent" / "prompt.txt").read_text(encoding="utf-8")
            task = (cwd / "parent" / "task-instructions.txt").read_text(encoding="utf-8")
            text = parent + f"\nCheck the basis of every figure before answering. {self.marker}\n"
            if self.bad_once:
                self.bad_once, text = False, text.replace("{python_executable}", "python")
            output = {"name": "Basis check", "objective": "Reduce scope errors.", "approach": "Adds a basis check.",
                      "prompt_text": text, "task_instructions_text": task, "change_summary": "adds a check",
                      "expected_benefits": "b", "regression_risks": "r", "embedded_instructions_observed": []}
        elif "diagnose one Train failure" in first or "review one question" in first:
            uid = re.search(r"- UID: ([0-9a-f]{32})", prompt).group(1)
            runs = re.search(r"- Runs to diagnose: (.+)", prompt).group(1).split(", ")
            staging = cwd.parents[1]
            output = {"uid": uid, "reference_assessment": {"status": "verified", "note": "fake"},
                      "case_type": "genuine_error",
                      "runs": [{"run_id": r, "diagnosis_verdict": "unknown", "primary_category": None,
                                "secondary_categories": [], "cause_basis": "unknown", "mechanism": "fake",
                                "confidence": "low", "citations": [citation(staging, uid)],
                                "reasoning_soundness": "unclear"} for r in runs],
                      "contrasts": [{"run_id": r, "comparison": "harness", "behavioural_difference": "fake",
                                     "attribution": "unclear"} for r in runs[1:]],
                      "embedded_instructions_observed": []}
            if "review one question" in first:
                output.update(candidate_effect="unclear", mechanism="fake", general_lesson=None)
            else:
                output.update(baseline_guidance="fake", candidate_behaviour="Check the basis of each figure.",
                              falsification=None, recommendation="candidate_change")
        else:
            staging = cwd.parent
            session = re.search(r"established findings\): (\S+)", prompt).group(1)
            findings = [json.loads(p.read_bytes()) for p in sorted((staging / "synthesis/findings").glob("*.json"))]
            established = [f["uid"] for f in findings if f["status"] == "established"]
            review = "interpret a candidate evaluation" in first
            ref = {"run": None, "uid": None, "strategy": None, "session": session, "finding": established[0],
                   "status": "established"}
            lesson = {"op": "add", "id": None, "base_version": None, "reason": "fake",
                      "lesson": {"kind": "tested_conclusion" if review else "hypothesis",
                                 "text": "Checking the basis of figures was " + ("evaluated." if review else "proposed."),
                                 "support": "Fake.", "scope": {"strategies": ["S1"], "models": [], "efforts": []},
                                 "evidence": [ref]}}
            output = {"conclusions": [{"statement": "fake", "kind": "observation", "supporting_uids": established[:1]}],
                      "proposed_memory_updates": [lesson], "limitations": [], "summary_markdown": "Fake.",
                      "embedded_instructions_observed": []}
            if review:
                output.update(decision_assessment={"agrees": True, "note": "fake"}, follow_up_hypotheses=[
                    {"id": "F1", "title": "Extend the basis check", "kind": "exploitation", "behaviour_change": "b",
                     "rationale": "r", "supporting_uids": established[:1], "confidence": "low"}])
            else:
                output["proposals"] = [{"id": "P1", "kind": "exploration", "title": "Basis check",
                                        "behaviour_change": "b", "change_target": "harness_prompt",
                                        "baseline_text": "", "proposed_text": "Check the basis of every figure.",
                                        "existing_guidance": "none", "overlap_note": "", "prior_work_note": "",
                                        "supporting_uids": [], "historical_evidence": [],
                                        "alternative_explanations": "", "regression_risk": "",
                                        "regression_controls": [], "falsification_test": "",
                                        "reference_basis": "", "confidence": "low"}]
        stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":10,"cached_input_tokens":0,"output_tokens":2}}\n')
        last.write_text(json.dumps(output), encoding="utf-8")
        return SimpleNamespace(returncode=0)


# ------------------------------------------------------------------------------------------------ tests
class CampaignTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dataset = load_dataset()
        cls._build_template()

    @classmethod
    def _build_template(cls):
        # One campaign with a complete S1 baseline run per test process (tests/fixtures.py); tests work on clones.
        cls.template = template(cls.dataset)
        cls.template_stats = tree_stats(cls.template.runs_dir / BASE)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fahl-camp-test-"))
        self.campaigns = self.tmp / "campaigns"
        clone(self.template.root, self.campaigns / "t1")
        self.campaign = camp.load("t1", self.campaigns)
        self.home = self.tmp / "opt-home"
        self.home.mkdir()
        (self.home / "auth.json").write_text("{}")
        self.roots = (isolation.long_path(self.tmp / "sessions"), self.tmp / "staging")
        self.protected = digest_files(PROTECTED)

    def tearDown(self):
        self.assertEqual(digest_files(PROTECTED), self.protected, "protected components changed")
        shutil.rmtree(isolation.long_path(self.tmp), ignore_errors=True)
        if tree_stats(self.template.runs_dir / BASE) != self.template_stats:
            self.fail("the test edited a shared (hard-linked) baseline file in place")

    def write_plan(self, **kw):
        path = self.campaign.plans_dir / f"plan-{len(list(self.campaign.plans_dir.glob('*.md')))}.md"
        path.write_text(plan_text(**kw), encoding="utf-8")
        return path

    def agent_runtime(self, agents):
        return controller.Runtime(Path("codex.exe"), Path(sys._base_executable).resolve(), self.home, {},
                                  "codex-cli test", invoke=agents, sandbox_runner=fake_sandbox)

    def solver_runtime(self):
        rt = SimpleNamespace(python=python_runtime(), codex=Path("codex.exe"), env={}, metadata={},
                             verify=lambda full=False: None)
        return lambda: rt

    def run_loop(self, plan, agents, solver, session=None):
        if session is None:
            session, lctx = loop.create(plan, campaign=self.campaign, dataset=self.dataset, roots=self.roots)
        else:
            session, lctx = loop.open_(session.dir, campaign=self.campaign, dataset=self.dataset, roots=self.roots)
        with patch("financial_agent_harness_lab.recording.subprocess.run", side_effect=solver):
            state = loop.run(session, lctx, self.agent_runtime(agents), self.solver_runtime(), log=lambda *_: None)
        return session, state

    # -- campaign structure and isolation ----------------------------------------------------------------
    def test_initialized_campaign_holds_the_seed_and_empty_memory(self):
        fresh = camp.init_campaign("t2", "default", description="d", solver_model="gpt-6-luna",
                                   solver_effort="high", agent_model="gpt-6-sol", agent_effort="medium",
                                   campaigns_dir=self.campaigns)
        self.assertEqual(fresh.check(), [])
        self.assertEqual(fresh.run_folders(), {})
        self.assertEqual([e["strategy"] for e in loop.strat.load(fresh.solver_dir)["strategies"]], ["S1"])
        self.assertEqual(fresh.prompt_text("S1").encode(), (ROOT / "solver" / "harnesses" / "S1.txt").read_bytes())
        self.assertEqual(fresh.task_instructions("S1").encode(),
                         (ROOT / "solver" / "task-instructions" / "S1.txt").read_bytes())
        self.assertEqual(mem.read(fresh.memory_dir)[0]["lessons"], [])
        self.assertEqual(camp.experiments(fresh), [])
        self.assertIsNone(camp.incumbent(fresh)["run"])
        self.assertEqual(fresh.config["solver"], {"model": "gpt-6-luna", "effort": "high"})
        self.assertEqual(fresh.config["initialized_from"]["seed"], "default")
        with self.assertRaises((ValueError, FileExistsError)):
            camp.init_campaign("t2", "default", description="again", solver_model="gpt-6-luna",
                               solver_effort="high", agent_model="gpt-6-sol", agent_effort="medium",
                               campaigns_dir=self.campaigns)
        # The template campaign: the same seed plus one complete baseline run that is its incumbent.
        c = self.campaign
        self.assertEqual(c.check(), [])
        self.assertEqual(list(c.run_folders()), [BASE])
        self.assertEqual(camp.incumbent(c)["run"], BASE)
        history = hist.build_history(self.dataset, c.run_folders(), list(c.run_folders()),
                                     camp.load_packages(c, self.dataset))
        self.assertEqual([r["run_id"] for r in history["runs"]], [BASE])
        self.assertEqual(history["runs"][0]["train"]["reviewed_correct"], 38)

    def test_campaigns_start_from_any_seed(self):
        kw = dict(description="d", solver_model="gpt-6-luna", solver_effort="high", agent_model="gpt-6-sol",
                  agent_effort="medium", campaigns_dir=self.campaigns)
        c1 = loop.strat.load(self.campaign.solver_dir)  # register a candidate to seed from
        self.assertEqual([e["strategy"] for e in c1["strategies"]], ["S1"])
        prompt = self.campaign.prompt_text("S1") + "\nSeed marker.\n"
        camp.register_candidate(self.campaign, parent="S1", name="Seeded", prompt=prompt,
                                task_instructions=self.campaign.task_instructions("S1"), objective="o",
                                approach="a", notes=None, origin="test:seed")
        from_campaign = camp.init_campaign("t2", "t1:C1", **kw)
        self.assertEqual(from_campaign.prompt_text("S1"), prompt)
        self.assertEqual(from_campaign.registry()["harnesses"]["S1"]["name"], "Seeded")
        self.assertEqual(from_campaign.config["initialized_from"]["seed"], "t1:C1")
        folder = self.tmp / "own"
        folder.mkdir()
        (folder / "prompt.txt").write_text("Solve it with {python_executable}.\n", encoding="utf-8")
        (folder / "task-instructions.txt").write_text("Answer in JSON.\n", encoding="utf-8")
        (folder / "harness.json").write_text(json.dumps({"name": "Mine"}), encoding="utf-8")
        from_folder = camp.init_campaign("t3", str(folder), **kw)
        self.assertEqual((from_folder.prompt_text("S1"), from_folder.task_instructions("S1")),
                         ("Solve it with {python_executable}.\n", "Answer in JSON.\n"))
        self.assertEqual(from_folder.registry()["harnesses"]["S1"]["name"], "Mine")
        for bad in ("t1:C9", "nope:S1", str(self.tmp / "missing")):
            with self.subTest(bad), self.assertRaises(ValueError):
                camp.init_campaign("t4", bad, **kw)
        (folder / "prompt.txt").write_text("No placeholder.\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "exactly once"):
            camp.init_campaign("t4", str(folder), **kw)
        # A reference campaign (solver material without campaign.json) seeds but cannot run.
        (self.campaigns / "t1" / "campaign.json").rename(self.campaigns / "t1" / "campaign.off")
        with self.assertRaisesRegex(ValueError, "reference campaign"):
            camp.load("t1", self.campaigns)
        self.assertEqual(camp.init_campaign("t5", "t1:S1", **kw).check(), [])
        self.assertIn("t1", camp.list_references(self.campaigns))
        (self.campaigns / "t1" / "campaign.off").rename(self.campaigns / "t1" / "campaign.json")

    def test_campaign_plans_parse_and_reject_forbidden_settings(self):
        plan = parse_plan(plan_text().encode())
        self.assertEqual((plan.mode, plan.campaign, plan.baseline, plan.research_direction), ("autonomous", "t1", BASE, None))
        for old, new in (("model_configuration: false", "model_configuration: true"),
                         ("tools: false", "tools: true"), ("campaign: t1", "campaign: T1"),
                         ("split: train", "split: validation"), ("  harness_prompt: true\n  task_instructions: true",
                                                                  "  harness_prompt: false\n  task_instructions: false")):
            with self.assertRaises(PlanError, msg=new):
                parse_plan(plan_text().replace(old, new).encode())
        with self.assertRaises(PlanError):
            parse_plan(plan_text(mode="experiment").encode())
        self.assertEqual(plan.solver_concurrency, 1)  # sequential unless the plan asks otherwise
        self.assertEqual(parse_plan(plan_text(solver_concurrency=4).encode()).solver_concurrency, 4)
        for bad in (0, 9, "four"):
            with self.assertRaises(PlanError, msg=bad):
                parse_plan(plan_text(solver_concurrency=bad).encode())
        wrong_solver = parse_plan(plan_text().replace("effort: high", "effort: low").encode())
        with self.assertRaisesRegex(ValueError, "fixed configuration"):
            loop.LoopContext(wrong_solver, self.campaign, self.dataset, self.roots)

    def test_model_configurations_are_fixed_for_every_call(self):
        self.assertEqual(self.campaign.config["agents"], {"model": "gpt-6-sol", "effort": "medium"})
        for old, new in (("model: gpt-6-sol", "model: gpt-6-luna"), ("effort: medium", "effort: high")):
            with self.subTest(new), self.assertRaisesRegex(ValueError, "agent must use the campaign's fixed"):
                loop.LoopContext(parse_plan(plan_text().replace(old, new).encode()), self.campaign, self.dataset,
                                 self.roots)
        lctx = loop.LoopContext(parse_plan(plan_text().encode()), self.campaign, self.dataset, self.roots)
        sub = loop.investigation_plan(lctx, 1, BASE, ["a" * 32], "focus")
        self.assertIn("agent:\n  model: gpt-6-sol\n  effort: medium\n", sub)
        with self.assertRaisesRegex(ValueError, "agent must use the campaign's fixed"):
            controller.make_context(parse_plan(sub.replace("effort: medium", "effort: low").encode()),
                                    self.roots[0], campaign=self.campaign, dataset=self.dataset)
        folder = ev.prepare_run(self.campaign, "x001-s1-baseline", "S1", [u for s, u in self.dataset if s == "train"][:2],
                                self.dataset)
        config = json.loads((folder / "config.json").read_bytes())
        self.assertEqual((config["model"], config["reasoning_effort"]), ("gpt-6-luna", "high"))
        self.assertIn('"gpt-6-luna"', (folder / "launch.template.json").read_text(encoding="utf-8"))

    def test_staged_context_is_scoped_to_the_campaign(self):
        lctx = loop.LoopContext(parse_plan(plan_text().encode()), self.campaign, self.dataset, self.roots)
        history, _ = lctx.view()
        state = loop.new_state("x", lctx, loop.incumbent_of(lctx, history))
        files = dict(loop.planner_files(lctx, state, history))
        text = b"".join(files.values()).decode("utf-8")
        other = self.other_campaign()
        for name in ("t2", "x009-s1-other", "Other harness marker"):
            self.assertNotIn(name, text, name)
        self.assertIn(BASE, text)
        staging = self.tmp / "scan"
        for rel, data in files.items():
            (staging / "planner" / rel).parent.mkdir(parents=True, exist_ok=True)
            (staging / "planner" / rel).write_bytes(data)
        self.assertEqual(scan(staging, lctx.forbidden())["hits"], [])
        # An investigation sub-session stages only the campaign's own run and no other campaign's knowledge.
        uids = loop._default_investigation(lctx, history, BASE)[:2]
        sub = self.tmp / "inv.md"
        sub.write_text(loop.investigation_plan(lctx, 1, BASE, uids, "focus"), encoding="utf-8")
        ctx = controller.make_context(parse_plan(sub.read_bytes()), self.roots[0], campaign=self.campaign,
                                      dataset=self.dataset)
        self.assertEqual({r for u in uids for r in ctx.runs_for(u)}, {BASE})
        ctx.stage(self.tmp / "inv-staging")
        staged = b"".join(p.read_bytes() for p in (self.tmp / "inv-staging").rglob("*") if p.is_file())
        for name in (b"t2", b"x009-s1-other", b"Other harness marker"):
            self.assertNotIn(name, staged)
        foreign = self.campaign.foreign_files()
        for path in (other.root / "campaign.json", other.solver_dir / "harnesses" / "S1.txt",
                     other.runs_dir / "x009-s1-other" / "results.jsonl"):
            self.assertIn(isolation.plain_path(path), [isolation.plain_path(f) for f in foreign])

    def other_campaign(self):
        """A second campaign in the same folder, with its own prompt and a small run."""
        folder = self.tmp / "other-seed"
        folder.mkdir()
        (folder / "prompt.txt").write_text("Other harness marker. Use {python_executable}.\n", encoding="utf-8")
        (folder / "task-instructions.txt").write_bytes((ROOT / "solver" / "task-instructions" / "S1.txt").read_bytes())
        other = camp.init_campaign("t2", str(folder), description="other", solver_model="gpt-6-luna",
                                   solver_effort="high", agent_model="gpt-6-sol", agent_effort="medium",
                                   campaigns_dir=self.campaigns)
        make_run(other, "x009-s1-other", "S1", self.dataset, uids=self.train_uids(2))
        return other

    @slow("end-to-end campaign workflow")
    def test_other_campaigns_are_denied_and_validation_never_staged(self):
        other = self.other_campaign()
        foreign = {isolation.plain_path(p) for p in self.campaign.foreign_files()}
        for path in (other.solver_dir / "harnesses" / "S1.txt", other.solver_dir / "strategies.json",
                     other.runs_dir / "x009-s1-other" / "results.jsonl", other.memory_dir / "changes.jsonl"):
            self.assertIn(isolation.plain_path(path), foreign)
        lctx = loop.LoopContext(parse_plan(plan_text().encode()), self.campaign, self.dataset, self.roots)
        forbidden = lctx.forbidden()
        validation = {u for s, u in self.dataset if s == "validation"}
        self.assertLessEqual(validation, forbidden["validation"])
        agents = FakeAgents([])
        report, blocking = loop.check(self.write_plan(), campaign=self.campaign, dataset=self.dataset,
                                      roots=self.roots, runtime=self.agent_runtime(agents))
        self.assertEqual((blocking, report["scan_hits"]), ([], []))
        checks = {(c["path"], c["observed"]) for c in report["probe"]["checks"]}
        denied = {p for p, o in checks if o.startswith("denied")}
        self.assertIn(str(isolation.plain_path(other.solver_dir / "harnesses" / "S1.txt")),
                      {str(isolation.plain_path(Path(p))) for p in denied})
        # A planner context staged after a full workflow still names no Validation UID.
        _, state = self.run_loop(self.write_plan(), FakeAgents([decision("investigate"), decision("stop")]),
                                 FakeSolver(self.dataset))
        self.assertEqual(state["stop_reason"], "fake stop")
        staged = self.tmp / "rescan"
        history, _ = lctx.view()
        for rel, data in loop.planner_files(lctx, state, history):
            (staged / "planner" / rel).parent.mkdir(parents=True, exist_ok=True)
            (staged / "planner" / rel).write_bytes(data)
        self.assertEqual(scan(staged, forbidden)["hits"], [])
        for session in Path(self.roots[0]).iterdir():  # analysis sub-sessions staged no Validation evidence
            for selection in session.rglob("selection.json"):
                text = selection.read_text(encoding="utf-8")
                self.assertFalse(any(u in text for u in validation))

    def test_check_is_model_free_and_reports_budget(self):
        agents = FakeAgents([])
        report, blocking = loop.check(self.write_plan(), campaign=self.campaign, dataset=self.dataset,
                                      roots=self.roots, runtime=self.agent_runtime(agents))
        self.assertEqual(blocking, [])
        self.assertTrue(report["probe"]["passed"])
        self.assertEqual(agents.calls, [])
        self.assertEqual(report["incumbent"], {"run": BASE, "harness": "S1"})
        history, _ = loop.LoopContext(parse_plan(plan_text().encode()), self.campaign, self.dataset,
                                      self.roots).view()
        self.assertEqual(report["incumbent_failures"], len(loop.failures_of(history, BASE)))
        self.assertEqual(report["incumbent_failures"], 60 - 38)
        self.assertEqual(report["screening_cohort"], {"targets": 6, "controls": 4, "uids": 10})
        self.assertEqual(report["costs"]["experiment"]["then_if_screening_passes"]["solver_tasks"], 60)

    def test_implementation_rules(self):
        leak = roles.LeakChecker(self.dataset)
        parent, task = self.campaign.prompt_text("S1"), self.campaign.task_instructions("S1")
        good = {"name": "n", "objective": "o", "approach": "a", "prompt_text": parent + "\nMore care.",
                "task_instructions_text": task, "change_summary": "c", "expected_benefits": "b",
                "regression_risks": "r", "embedded_instructions_observed": []}
        allowed = {"harness_prompt": True, "task_instructions": False}
        self.assertEqual(roles.implementation_problems(good, parent, task, allowed, leak, set()), [])
        uid = next(u for s, u in self.dataset if s == "train")
        for bad in ({"prompt_text": parent}, {"prompt_text": parent.replace("{python_executable}", "py")},
                    {"task_instructions_text": task + " x"}, {"prompt_text": parent + f" see {uid}"},
                    {"name": "two\nlines"}):
            self.assertTrue(roles.implementation_problems({**good, **bad}, parent, task, allowed, leak, set()), bad)

    # -- solver execution: sequential and parallel -------------------------------------------------------
    def prepare(self, run, uids):
        return ev.prepare_run(self.campaign, run, "S1", uids, self.dataset)

    def execute(self, run, solver, **kw):
        with patch("financial_agent_harness_lab.recording.subprocess.run", side_effect=solver):
            return ev.execute_run(self.campaign, run, self.dataset, self.solver_runtime()(), **kw)

    def train_uids(self, n):
        return [u for s, u in self.dataset if s == "train"][:n]

    def test_parallel_and_sequential_execution_produce_identical_packages(self):
        uids = self.train_uids(12)
        failing = uids[2:4]
        packages = {}
        for concurrency, run in ((1, "x001-s1-seq"), (4, "x002-s1-par")):
            solver = FakeSolver(self.dataset, fail_first=failing, delay=0.05)
            self.prepare(run, uids)
            self.assertNotEqual(self.execute(run, solver, concurrency=concurrency), "complete")
            package = ev.package_state(self.campaign, run, self.dataset)
            self.assertEqual(sorted(ev.failed_questions(package)), sorted(failing))
            self.assertEqual(self.execute(run, solver, concurrency=concurrency, retry_failed=True), "complete")
            self.assertEqual(solver.calls, 14)  # 12 questions + 2 retries; nothing completed is repeated
            if concurrency == 1:
                self.assertEqual(solver.max_running, 1)
            else:
                self.assertGreater(solver.max_running, 1)
                self.assertLessEqual(solver.max_running, concurrency)
            folder = self.campaign.runs_dir / run
            with camp.activated(self.campaign):
                package = load_run(folder, self.dataset)  # verifies every file against the catalogue
                rescored, _ = score.evaluate(folder, self.dataset, True)
            self.assertEqual(rescored, json.loads((folder / "scores.json").read_bytes()))  # deterministic scoring
            self.assertEqual(package["counts"]["selected"], 12)
            attempts = sorted((a["uid"], a["attempt_id"], a["status"]) for a in package["attempts"])
            self.assertEqual(len(attempts), 14)
            self.assertEqual({a for a in attempts if a[0] in failing and a[1] == "a001"},
                             {(u, "a001", "cli_failed") for u in failing})
            packages[concurrency] = (attempts, *((folder / n).read_bytes() for n in
                                                 ("results.jsonl", "scores.json", "token_usage.json")))
        self.assertEqual(packages[1], packages[4])

    def test_attempt_limit_caps_dispatched_tasks(self):
        uids, run = self.train_uids(10), "x001-s1-limit"
        self.prepare(run, uids)
        solver = FakeSolver(self.dataset, delay=0.05)
        self.execute(run, solver, concurrency=4, attempt_limit=3)
        self.assertEqual((solver.calls, ev.package_attempts(self.campaign, run)), (3, 3))
        self.execute(run, solver, concurrency=4, attempt_limit=3)  # the package already holds its allowance
        self.assertEqual(solver.calls, 3)
        self.assertEqual(self.execute(run, solver, concurrency=4), "complete")
        self.assertEqual((solver.calls, set(solver.per_uid.values())), (10, {1}))
        with self.assertRaises(ValueError):
            self.execute(run, solver, concurrency=0)

    def test_interrupted_parallel_execution_recovers_without_repeating_work(self):
        import run_solver
        uids, run = self.train_uids(8), "x001-s1-crash"
        self.prepare(run, uids)
        solver = FakeSolver(self.dataset, delay=0.05)
        real = run_solver.publish_attempt
        crashed = []

        def dies_once(folder, scratch, record):  # the process "dies" before its first publication
            if not crashed:
                crashed.append(record["uid"])
                raise KeyboardInterrupt("simulated crash")
            return real(folder, scratch, record)

        with patch.object(run_solver, "publish_attempt", side_effect=dies_once):
            with self.assertRaises(KeyboardInterrupt):
                self.execute(run, solver, concurrency=3)
        started = solver.calls
        self.assertEqual(started, 3)  # nothing new starts after the interruption; running ones finished
        self.assertEqual(ev.package_attempts(self.campaign, run), 0)  # finished but not yet published
        # Resume: the orphaned attempts are recovered from scratch and counted first; with an allowance of
        # three attempts nothing new is started.
        self.execute(run, solver, concurrency=3, attempt_limit=3)
        self.assertEqual((solver.calls, ev.package_attempts(self.campaign, run)), (started, 3))
        package = ev.package_state(self.campaign, run, self.dataset)
        self.assertEqual({a["status"] for a in package["attempts"]}, {"ok"})
        self.assertEqual(self.execute(run, solver, concurrency=3), "complete")
        self.assertEqual((solver.calls, set(solver.per_uid.values())), (8, {1}))  # no question ran twice

    def test_worker_interruption_stops_dispatch_and_publishes_running_tasks(self):
        uids, run = self.train_uids(9), "x001-s1-int"
        self.prepare(run, uids)
        solver = FakeSolver(self.dataset, interrupt_after=4, delay=0.05)
        with self.assertRaises(KeyboardInterrupt):
            self.execute(run, solver, concurrency=3)
        package = ev.package_state(self.campaign, run, self.dataset)
        self.assertEqual(len(package["attempts"]), solver.calls)  # every started task is recorded and counted
        self.assertLess(solver.calls, 9)
        self.assertIn("interrupted", {a["status"] for a in package["attempts"]})
        resumed = FakeSolver(self.dataset)
        self.execute(run, resumed, concurrency=3)
        self.assertEqual(self.execute(run, resumed, concurrency=3, retry_failed=True), "complete")
        done = {a["uid"] for a in package["attempts"] if a["status"] == "ok"}
        self.assertFalse(done & set(resumed.per_uid))  # completed questions are not repeated

    @slow("end-to-end campaign workflow")
    def test_retry_pass_respects_the_solver_task_budget(self):
        # Screening needs 2 x 10 tasks (affordable with 22). Three baseline questions fail once and are retried
        # (13 used); the candidate may then start only 9 of its 10 questions and its retry pass none.
        text = plan_text(budget={"max_solver_tasks": 22}, solver_concurrency=4)
        lctx = loop.LoopContext(parse_plan(text.encode()), self.campaign, self.dataset, self.roots)
        history, _ = lctx.view()
        cohort = ev.screening_cohort(history, BASE, max_targets=6, n_controls=4, seed=7)["uids"]
        solver = FakeSolver(self.dataset, fail_first=cohort[:3])
        agents = FakeAgents([decision("experiment")], marker="FAKE-WORSE")
        _, state = self.run_loop(self.write_plan(budget={"max_solver_tasks": 22}, solver_concurrency=4), agents,
                                 solver)
        self.assertEqual(solver.calls, 22)
        self.assertEqual(loop.usage(state, lctx)["solver_tasks"], 22)  # exactly the budget, never more
        exp = state["iterations"][0]
        self.assertEqual(exp["steps"]["decision"]["status"], "failed")
        self.assertTrue(all(r["concurrency"] == 4 for r in exp["runs"].values()))
        self.assertTrue(any("exceeds the solver-task budget" in m for m in state["messages"]))

    # -- full workflow -------------------------------------------------------------------------------------
    @slow("end-to-end campaign workflow")
    def test_new_campaign_runs_its_first_baseline_then_plans(self):
        fresh = build_campaign(self.campaigns, self.dataset, name="t2", baseline=False)
        plan = fresh.plans_dir / "p.md"
        plan.write_text(plan_text(campaign="t2", baseline=None), encoding="utf-8")
        report, blocking = loop.check(plan, campaign=fresh, dataset=self.dataset, roots=self.roots,
                                      runtime=self.agent_runtime(FakeAgents([])))
        self.assertEqual(blocking, [])
        self.assertEqual(report["incumbent"], {"run": None, "harness": "S1"})
        self.assertTrue(any("No incumbent run yet" in n for n in report["notes"]))
        agents = FakeAgents([decision("stop")])
        session, lctx = loop.create(plan, campaign=fresh, dataset=self.dataset, roots=self.roots)
        with patch("financial_agent_harness_lab.recording.subprocess.run", side_effect=FakeSolver(self.dataset)):
            state = loop.run(session, lctx, self.agent_runtime(agents), self.solver_runtime(), log=lambda *_: None)
        first = state["iterations"][0]
        self.assertTrue(first["decision"]["controller"])
        run = first["run_ids"]["baseline"]
        self.assertEqual(run, "x001-s1-base")
        self.assertEqual(camp.incumbent(fresh)["run"], run)
        self.assertEqual(state["incumbent"], {"run": run, "harness": "S1"})
        self.assertEqual(state["initial_incumbent"], {"run": run, "harness": "S1"})
        self.assertEqual(camp.experiments(fresh)[0]["kind"], "baseline")
        self.assertEqual(state["stop_reason"], "fake stop")
        self.assertEqual(len(agents.planner_contexts), 1)  # the planner saw the campaign with its baseline
        # A plan without `baseline` follows the incumbent; a stale baseline is refused.
        self.assertEqual(loop.check(plan, campaign=fresh, dataset=self.dataset, roots=self.roots,
                                    runtime=self.agent_runtime(FakeAgents([])))[1], [])
        plan.write_text(plan_text(campaign="t2", baseline="x009-s1-old"), encoding="utf-8")
        self.assertTrue(loop.check(plan, campaign=fresh, dataset=self.dataset, roots=self.roots,
                                   runtime=self.agent_runtime(FakeAgents([])))[1])

    @slow("end-to-end campaign workflow")
    def test_autonomous_campaign_promotes_an_improved_candidate(self):
        agents = FakeAgents([decision("investigate"), decision("experiment"), decision("stop")],
                            bad_implementation_once=True)
        session, state = self.run_loop(self.write_plan(solver_concurrency=4), agents, FakeSolver(self.dataset))
        self.assertEqual(state["status"], "stopped")
        self.assertEqual(state["stop_reason"], "fake stop")
        actions = [it["action"] for it in state["iterations"]]
        self.assertEqual(actions, ["investigate", "experiment", "stop"])
        inv, exp = state["iterations"][0], state["iterations"][1]
        self.assertEqual(inv["steps"]["investigation"]["status"], "complete")
        self.assertEqual(exp["steps"]["candidate"], "C1")
        self.assertEqual(len(exp["steps"]["implementation_attempts"]), 2)  # first one rejected, second accepted
        self.assertEqual(exp["steps"]["decision"]["status"], "accepted")
        self.assertEqual(exp["steps"]["review"]["status"], "complete")
        self.assertEqual(set(exp["run_ids"]), {"baseline", "candidate", "full"})
        record = camp.experiments(self.campaign)[0]
        self.assertEqual((record["candidate"], record["decision"]), ("C1", "accepted"))
        self.assertGreaterEqual(record["screening"]["verified_net"], 2)
        self.assertEqual(record["screening"]["baseline_instability"], 0)
        self.assertEqual(camp.incumbent(self.campaign)["run"], exp["run_ids"]["full"])
        self.assertEqual(state["incumbent"]["harness"], "C1")
        registry = self.campaign.registry()["harnesses"]
        self.assertEqual(set(registry), {"S1", "C1"})
        self.assertIn("FAKE-BETTER", self.campaign.prompt_text("C1"))
        self.assertEqual(self.campaign.check(), [])
        kinds = sorted(l["kind"] for l in mem.read(self.campaign.memory_dir)[0]["lessons"])
        self.assertEqual(kinds, ["hypothesis", "tested_conclusion"])
        # The second planner call saw the investigation results and the memory written by its synthesis.
        second = agents.planner_contexts[1]
        self.assertTrue(any(k.startswith("sessions/") for k in second))
        self.assertIn(b"Checking the basis", second["memory.json"])
        third = json.loads(agents.planner_contexts[2]["experiments.json"])
        self.assertEqual(third["experiments"][0]["decision"], "accepted")
        summary = (session.dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("accepted", summary)
        used = loop.usage(state, loop.open_(session.dir, campaign=self.campaign, dataset=self.dataset,
                                            roots=self.roots)[1])
        self.assertEqual((used["solver_tasks"], used["full_evaluations"]), (10 + 10 + 60, 1))

    @slow("end-to-end campaign workflow")
    def test_degraded_candidate_is_rejected_and_kept(self):
        agents = FakeAgents([decision("experiment")], marker="FAKE-WORSE")
        _, state = self.run_loop(self.write_plan(budget={"patience": 1}), agents, FakeSolver(self.dataset))
        exp = state["iterations"][0]
        self.assertEqual(exp["steps"]["decision"]["status"], "rejected")
        self.assertNotIn("full", exp["run_ids"])
        self.assertEqual(camp.incumbent(self.campaign)["run"], BASE)
        self.assertIn("C1", self.campaign.registry()["harnesses"])
        self.assertIn("rejected", next(e for e in loop.strat.load(self.campaign.solver_dir)["strategies"]
                                       if e["strategy"] == "C1")["notes"])
        self.assertEqual(state["stop_reason"], "1 consecutive evaluations without promotion (patience)")

    @slow("end-to-end campaign workflow")
    def test_small_gain_is_inconclusive(self):
        solver = FakeSolver(self.dataset)
        hypothesis = decision("experiment")["experiment"]["hypothesis"]
        agents = FakeAgents([decision("experiment", experiment={"target_uids": solver.fixable[:1],
                                                                 "hypothesis": hypothesis})], marker="FAKE-ONE")
        _, state = self.run_loop(self.write_plan(), agents, solver)
        exp = state["iterations"][0]
        self.assertEqual(exp["steps"]["cohort"]["targets"][0], solver.fixable[0])  # requested targets come first
        self.assertEqual(exp["steps"]["decision"]["status"], "inconclusive")
        self.assertEqual(camp.experiments(self.campaign)[0]["screening"]["verified_net"], 1)
        self.assertEqual(camp.incumbent(self.campaign)["run"], BASE)

    @slow("end-to-end campaign workflow")
    def test_budget_limits_stop_the_campaign(self):
        # Screening needs 20 solver tasks; with 10 the planner's experiment is refused (twice) and the loop stops.
        agents = FakeAgents([decision("experiment"), decision("experiment")])
        _, state = self.run_loop(self.write_plan(budget={"max_solver_tasks": 10}), agents, FakeSolver(self.dataset))
        self.assertEqual(state["status"], "stopped")
        self.assertEqual(state["stop_reason"], "planner did not return an acceptable action")
        self.assertIn("needs", state["iterations"][0]["planner"]["problems"][0])
        self.assertEqual(self.campaign.registry()["harnesses"].keys(), {"S1"})
        # Iteration limit.
        agents = FakeAgents([decision("investigate"), decision("investigate")])
        _, state = self.run_loop(self.write_plan(budget={"max_iterations": 1}), agents, FakeSolver(self.dataset))
        self.assertEqual((len(state["iterations"]), state["stop_reason"]), (1, "iteration limit reached"))

    @slow("end-to-end campaign workflow")
    def test_interrupted_session_resumes_without_repeating_work(self):
        plan = self.write_plan(budget={"patience": 1}, solver_concurrency=4)  # interrupted while parallel
        agents = FakeAgents([decision("experiment")], marker="FAKE-WORSE")
        with self.assertRaises(KeyboardInterrupt):
            self.run_loop(plan, agents, FakeSolver(self.dataset, interrupt_after=14))
        session = next(p for p in Path(self.roots[0]).iterdir() if loop.is_campaign_session(p))
        state = json.loads((session / "state.json").read_bytes())
        self.assertEqual(state["status"], "interrupted")
        run_ids = dict(state["iterations"][0]["run_ids"])
        self.assertFalse((self.campaign.root / ".loop.lock").exists())
        calls_before = len(agents.calls)
        _, state = self.run_loop(plan, agents, FakeSolver(self.dataset), session=controller.Session(session))
        exp = state["iterations"][0]
        self.assertEqual({k: exp["run_ids"][k] for k in run_ids}, run_ids)
        self.assertEqual(exp["steps"]["decision"]["status"], "rejected")
        self.assertEqual(len(camp.experiments(self.campaign)), 1)
        self.assertEqual(set(self.campaign.registry()["harnesses"]), {"S1", "C1"})
        self.assertNotIn("# Task: implement one hypothesis as a candidate harness (campaign t1)",
                         agents.calls[calls_before:])
        self.assertEqual(len(self.campaign.run_folders()), 3)

    @slow("end-to-end campaign workflow")
    def test_experiment_mode_runs_one_explicit_hypothesis(self):
        extra = ("hypothesis:\n  title: Restate the question before answering\n  kind: exploration\n"
                 "  behaviour_change: Restate the asked metric and period first.\n  rationale: Untested idea.\n")
        agents = FakeAgents([], marker="FAKE-WORSE")
        _, state = self.run_loop(self.write_plan(mode="experiment", extra=extra), agents, FakeSolver(self.dataset))
        self.assertEqual(state["stop_reason"], "experiment complete")
        self.assertEqual(len(state["iterations"]), 1)
        self.assertFalse(any(c.startswith("# Task: choose the next research action") for c in agents.calls))
        self.assertEqual(camp.experiments(self.campaign)[0]["title"], "Restate the question before answering")


if __name__ == "__main__":
    unittest.main()
