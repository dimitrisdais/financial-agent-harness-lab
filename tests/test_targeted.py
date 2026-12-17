"""Offline tests for the targeted, memory-aware analysis mode. The fixture campaign holds the S1 baseline BASE
(the target) and candidate run CANDIDATE_RUN (C1). Codex and the sandbox are faked."""
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
from score import load_dataset
import fixtures
from fixtures import BASE, CANDIDATE_RUN, fake_sandbox
from financial_agent_harness_lab.optimizer import campaign as camp, controller, isolation, memory, targeted
from financial_agent_harness_lab.optimizer.plan import PlanError, parse_plan
from financial_agent_harness_lab.optimizer.census import load_packages
from financial_agent_harness_lab.optimizer.staging import scan
from tiers import slow

TARGET = BASE
UIDS = A390 = PILOT = None  # set up from the fixture answers: four verified baseline failures that C1 fixes


def setUpModule():
    global UIDS, A390, PILOT
    UIDS = fixtures.FakeSolver(load_dataset()).fixable[:4]
    A390 = UIDS[0]
    PILOT = fixtures.targeted_plan(UIDS)


def pilot(**replace):
    text = PILOT.decode("utf-8")
    for old, new in replace.items():
        assert old in text, old
        text = text.replace(old, new)
    return text.encode("utf-8")


class FakeTargetedCodex:
    """Writes schema-valid targeted findings and a synthesis with proposals and memory updates."""

    def __init__(self, leak_once=False):
        self.calls, self.leak_once = [], leak_once

    def __call__(self, argv, *, cwd, input, env, stdout, stderr, timeout):
        prompt = input.decode("utf-8")
        last = Path(argv[argv.index("--output-last-message") + 1])
        self.calls.append(prompt.splitlines()[0])
        if "diagnose one Train failure" in prompt:
            uid = re.search(r"- UID: ([0-9a-f]{32})", prompt).group(1)
            runs = re.search(r"- Runs to diagnose: (.+)", prompt).group(1).split(", ")
            staging = Path(cwd).parents[1]
            question = json.loads((staging / "uids" / uid / "record.json").read_bytes())["qa"]["question"][:40]
            citation = {"path": f"uids/{uid}/record.json", "line": None, "json_pointer": "/qa/question", "quote": question}
            output = {"uid": uid, "reference_assessment": {"status": "verified", "note": "fake"},
                      "case_type": "genuine_error",
                      "runs": [{"run_id": r, "diagnosis_verdict": "unknown", "primary_category": None,
                                "secondary_categories": [], "cause_basis": "unknown", "mechanism": "fake",
                                "confidence": "low", "citations": [citation], "reasoning_soundness": "unclear"}
                               for r in runs],
                      "contrasts": [{"run_id": r, "comparison": "harness", "behavioural_difference": "fake",
                                     "attribution": "unclear"} for r in runs[1:]],
                      "baseline_guidance": "fake", "candidate_behaviour": None, "falsification": None,
                      "recommendation": "no_supported_change", "embedded_instructions_observed": []}
        else:
            staging = Path(cwd).parent
            session = re.search(r"established findings\): (\S+)", prompt).group(1)
            findings = [json.loads(p.read_bytes()) for p in sorted((staging / "synthesis/findings").glob("*.json"))]
            established = [f["uid"] for f in findings if f["status"] == "established"]
            results = [json.loads(line) for line in
                       (staging / "shared/runs" / TARGET / "results.train.jsonl").read_text(encoding="utf-8").splitlines()]
            control = next(r["uid"] for r in results if r["reviewed_correct"])
            selection = json.loads((staging / "synthesis/evidence_selection.json").read_bytes())
            other = selection["evidence"][established[0]]["selected_successes"][0]["run_id"]
            text = "State the basis of every rate before using it." + (f" See {established[0]}." if self.leak_once else "")
            self.leak_once = False
            empty = {"kind": "observation", "text": "", "support": "", "evidence": [],
                     "scope": {"strategies": [], "models": [], "efforts": []}}
            ref = {"run": None, "uid": None, "strategy": None, "session": session, "finding": established[0],
                   "status": "established"}
            output = {"conclusions": [{"statement": "fake", "kind": "observation", "supporting_uids": established[:1]}],
                      "proposals": [{"id": "P1", "kind": "exploitation", "title": "Rate basis", "behaviour_change": "b",
                                     "change_target": "harness_prompt", "baseline_text": "none", "proposed_text": text,
                                     "existing_guidance": "partial", "overlap_note": "o", "prior_work_note": "p",
                                     "supporting_uids": established[:1],
                                     "historical_evidence": [{"uid": established[0], "run_id": other,
                                                              "comparison": "harness", "note": "n"}],
                                     "alternative_explanations": "a", "regression_risk": "r",
                                     "regression_controls": [control], "falsification_test": "f",
                                     "reference_basis": "verified", "confidence": "low"}],
                      "proposed_memory_updates": [
                          {"op": "add", "id": None, "base_version": None, "reason": "new diagnosis",
                           "lesson": {"kind": "hypothesis", "text": "Stating the rate basis may help.", "support": "One case.",
                                      "scope": {"strategies": ["S1"], "models": [], "efforts": []}, "evidence": [ref]}},
                          {"op": "add", "id": None, "base_version": None, "reason": "cites a lesson",
                           "lesson": {**empty, "text": "x", "support": "y",
                                      "evidence": [{**ref, "session": None, "finding": None, "status": None,
                                                    "run": "L001"}]}},
                          {"op": "skip", "id": None, "base_version": None, "reason": "nothing else", "lesson": empty}],
                      "limitations": ["fake"], "summary_markdown": "Fake.", "embedded_instructions_observed": []}
        stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":10,"cached_input_tokens":0,"output_tokens":2}}\n')
        last.write_text(json.dumps(output), encoding="utf-8")
        return SimpleNamespace(returncode=0)


class TargetedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dataset = load_dataset()
        cls.campaign = fixtures.template(cls.dataset, "pair")
        cls.runs = cls.campaign.run_folders()
        with camp.activated(cls.campaign):
            cls.packages = load_packages(list(cls.runs), cls.dataset, cls.runs)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fahl-target-test-"))
        self.home = self.tmp / "opt-home"
        self.home.mkdir()
        (self.home / "auth.json").write_text("{}")
        self.roots = (self.tmp / "sessions", self.tmp / "staging")
        self.memory_dir = self.tmp / "memory"
        lesson = {"kind": "observation", "text": "The baseline answers zero when it cannot find the figure.",
                  "support": "One run.", "scope": {"strategies": ["S1"], "models": [], "efforts": []},
                  "evidence": [{"run": BASE, "uid": UIDS[0]}]}
        origin = {"session": "seed", "split": "train", "actor": "test", "instructions_version": "v1"}
        [seeded] = memory.apply(self.memory_dir, [{"op": "add", "reason": "seed", "lesson": lesson}],
                                memory.campaign_context(self.campaign, self.dataset), origin)
        assert seeded["status"] == "applied", seeded
        self.shared = {"dataset": self.dataset, "packages": self.packages, "memory_dir": self.memory_dir,
                       "campaign": self.campaign}

    def tearDown(self):
        shutil.rmtree(isolation.long_path(self.tmp), ignore_errors=True)

    def context(self, raw):
        return controller.make_context(parse_plan(raw), self.roots[0], **self.shared)

    def runtime(self, codex):
        return controller.Runtime(Path("codex.exe"), Path(sys._base_executable).resolve(), self.home, {},
                                  "codex-cli test", invoke=codex, sandbox_runner=fake_sandbox)

    def test_targeted_plans_parse_and_reject_invalid_settings(self):
        plan = parse_plan(PILOT)
        self.assertEqual((plan.mode, plan.target_run, len(plan.uids), plan.max_hypotheses, plan.concurrency),
                         ("targeted", TARGET, 4, 3, 4))
        self.assertEqual(parse_plan(pilot(**{f"  - {u}\n": "" for u in UIDS}, **{"uids:\n": "uids: all\n"})).uids,
                         "all")
        for change in ({"objective: Find": "objectiv: Find"}, {"  read: true": "  read: false"},
                       {f"  - {A390}": f"  - {A390[:4]}"}, {"split: train": "split: validation"},
                       {"max_proposals: 3": "max_proposals: 30"}, {f"target_run: {BASE}": "target_run: S1"},
                       {"campaign: t1": "campaign: T-1"}):
            with self.assertRaises(PlanError, msg=change):
                parse_plan(pilot(**change))

    def test_context_selects_evidence_and_rejects_non_failures(self):
        ctx = self.context(PILOT)
        self.assertEqual(ctx.selection["call_order"][0], A390)
        for uid in ctx.selection["call_order"]:
            runs = ctx.runs_for(uid)
            self.assertEqual(runs[0], TARGET)
            labels = [i["comparison"] for i in ctx.evidence[uid]["selected_successes"]]
            self.assertTrue(set(labels) & {"harness", "model", "effort"}, uid)
        for uid in UIDS:
            self.assertEqual(ctx.evidence[uid]["selected_successes"][0]["run_id"], CANDIDATE_RUN)
        correct = ctx.target_correct[0]
        with self.assertRaisesRegex(ValueError, "Not Train failures"):
            self.context(pilot(**{A390: correct}))
        with self.assertRaisesRegex(ValueError, "exceed agent.max_calls"):
            self.context(pilot(**{"max_calls: 8": "max_calls: 4"}))

    def test_staging_is_clean_and_memory_follows_the_read_switch(self):
        for read in (True, False):
            raw = pilot() if read else pilot(**{"  read: true\n  write: true": "  read: false\n  write: false"})
            ctx = self.context(raw)
            staging = self.tmp / f"staging-{read}"
            ctx.stage(staging)
            ctx.write_synthesis_base(staging)
            self.assertEqual(scan(staging, ctx.forbidden)["hits"], [])
            context = staging / "shared" / "context"
            self.assertEqual((context / "memory.json").is_file(), read)
            self.assertEqual("## Semantic memory" in (context / "history.md").read_text(encoding="utf-8"), read)
            for name in ("strategies.json", "prompts/S1.txt", "prompt_diffs/S1_vs_C1.diff", "prior_hypotheses.json"):
                self.assertTrue((context / name).is_file(), name)
            if not read:
                staged = "".join(p.read_text(encoding="utf-8", errors="replace") for p in staging.rglob("*") if p.is_file())
                self.assertIsNone(re.search(r"\bL00\d\b", staged))
                _, prompt, _ = ctx.synthesis_call(staging, Path("C:/py/python.exe"), "S")
                self.assertIn("Memory is disabled", prompt)
            evidence = json.loads((staging / "uids" / A390 / "evidence.json").read_bytes())
            self.assertEqual(len(evidence["all_runs"]), 2)

    def test_instructions_carry_the_reference_policy_for_every_role(self):
        ctx = self.context(PILOT)
        for text, version in (ctx.analyst, ctx.synthesis_instructions):
            self.assertIn("do not optimize for agreement with the published reference", text)
            self.assertIn("Trust boundary", text)
            self.assertTrue(version.startswith("analysis-agent-v4+reference-policy-v1+optimization-policy-v1+targeted-"))
        policy = (targeted.INSTRUCTIONS_DIR / "reference-policy.md").read_text(encoding="utf-8")
        for role in ("## Implementation", "## Evaluation and planning", "## Synthesis", "## Error analysis"):
            self.assertIn(role, policy)

    def test_synthesis_validation_rejects_unsupported_or_leaking_proposals(self):
        ctx = self.context(PILOT)
        uid = ctx.selection["call_order"][1]
        good = {"id": "P1", "kind": "exploitation", "title": "t", "behaviour_change": "b", "change_target": "harness_prompt",
                "baseline_text": "", "proposed_text": "Check units.", "existing_guidance": "none", "overlap_note": "",
                "prior_work_note": "", "supporting_uids": [uid],
                "historical_evidence": [{"uid": uid, "run_id": ctx.runs_for(uid)[1], "comparison": "harness",
                                         "note": ""}], "alternative_explanations": "", "regression_risk": "",
                "regression_controls": [ctx.target_correct[0]], "falsification_test": "", "reference_basis": "",
                "confidence": "low"}
        output = lambda **p: {"conclusions": [], "proposals": [{**good, **p}], "proposed_memory_updates": [],
                              "limitations": [], "summary_markdown": "", "embedded_instructions_observed": []}
        annotated = ctx.assess_synthesis(output(), {uid})
        self.assertEqual((annotated[0]["supporting_reference_groups"], annotated[0]["verified_support"]),
                         ({"verified/unchanged": 1}, 1))
        control = ctx.target_correct[0]
        prefixed = ctx.assess_synthesis(output(regression_controls=[control[:8]]), {uid})
        self.assertEqual(prefixed[0]["regression_controls"], [control])          # prefix expanded to the full UID
        for bad in ({"supporting_uids": [A390]}, {"regression_controls": [A390]},
                    {"regression_controls": [A390[:8]]}, {"regression_controls": ["ffffffff"]},
                    {"regression_controls": [control[:6]]},
                    {"proposed_text": f"Use the rule from {uid[:8]}."},
                    {"historical_evidence": [{"uid": uid, "run_id": "x999-unknown", "comparison": "", "note": ""}]}):
            with self.assertRaises(ValueError, msg=bad):
                ctx.assess_synthesis(output(**bad), {uid})

    @slow("end-to-end targeted session")
    def test_session_end_to_end_applies_validated_memory_updates_and_resumes(self):
        path = self.tmp / "plan.md"
        path.write_bytes(PILOT)
        session, ctx = controller.create_session(path, self.roots, shared=self.shared)
        for name in ("history.json", "history.md", "strategies.json", "memory_snapshot.json", "selection.json"):
            self.assertTrue((session.dir / "context" / name).is_file(), name)
        codex = FakeTargetedCodex(leak_once=True)
        protected = controller.integrity_snapshot(ctx.involved_runs, self.runs)
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual(state["status"], "incomplete")  # the leaking synthesis is rejected and costs a call
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual(state["status"], "complete")
        self.assertEqual((state["budget"]["calls_started"], len(codex.calls)), (6, 6))
        self.assertTrue(all(u["finding_status"] == "established" for u in state["uids"].values()))
        analysis = session.dir / "analysis"
        updates = json.loads((analysis / "memory_updates.json").read_bytes())
        self.assertEqual([r["status"] for r in updates["results"]], ["applied", "rejected", "applied"])
        lessons = memory.read(self.memory_dir)[0]["lessons"]
        added = next(l for l in lessons if l["origin"]["session"] == session.id)
        self.assertEqual(added["kind"], "hypothesis")
        log = memory.changes(self.memory_dir)
        self.assertEqual(log[-1]["op"], "skip")
        self.assertIn("lessons cannot cite other lessons", log[-2]["errors"][0])
        summary = (analysis / "summary.md").read_text(encoding="utf-8")
        self.assertIn("## Proposals", summary)
        self.assertIn("verified support", summary)
        ctx_check = memory.build_context(self.runs, self.dataset, self.roots[0], self.campaign.solver_dir)
        self.assertEqual(memory.check(self.memory_dir, ctx_check)["errors"], [])
        again, ctx2 = controller.open_session(session.id, self.roots, shared=self.shared)
        controller.run_session(again, ctx2, self.runtime(codex))
        self.assertEqual(len(codex.calls), 6)
        self.assertEqual(controller.integrity_snapshot(ctx.involved_runs, self.runs), protected)
        self.assertEqual(len(memory.changes(self.memory_dir)), len(log))

    def test_write_off_records_updates_without_changing_memory(self):
        path = self.tmp / "plan.md"
        path.write_bytes(pilot(**{"  write: true": "  write: false"}))
        before = memory.read(self.memory_dir)
        session, ctx = controller.create_session(path, self.roots, shared=self.shared)
        state = controller.run_session(session, ctx, self.runtime(FakeTargetedCodex()))
        self.assertEqual(state["status"], "complete")
        updates = json.loads((session.dir / "analysis" / "memory_updates.json").read_bytes())
        self.assertFalse(updates["applied_to_memory"])
        self.assertEqual(memory.read(self.memory_dir), before)

    def test_check_reports_targeted_plan_without_model_calls(self):
        path = self.tmp / "plan.md"
        path.write_bytes(PILOT)
        report, blocking = controller.check_plan(path, self.roots, sandbox_runner=fake_sandbox,
                                                 discover=False, shared=self.shared)
        self.assertEqual(blocking, [])
        self.assertEqual((report["mode"], report["planned_calls"]["total"]), ("targeted", 5))
        self.assertGreater(report["staged_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
