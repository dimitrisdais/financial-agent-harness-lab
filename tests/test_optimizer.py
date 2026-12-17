"""Offline tests for the analysis modes. Zero model calls: Codex and the sandbox are faked."""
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
from score import load_dataset
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures
from fixtures import BASE, CANDIDATE_RUN, fake_sandbox
from financial_agent_harness_lab.optimizer import campaign as camp
from financial_agent_harness_lab.optimizer import controller, isolation
from financial_agent_harness_lab.optimizer import findings as findings_module
from financial_agent_harness_lab.optimizer.agent import observed_command_outputs, run_call
from financial_agent_harness_lab.optimizer.census import load_packages, select_reviews
from financial_agent_harness_lab.optimizer.prompts import DEVELOPER_INSTRUCTIONS, uid_prompt
from financial_agent_harness_lab.optimizer.findings import (assess_finding, assess_synthesis, check_citation,
                                                            validate, UID_FINDING_SCHEMA)
from financial_agent_harness_lab.optimizer.plan import PlanError, parse_plan, VALIDATION_REJECTION
from financial_agent_harness_lab.optimizer.staging import forbidden_uids, scan

PILOT = fixtures.pairwise_plan("00_pairwise_pilot", max_calls=6, max_deep_reviews=3, max_hypotheses=3,
                               groups={"regression": "all", "fix": 1, "shared_incorrect": 1, "shared_correct": 0})
FULL = fixtures.pairwise_plan()
PAIR = (BASE, CANDIDATE_RUN)


def plan_text(**overrides):
    text = PILOT.decode("utf-8")
    for old, new in overrides.items():
        assert old in text, old
        text = text.replace(old, new)
    return text.encode()


def leaky_sandbox(argv, **kwargs):
    result = fake_sandbox(argv, **kwargs)
    line = result.stdout.decode()[len(isolation.PROBE_MARKER):]
    data = json.loads(line)
    data["read"] = {p: "allowed" for p in data["read"]}
    return SimpleNamespace(returncode=0, stdout=(isolation.PROBE_MARKER + json.dumps(data)).encode())


def broken_sandbox(argv, **kwargs):
    raise OSError("sandbox unavailable")


class FakeCodex:
    """Stands in for `codex exec`: writes events and a structured final message."""

    def __init__(self, fail_uids=(), bad_quote_uids=(), probe_output=None, corrupt_uids=(), long_summary_once=False):
        self.calls, self.fail_uids, self.bad_quote_uids = [], set(fail_uids), set(bad_quote_uids)
        self.corrupt_uids = set(corrupt_uids)  # the first answer for these UIDs has a U+FFFD-damaged quote
        self.probe_output = probe_output
        self.long_summary_once = long_summary_once  # the first synthesis exceeds the string limit (live run)

    def __call__(self, argv, *, cwd, input, env, stdout, stderr, timeout):
        prompt = input.decode()
        last = Path(argv[argv.index("--output-last-message") + 1])
        self.calls.append(prompt.splitlines()[0])
        events = [{"type": "thread.started"},
                  {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 0,
                                                       "output_tokens": 10, "reasoning_output_tokens": 5}}]
        if "security probe" in prompt:
            events.insert(1, {"type": "item.completed", "item": {"type": "command_execution",
                                                                 "aggregated_output": self.probe_output}})
            output = {"done": True}
        elif "diagnose one Train question" in prompt:
            uid = re.search(r"- UID: ([0-9a-f]{32})", prompt).group(1)
            if uid in self.fail_uids:
                self.fail_uids.discard(uid)
                stdout.write(b'{"type":"thread.started"}\n')
                return SimpleNamespace(returncode=1)
            staging = Path(cwd).parents[1]
            question = json.loads((staging / "uids" / uid / "record.json").read_bytes())["qa"]["question"]
            quote = "fabricated text absent from source" if uid in self.bad_quote_uids else question[:40]
            if uid in self.corrupt_uids:
                self.corrupt_uids.discard(uid)
                quote = quote[:5] + "�" + quote[6:]
            runs = re.search(r"- Runs: (\S+), (\S+) ", prompt).groups()
            output = {"uid": uid, "reference_assessment": {"status": "verified", "note": "fake"},
                      "runs": [{"run_id": run, "diagnosis_verdict": "unknown", "primary_category": None,
                                "secondary_categories": [], "cause_basis": "unknown", "mechanism": "fake",
                                "confidence": "low", "citations": [{"path": f"uids/{uid}/record.json", "line": None,
                                                                    "json_pointer": "/qa/question", "quote": quote}]}
                               for run in runs],
                      "paired_explanation": "fake", "generalizable_lesson": None, "embedded_instructions_observed": []}
        else:
            staging = Path(cwd).parent
            findings = [json.loads(p.read_bytes()) for p in sorted((staging / "synthesis/findings").glob("*.json"))]
            established = [f["uid"] for f in findings if f["status"] == "established"]
            summary = "Fake synthesis."
            if self.long_summary_once:
                self.long_summary_once, summary = False, "x" * 6521
            output = {"taxonomy": [], "limitations": ["fake"], "summary_markdown": summary,
                      "embedded_instructions_observed": [],
                      "hypotheses": [{"id": "H1", "title": "t", "mechanism": "m", "supporting_uids": established[:1],
                                      "evidence_refs": [], "proposed_change": "c", "change_target": "harness_prompt",
                                      "predicted_fix_uids": [], "counterexample_uids": [], "regression_risk": "r",
                                      "evaluation_cohort": [], "confidence": "low"}] if established else []}
        stdout.write(b"".join((json.dumps(e) + "\n").encode() for e in events))
        last.write_text(json.dumps(output), encoding="utf-8")
        return SimpleNamespace(returncode=0)


class OptimizerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dataset = load_dataset()
        cls.campaign = fixtures.template(cls.dataset, "pair")
        cls.runs = cls.campaign.run_folders()
        with camp.activated(cls.campaign):
            cls.packages = load_packages(PAIR, cls.dataset, cls.runs)
        cls.shared = {"dataset": cls.dataset, "packages": cls.packages, "campaign": cls.campaign}
        cls.pilot = controller.Context(parse_plan(PILOT), **cls.shared)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fahl-opt-test-"))
        self.home = self.tmp / "opt-home"
        self.home.mkdir()
        (self.home / "auth.json").write_text("{}")
        self.roots = (self.tmp / "sessions", self.tmp / "staging")
        self.pilot_path = self.tmp / "pilot.md"
        self.pilot_path.write_bytes(PILOT)

    def tearDown(self):
        shutil.rmtree(isolation.long_path(self.tmp), ignore_errors=True)

    def runtime(self, codex=None, sandbox=fake_sandbox):
        return controller.Runtime(Path("codex.exe"), Path(sys._base_executable).resolve(), self.home, {},
                                  "codex-cli test", invoke=codex or FakeCodex(), sandbox_runner=sandbox)

    def session(self, plan=PILOT):
        path = self.tmp / "plan.md"
        path.write_bytes(plan)
        return controller.create_session(path, self.roots, shared=self.shared)

    # Plans
    def test_plans_parse_and_reject_invalid_settings(self):
        for raw in (PILOT, FULL):
            self.assertEqual(parse_plan(raw).runs, PAIR)
        cases = {"split: train": ("split: validation", "Train only"),
                 "model: gpt-6-sol": ("model: gpt-4o", "allowlist|one of"),
                 "effort: medium": ("effort: maximum", "effort"),
                 "campaign: t1": ("campaign: T-1", "campaign must name"),
                 "mode: analyze": ("mode: optimize", "not implemented"),
                 "sample_seed: 42": ("sample_seed: 42\n  extra_switch: true", "Unknown analysis keys"),
                 "max_calls: 6": ("max_calls: 6\n  max_calls: 7", "Duplicate plan key")}
        for old, (new, message) in cases.items():
            with self.subTest(new=new), self.assertRaisesRegex(PlanError, message):
                parse_plan(plan_text(**{old: new}))
        with self.assertRaises(PlanError) as caught:
            parse_plan(plan_text(**{"split: train": "split: validation"}))
        self.assertEqual(str(caught.exception), VALIDATION_REJECTION)

    def test_budget_must_cover_planned_calls(self):
        plan = parse_plan(plan_text(**{"max_calls: 6": "max_calls: 3"}))
        with self.assertRaisesRegex(ValueError, "exceed agent.max_calls"):
            controller.Context(plan, **self.shared)

    # Census and selection
    def test_fixture_counts_and_snapshots(self):
        census = self.pilot.census
        solver = fixtures.FakeSolver(self.dataset)
        answers = fixtures.baseline_answers(self.dataset)
        correct = sum(a == fixtures.correct_answer(self.dataset["train", u]) for u, a in answers.items())
        fixable = len(solver.fixable)
        self.assertEqual(census["counts"], {"regression": 1, "fix": fixable,
                                            "shared_incorrect": 60 - correct - fixable, "shared_correct": correct - 1})
        self.assertEqual(len(census["uids"]), 60)
        self.assertEqual({run: census["totals"][run]["reviewed_correct"] for run in PAIR},
                         {BASE: correct, CANDIDATE_RUN: correct + fixable - 1})
        package_snapshots = set(self.packages[BASE]["evidence"]["snapshots"])
        train_snapshots = {row["runs"][BASE]["snapshot"] for row in census["uids"].values()}
        self.assertEqual(package_snapshots, train_snapshots)
        self.assertEqual(len(train_snapshots), 1)
        self.assertTrue(all(row["runs"][r]["snapshot_prompt_sha256"] for row in census["uids"].values()
                            for r in row["runs"]))
        self.assertFalse(any(census["unmatched"].values()))
        session, _ = self.session()
        staged = {p.name for p in (controller.staging_dir(session) / f"shared/runs/{BASE}/snapshots").iterdir()}
        self.assertEqual(staged, train_snapshots)

    def test_selection_is_sorted_seeded_and_truncates_in_priority_order(self):
        groups = {"regression": ["r2", "r1"], "fix": [f"f{i}" for i in range(8)],
                  "shared_incorrect": [f"i{i}" for i in range(6)], "shared_correct": [f"c{i}" for i in range(45)]}
        quotas = {"regression": "all", "fix": "all", "shared_incorrect": "all", "shared_correct": 5}
        first = select_reviews(groups, quotas, 20, 42)
        shuffled = {k: list(reversed(v)) for k, v in groups.items()}
        self.assertEqual(first["selected"], select_reviews(shuffled, quotas, 20, 42)["selected"])
        self.assertEqual(first["selected"]["regression"], ["r1", "r2"])
        self.assertEqual(len(first["call_order"]), 21 - 1)  # 2 + 8 + 6 + 5 = 21 -> truncated to 20
        self.assertEqual(sum(map(len, first["omitted_by_truncation"].values())), 1)
        self.assertEqual(len(first["omitted_by_truncation"]["shared_correct"]), 1)
        tight = select_reviews(groups, quotas, 3, 42)
        self.assertEqual(tight["selected"]["regression"], ["r1", "r2"])
        self.assertEqual(len(tight["selected"]["fix"]), 1)
        self.assertEqual(tight["selected"]["shared_correct"] + tight["selected"]["shared_incorrect"], [])
        self.assertIn("python_version", tight)
        self.assertNotEqual(select_reviews(groups, quotas, 20, 7)["selected"]["shared_correct"],
                            first["selected"]["shared_correct"])

    def test_pilot_selection_has_one_of_each_requested_group(self):
        sel = self.pilot.selection
        self.assertEqual({g: len(u) for g, u in sel["selected"].items()},
                         {"regression": 1, "fix": 1, "shared_incorrect": 1, "shared_correct": 0})
        self.assertEqual(self.pilot.planned_calls, 4)

    # Staging and contamination
    def test_staging_filters_splits_renames_instructions_and_scans_clean(self):
        session, ctx = self.session()
        staging = controller.staging_dir(session)
        files = [p for p in staging.rglob("*") if p.is_file()]
        self.assertFalse([p for p in files if p.name == "AGENTS.md"])
        self.assertTrue([p for p in files if p.name == "solver-AGENTS.md.txt"])
        shared = staging / f"shared/runs/{BASE}"
        self.assertEqual(set(json.loads((shared / "scores.train.json").read_bytes())["reference_modes"]), {"train"})
        self.assertEqual(set(json.loads((shared / "token_usage.train.json").read_bytes())), {"train"})
        evidence = json.loads((shared / "evidence.train.json").read_bytes())
        self.assertTrue(all(e["path"].startswith("traces/train/") for e in evidence["train_attempts"]))
        self.assertNotIn("coverage", evidence)
        self.assertTrue(all(json.loads(l)["split"] == "train" for l in (shared / "results.train.jsonl").read_bytes().splitlines()))
        self.assertEqual({p.name for p in (staging / "uids").iterdir()}, set(ctx.selection["call_order"]))
        manifest = json.loads((session.dir / "input_manifest.json").read_bytes())
        self.assertEqual(manifest["scan"]["hits"], [])
        self.assertTrue(all(len(e["staged_sha256"]) == 64 for e in manifest["files"]))
        self.assertFalse(any("validation" in e["staged"] or "companion" in e["staged"] for e in manifest["files"]))

    def test_scan_detects_injected_validation_and_companion_uids(self):
        trace = self.tmp / "package" / "traces" / "companion" / ("e" * 32)
        trace.mkdir(parents=True)
        forbidden = forbidden_uids(self.dataset, [self.tmp / "package"])
        validation_uid = sorted(forbidden["validation"])[0]
        companion_uid = sorted(forbidden["companion"])[0]
        root = self.tmp / "contaminated"
        (root / "a").mkdir(parents=True)
        (root / "a/clean.json").write_text(json.dumps({"ok": True}))
        (root / "a/nested.json").write_text(json.dumps({"x": [{"ref": validation_uid.upper()}]}))
        (root / f"a/{companion_uid}.txt").write_text("name only")
        hits = scan(root, forbidden)["hits"]
        self.assertEqual({h["reason"] for h in hits}, {"validation UID", "companion UID"})
        self.assertEqual(len(hits), 2)

    # Launch flags and probe
    def test_analysis_command_isolation_flags(self):
        argv = isolation.exec_command("codex.exe", "gpt-6-luna", "high", "instr", [self.tmp / "a"], self.tmp,
                                      self.tmp / "s.json", self.tmp / "o.json")
        joined = " ".join(argv)
        for flag in ("--ignore-user-config", "--ignore-rules", "--ephemeral", "project_doc_max_bytes=0",
                     "project_root_markers=[]", "mcp_servers={}", 'web_search="disabled"', "windows.sandbox=mxc",
                     '":root" = "deny"', "network = { enabled = false }"):
            self.assertIn(flag, joined)
        for feature in ("plugins", *isolation.DISABLED_FEATURES):
            self.assertIn(feature, argv[argv.index("exec"):])
        self.assertNotIn('"write"', joined)
        self.assertEqual(argv.count("exec"), 1)

    def test_probe_evaluation_fails_closed(self):
        present = [("read", "allowed.txt", "allowed"), ("read", "validation.jsonl", "denied"),
                   ("write", "stage", "denied")]
        good = {"read": {"allowed.txt": "allowed", "validation.jsonl": "denied:PermissionError"},
                "list": {}, "write": {"stage": "denied:PermissionError"}, "network": "denied:PermissionError",
                "utf8_sample": isolation.UTF8_SAMPLE}
        line = lambda d: isolation.PROBE_MARKER + json.dumps(d, ensure_ascii=False)
        self.assertTrue(isolation.evaluate_probe(line(good), 0, present, [])["passed"])
        cp1252 = {**good, "utf8_sample": isolation.UTF8_SAMPLE.encode("cp1252").decode("utf-8", errors="replace")}
        self.assertEqual(isolation.evaluate_probe(line(cp1252), 0, present, [])["failures"][0]["kind"], "encoding")
        leak = json.loads(json.dumps(good)); leak["read"]["validation.jsonl"] = "allowed"
        self.assertFalse(isolation.evaluate_probe(line(leak), 0, present, [])["passed"])
        net = json.loads(json.dumps(good)); net["network"] = "allowed"
        self.assertFalse(isolation.evaluate_probe(line(net), 0, present, [])["passed"])
        self.assertFalse(isolation.evaluate_probe(line(good), 0, present, ["auth.json"])["passed"])
        self.assertFalse(isolation.evaluate_probe("no marker", 0, present, [])["available"])
        unavailable = {"s": {"available": False, "passed": False}}
        with self.assertRaisesRegex(controller.Blocked, "security-probe"):
            controller.probe_verdict(unavailable)
        self.assertIn("live probe passed", controller.probe_verdict(unavailable, {"passed": True}))
        with self.assertRaisesRegex(controller.Blocked, "FAILED"):
            controller.probe_verdict({"s": {"available": True, "passed": False}}, {"passed": True})

    # Citations and findings
    def test_citation_validation(self):
        session, ctx = self.session()
        staging = controller.staging_dir(session)
        uid = ctx.selection["call_order"][0]
        scopes = controller.uid_scopes(uid)
        record = json.loads((staging / f"uids/{uid}/record.json").read_bytes())
        attempt = next((staging / f"uids/{uid}/runs/{CANDIDATE_RUN}/attempts").iterdir())
        events = (attempt / "codex_events.jsonl").read_text(encoding="utf-8").splitlines()
        event_rel = attempt.relative_to(staging).as_posix() + "/codex_events.jsonl"
        good = [{"path": f"uids/{uid}/record.json", "line": None, "json_pointer": "/qa/question",
                 "quote": record["qa"]["question"][:30]},
                {"path": event_rel, "line": 1, "json_pointer": None, "quote": json.loads(events[0])["type"]},
                {"path": f"shared/runs/{BASE}/config.json", "line": None, "json_pointer": None, "quote": BASE}]
        for citation in good:
            self.assertEqual(check_citation(staging, scopes, citation), (True, "verified"), citation)
        question = record["qa"]["question"][:30]
        mangled = {**good[0], "quote": question[:10] + "�" + question[11:]}
        self.assertFalse(check_citation(staging, scopes, mangled)[0])
        other = ctx.selection["call_order"][1]
        bad = {"fabricated": {**good[0], "quote": "not in the source at all"},
               "scope": {**good[0], "path": f"uids/{other}/record.json"},
               "escape": {**good[0], "path": f"uids/{uid}/../{other}/record.json"},
               "line": {**good[1], "line": 10_000},
               "both": {**good[1], "json_pointer": "/type"},
               "pointer": {**good[0], "json_pointer": "/qa/missing"}}
        for name, citation in bad.items():
            with self.subTest(name):
                self.assertFalse(check_citation(staging, scopes, citation)[0])

    def test_findings_status_and_synthesis_support_rule(self):
        session, ctx = self.session()
        staging = controller.staging_dir(session)
        uid = ctx.selection["call_order"][0]
        question = json.loads((staging / f"uids/{uid}/record.json").read_bytes())["qa"]["question"]
        def finding(quote, verdict="unknown"):
            return {"uid": uid, "reference_assessment": {"status": "verified", "note": ""},
                    "runs": [{"run_id": r, "diagnosis_verdict": verdict, "primary_category": None,
                              "secondary_categories": [], "cause_basis": "observed", "mechanism": "",
                              "confidence": "high", "citations": [{"path": f"uids/{uid}/record.json", "line": None,
                                                                   "json_pointer": "/qa/question", "quote": quote}]}
                             for r in ctx.plan.runs],
                    "paired_explanation": "", "generalizable_lesson": None, "embedded_instructions_observed": []}
        row = ctx.census["uids"][uid]
        self.assertEqual(validate(UID_FINDING_SCHEMA, finding(question[:20])), [])
        self.assertEqual(assess_finding(finding(question[:20]), uid, ctx.plan.runs, staging,
                                        controller.uid_scopes(uid), row)["status"], "established")
        weak = assess_finding(finding("invented quote text"), uid, ctx.plan.runs, staging, controller.uid_scopes(uid), row)
        self.assertEqual(weak["status"], "unverified")
        self.assertTrue(weak["invalid_citations"])
        self.assertTrue(assess_finding(finding(question[:20], "correct"), uid, ctx.plan.runs, staging,
                                       controller.uid_scopes(uid), row)["scorer_disagreements"])
        with self.assertRaisesRegex(ValueError, "differs from requested"):
            assess_finding({**finding(question[:20]), "uid": "0" * 32}, uid, ctx.plan.runs, staging,
                           controller.uid_scopes(uid), row)
        hyp = lambda uids: {"taxonomy": [], "limitations": [], "summary_markdown": "", "embedded_instructions_observed": [],
                            "hypotheses": [{"id": "H1", "title": "", "mechanism": "", "supporting_uids": uids,
                                            "evidence_refs": [], "proposed_change": "", "change_target": "harness_prompt",
                                            "predicted_fix_uids": [], "counterexample_uids": [], "regression_risk": "",
                                            "evaluation_cohort": [], "confidence": "low"}]}
        matched, reviewed = set(ctx.census["uids"]), set(ctx.selection["call_order"])
        assess_synthesis(hyp([uid]), 3, {uid}, reviewed, matched, ctx.plan.runs)
        with self.assertRaisesRegex(ValueError, "lack established"):
            assess_synthesis(hyp([uid]), 3, set(), reviewed, matched, ctx.plan.runs)
        with self.assertRaisesRegex(ValueError, "exceed"):
            assess_synthesis(hyp([uid]), 0, {uid}, reviewed, matched, ctx.plan.runs)

    # End-to-end with fake Codex
    def test_pilot_session_end_to_end_and_resume_makes_no_repeat_calls(self):
        protected = controller.integrity_snapshot(PAIR, self.runs)
        codex = FakeCodex(bad_quote_uids=[self.pilot.selection["call_order"][2]])
        session, ctx = self.session()
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual(state["status"], "complete")
        self.assertEqual(state["budget"]["calls_started"], 4)
        self.assertEqual(state["budget"]["solver_calls"], 0)
        self.assertEqual(len(codex.calls), 4)
        statuses = [state["uids"][u]["finding_status"] for u in ctx.selection["call_order"]]
        self.assertEqual(statuses, ["established", "established", "unverified"])
        analysis = session.dir / "analysis"
        for name in ("findings.json", "per_question.csv", "failure_taxonomy.json", "hypotheses.json", "summary.md"):
            self.assertTrue((analysis / name).is_file(), name)
        self.assertEqual(len((analysis / "per_question.csv").read_text().splitlines()), 61)
        self.assertTrue((session.dir / "security/probe-synthesis.json").is_file())
        usage = json.loads((analysis / "usage_summary.json").read_bytes())["analysis_agent"]
        self.assertEqual([r["kind"] for r in usage["invocations"]], ["uid_review"] * 3 + ["synthesis"])
        first = usage["invocations"][0]
        self.assertEqual((first["requested_model"], first["reported_model"], first["effort"]), ("gpt-6-sol", None, "medium"))
        self.assertIsInstance(first["duration_seconds"], float)
        self.assertEqual({k: usage["session"][k] for k in ("invocations", "input_tokens", "cached_input_tokens",
                                                           "output_tokens")},
                         {"invocations": 4, "input_tokens": 400, "cached_input_tokens": 0, "output_tokens": 40})
        self.assertEqual(usage["by_kind"]["uid_review"]["invocations"], 3)
        self.assertIn("| **Session** | 4 |", (analysis / "summary.md").read_text(encoding="utf-8"))
        for call in state["calls"]:
            for name in ("invocation.json", "events.jsonl", "stderr.txt", "usage.json", "prompt.md"):
                self.assertTrue((session.dir / call["dir"] / name).is_file())
        again, _ = controller.open_session(session.id, self.roots, shared=self.shared)
        state = controller.run_session(again, ctx, self.runtime(codex))
        self.assertEqual(state["budget"]["calls_started"], 4)
        self.assertEqual(len(codex.calls), 4)
        self.assertEqual(controller.integrity_snapshot(PAIR, self.runs), protected)

    def test_failed_call_is_retried_on_resume_within_budget(self):
        failing = self.pilot.selection["call_order"][1]
        codex = FakeCodex(fail_uids=[failing])
        session, ctx = self.session()
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual(state["status"], "incomplete")
        self.assertEqual(state["budget"]["calls_started"], 3)
        self.assertEqual(state["synthesis"]["status"], "pending")
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual(state["status"], "complete")
        self.assertEqual(state["budget"]["calls_started"], 5)
        self.assertEqual(state["uids"][failing]["attempts"], 2)

    def test_max_calls_is_never_exceeded(self):
        plan = plan_text(**{"max_calls: 6": "max_calls: 4"})
        uid = self.pilot.selection["call_order"][0]
        codex = FakeCodex(fail_uids=[uid])
        session, ctx = self.session(plan)
        controller.run_session(session, ctx, self.runtime(codex))
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertLessEqual(state["budget"]["calls_started"], 4)
        self.assertNotEqual(state["status"], "complete")
        self.assertTrue(any("Budget" in m for m in state["messages"]))

    def test_interrupted_call_is_marked_and_retried(self):
        session, ctx = self.session()
        state = session.load()
        state["calls"].append({"kind": "uid_review", "uid": ctx.selection["call_order"][0], "attempt": 1,
                               "dir": "codex/x/attempt-01", "status": "running"})
        state["budget"]["calls_started"] = 1
        state["uids"][ctx.selection["call_order"][0]]["attempts"] = 1
        session.save(state)
        state = controller.run_session(session, ctx, self.runtime())
        self.assertEqual(state["calls"][0]["status"], "interrupted")
        self.assertEqual(state["status"], "complete")
        self.assertEqual(state["budget"]["calls_started"], 5)

    def test_probe_failure_or_absence_blocks_before_any_call(self):
        codex = FakeCodex()
        session, ctx = self.session()
        with self.assertRaisesRegex(controller.Blocked, "FAILED"):
            controller.run_session(session, ctx, self.runtime(codex, sandbox=leaky_sandbox))
        with self.assertRaisesRegex(controller.Blocked, "security-probe"):
            controller.run_session(session, ctx, self.runtime(codex, sandbox=broken_sandbox))
        self.assertEqual(codex.calls, [])
        with self.assertRaisesRegex(controller.Blocked, "neither needed"):
            controller.run_session(session, ctx, self.runtime(codex), security_probe=True)
        self.assertEqual(session.load()["budget"]["calls_started"], 0)

    def test_user_approved_live_probe_is_counted_separately(self):
        session, ctx = self.session()
        staging = controller.staging_dir(session)
        _, roots, targets = controller.probe_scope_list(ctx, staging, session.dir, self.home,
                                                        Path(sys._base_executable).resolve())[-1]
        present = [(k, str(p), e) for k, p, e, _ in targets if Path(p).exists()]
        observed = {"read": {}, "list": {}, "write": {}, "network": "denied:PermissionError",
                    "utf8_sample": isolation.UTF8_SAMPLE}
        for kind, path, expected in present:
            observed[kind][path] = "allowed" if expected == "allowed" else "denied:PermissionError"
        codex = FakeCodex(probe_output=isolation.PROBE_MARKER + json.dumps(observed, ensure_ascii=False))
        state = controller.run_session(session, ctx, self.runtime(codex, sandbox=broken_sandbox), security_probe=True)
        self.assertEqual(state["budget"]["security_probe_calls"], 1)
        self.assertEqual(state["budget"]["calls_started"], 4)
        self.assertTrue(state["live_probe"]["passed"])
        self.assertFalse((staging / "probe").exists())

    def test_check_reports_plan_without_model_calls(self):
        report, blocking = controller.check_plan(self.pilot_path, self.roots, sandbox_runner=fake_sandbox,
                                                 shared=self.shared)
        self.assertEqual(report["planned_calls"]["total"], 4)
        self.assertEqual(report["scan_hits"], [])
        self.assertFalse(self.roots[0].exists())

    # Directory configuration
    def test_directory_configuration(self):
        config = self.tmp / ".env.optimizer"
        config.write_text(f"# comment\nOPTIMIZER_STAGING_DIR='{self.tmp / 'stage'}'\n", encoding="utf-8")
        values = isolation.settings(config, environ={})
        self.assertEqual(isolation.staging_root(values), (self.tmp / "stage").resolve())
        override = isolation.settings(config, environ={"OPTIMIZER_STAGING_DIR": str(self.tmp / "other")})
        self.assertEqual(isolation.staging_root(override), (self.tmp / "other").resolve())
        with self.assertRaisesRegex(ValueError, "outside the repository"):
            isolation.staging_root({"OPTIMIZER_STAGING_DIR": "experiments/staging"})
        for line in ("CODEX_HOME=x\n", "OPTIMIZER_SESSIONS_DIR=x\n"):  # sessions always live in the campaign
            config.write_text(line, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "expected one of"):
                isolation.settings(config, environ={})
        self.assertIn("/experiments/campaigns/*/sessions/", (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines())

    @unittest.skipUnless(sys.platform == "win32", "Windows MAX_PATH behaviour")
    def test_sessions_deeper_than_max_path_run_end_to_end(self):
        deep = self.tmp.joinpath(*["d" * 45] * 5, "sessions")  # session files end up well past 260 characters
        roots = (isolation.long_path(deep), self.tmp / "staging")
        codex = FakeCodex(corrupt_uids=[self.pilot.selection["call_order"][0]])
        session, ctx = controller.create_session(self.pilot_path, roots, shared=self.shared)
        controller.run_session(session, ctx, self.runtime(codex))  # one damaged answer -> retried on resume
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual((state["status"], state["budget"]["calls_started"]), ("complete", 5))
        lengths = [len(str(isolation.plain_path(p))) for p in session.dir.rglob("*")]
        self.assertGreater(max(lengths), 300)
        self.assertTrue((session.dir / "analysis/summary.md").is_file())
        call = session.dir / state["calls"][0]["dir"]
        self.assertEqual({p.name for p in call.iterdir()} >= {"output.schema.json", "last_message.json",
                                                              "events.jsonl", "invocation.json"}, True)
        # Codex was only ever given short paths.
        command = json.loads((call / "invocation.json").read_bytes())["command"]
        self.assertTrue(all(len(a) < 200 for a in command if a.endswith(".json")))
        plain = str(isolation.plain_path(session.dir))
        for reference in (plain, session.id):
            reopened, ctx2 = controller.open_session(reference, roots, shared=self.shared)
            self.assertEqual(controller.resume_check(reopened, ctx2)[2]["total"], 0)
        report, blocking = controller.check_plan(self.pilot_path, roots, sandbox_runner=fake_sandbox,
                                                 shared=self.shared)
        self.assertEqual(blocking, [])
        self.assertGreater(report["longest_paths"]["session"], 300)
        self.assertLessEqual(report["longest_paths"]["staged"], isolation.MAX_PATH)

    def test_atomic_write_retries_a_transiently_locked_target(self):
        from unittest import mock
        from financial_agent_harness_lab.optimizer import files
        target = self.tmp / "state.json"
        real, failures = files.os.replace, []
        def flaky(src, dst):
            if len(failures) < 3:  # what OneDrive does while it uploads the previous version
                failures.append(dst)
                raise PermissionError(5, "Access is denied")
            real(src, dst)
        with mock.patch.object(files.os, "replace", flaky):
            files.atomic_json(target, {"ok": 1})
        self.assertEqual((json.loads(target.read_bytes()), len(failures)), ({"ok": 1}, 3))
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith("tmp")], [])
        with mock.patch.object(files.os, "replace", side_effect=PermissionError(5, "denied")), \
                mock.patch.object(files, "RETRY_SECONDS", 0.2), self.assertRaises(PermissionError):
            files.atomic_bytes(target, b"x")

    def test_long_path_helpers_round_trip(self):
        if sys.platform != "win32":
            self.skipTest("Windows only")
        for text in ("C:\\a\\b", "\\\\server\\share\\x"):
            long = isolation.long_path(Path(text))
            self.assertTrue(str(long).startswith("\\\\?\\"))
            self.assertEqual(isolation.long_path(long), long)
            self.assertEqual(str(isolation.plain_path(long)), text)

    def test_resume_accepts_a_session_path(self):
        session, _ = self.session()
        opened, _ = controller.open_session(str(session.dir), (self.tmp / "elsewhere", self.roots[1]),
                                            shared=self.shared)
        self.assertTrue(opened.dir.samefile(session.dir))

    # UTF-8
    def unicode_staging(self):
        staging = self.tmp / "unicode"
        (staging / "uids/u").mkdir(parents=True)
        text = "Leases expiring 2017\u20132021 are \u201cindustrial\u201d; the tenant\u2019s share is 12\u00a0%."
        (staging / "uids/u/record.json").write_bytes(json.dumps({"qa": {"question": text}}, ensure_ascii=False).encode())
        (staging / "uids/u/events.jsonl").write_bytes((json.dumps({"out": text}) + "\n").encode())  # \u escapes
        (staging / "uids/u/notes.txt").write_bytes(text.encode("utf-8"))
        (staging / "uids/u/legacy.txt").write_bytes(text.encode("cp1252", errors="replace"))
        return staging, text

    def test_unicode_citations_require_exact_characters(self):
        staging, text = self.unicode_staging()
        cite = lambda path, quote, line=None, pointer=None: check_citation(
            staging, ["uids/u"], {"path": f"uids/u/{path}", "line": line, "json_pointer": pointer, "quote": quote})
        exact = "2017\u20132021 are \u201cindustrial\u201d; the tenant\u2019s"
        self.assertEqual(cite("record.json", exact, pointer="/qa/question"), (True, "verified"))
        self.assertEqual(cite("events.jsonl", exact, line=1), (True, "verified"))
        self.assertEqual(cite("notes.txt", exact), (True, "verified"))
        damaged = {"replacement character": exact.replace("\u2013", "\ufffd"),
                   "ASCII hyphen": exact.replace("\u2013", "-"),
                   "straight quotes": exact.replace("\u201c", '"').replace("\u201d", '"'),
                   "cp1252 mojibake": exact.encode("utf-8").decode("cp1252", errors="replace")}
        for name, quote in damaged.items():
            with self.subTest(name):
                self.assertEqual(cite("notes.txt", quote), (False, "quote not found at the cited location"))
        self.assertEqual(cite("legacy.txt", "Leases expiring"), (False, "cited file is not valid UTF-8"))

    def test_corruption_markers_need_regeneration_unless_in_source(self):
        staging, text = self.unicode_staging()
        source = findings_module.scope_text(staging, ["uids/u"])
        self.assertIn(text, source)
        clean = {"a": [text, "plain"]}
        self.assertEqual(findings_module.corrupted_text(clean, source), [])
        bad = {"a": ["2017\ufffd2021"], "b": "\u00e2\u20ac\u0153quoted\u00e2\u20ac\u009d"}
        self.assertEqual({c["field"] for c in findings_module.corrupted_text(bad, source)}, {"$.a[0]", "$.b"})
        (staging / "uids/u/trace.txt").write_bytes("solver console printed 2017\ufffd2021".encode("utf-8"))
        source = findings_module.scope_text(staging, ["uids/u"])
        self.assertEqual(findings_module.corrupted_text({"a": "2017\ufffd2021"}, source), [])
        # ...but a citation quote is judged at its own location: a failed quote with a marker is damage.
        failed = [{"run_id": "r", "path": "uids/u/notes.txt", "quote": "2017\ufffd2021", "verified": False}]
        quoted = {"runs": [{"citations": [{"quote": "2017\ufffd2021"}]}]}
        self.assertEqual(len(findings_module.corrupted_text(quoted, source, failed)), 1)
        self.assertEqual(findings_module.corrupted_text(quoted, source, [{**failed[0], "verified": True}]), [])

    def test_unicode_round_trip_through_a_real_subprocess(self):
        """Prompt via stdin, events and the final message cross a real process boundary as UTF-8."""
        script = self.tmp / "fake_codex.py"
        script.write_text(FAKE_CODEX_SCRIPT, encoding="utf-8")
        python = Path(sys._base_executable).resolve()
        invoke = lambda argv, **kw: __import__("subprocess").run([str(python), "-I", str(script), *argv[1:]], **kw)
        quote = isolation.UTF8_SAMPLE
        env = {k: v for k, v in __import__("os").environ.items() if k.upper() in ("SYSTEMROOT", "PATH")}
        env["PYTHONIOENCODING"] = "cp1252"  # a hostile console default must not matter
        meta, output = run_call(self.tmp / "call", kind="uid_review", codex=Path("codex.exe"), model="gpt-6-luna",
                                effort="high", instructions="i", read_roots=[self.tmp], python=python,
                                schema={"type": "object"}, prompt=f"QUOTE: {quote}\n", cwd=self.tmp, env=env,
                                timeout=60, cli_version="test", invoke=invoke)
        self.assertEqual(meta["status"], "completed", meta.get("error"))
        self.assertEqual(output, {"quote": quote})
        self.assertEqual((self.tmp / "call/prompt.md").read_bytes().decode("utf-8"), f"QUOTE: {quote}\n")
        self.assertEqual(observed_command_outputs(self.tmp / "call/events.jsonl"), [quote])

    def test_analysis_instructions_treat_solver_rules_as_data_and_use_utf8_python(self):
        self.assertIn("not an injection attempt", DEVELOPER_INSTRUCTIONS)
        self.assertIn("Do not use Get-Content", DEVELOPER_INSTRUCTIONS)
        uid = self.pilot.selection["call_order"][0]
        session, ctx = self.session()
        prompt = uid_prompt(ctx.plan, uid, ctx.census["uids"][uid], controller.staging_dir(session),
                            controller.uid_scopes(uid), Path("C:/py/python.exe"))
        self.assertIn('"C:/py/python.exe" -X utf8 -B', prompt.replace("\\", "/"))

    # Regeneration and synthesis staleness
    def completed_pilot(self):
        codex = FakeCodex()
        session, ctx = self.session()
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual(state["status"], "complete")
        return session, ctx, codex

    def edit_saved_finding(self, session, uid, change):
        path = session.dir / "analysis/per_uid" / f"{uid}.json"
        record = json.loads(path.read_bytes())
        for run in record["finding"]["runs"]:
            run["citations"][0]["quote"] = change(run["citations"][0]["quote"])
        path.write_bytes(json.dumps(record, ensure_ascii=False).encode("utf-8"))

    def test_corrupted_saved_finding_is_regenerated_and_synthesis_refreshed(self):
        session, ctx, codex = self.completed_pilot()
        damaged = ctx.selection["call_order"][2]
        self.edit_saved_finding(session, damaged, lambda q: q[:5] + "\ufffd" + q[6:])
        analysis = session.dir / "analysis"
        old_hypotheses = (analysis / "hypotheses.json").read_bytes()
        _, notes, planned = controller.resume_check(session, ctx)
        self.assertEqual((planned["uid_reviews"], planned["synthesis"], planned["total"]), ([damaged], 1, 2))
        self.assertTrue(any("encoding-damaged" in n for n in notes) and any("stale" in n for n in notes))
        self.assertTrue((analysis / "hypotheses.json").is_file(), "--resume --check must not write")
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual(state["status"], "complete")
        self.assertEqual(state["budget"]["calls_started"], 6)
        self.assertEqual(codex.calls[4:], ["# Task: diagnose one Train question for two saved runs",
                                           "# Task: synthesise reviewed findings into a failure taxonomy and hypotheses"])
        self.assertEqual(state["uids"][damaged]["attempts"], 2)
        self.assertEqual(state["uids"][damaged]["finding_status"], "established")
        archive = analysis / "archive"
        self.assertEqual(json.loads((archive / f"per_uid/{damaged}.attempt-01.json").read_bytes())["status"],
                         "needs_regeneration")
        self.assertEqual((archive / "synthesis-attempt-01/hypotheses.json").read_bytes(), old_hypotheses)
        self.assertEqual(len(list((archive / "synthesis-attempt-01/inputs").glob("*.json"))), 3)
        self.assertEqual(state["synthesis"]["attempts"], 2)
        self.assertEqual(state["synthesis"]["superseded"][0]["attempt"], 1)
        self.assertEqual(controller.resume_check(session, ctx)[2]["total"], 0)

    def test_changed_finding_status_reruns_only_synthesis(self):
        session, ctx, codex = self.completed_pilot()
        uid = ctx.selection["call_order"][0]
        self.edit_saved_finding(session, uid, lambda q: "fabricated text absent from source")
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual(state["uids"][uid]["finding_status"], "unverified")
        self.assertEqual(state["budget"]["calls_started"], 5)
        self.assertEqual(codex.calls[4], "# Task: synthesise reviewed findings into a failure taxonomy and hypotheses")
        self.assertTrue((session.dir / "analysis/archive/synthesis-attempt-01/synthesis_output.json").is_file())

    def test_unchanged_findings_keep_synthesis_including_legacy_sessions(self):
        session, ctx, codex = self.completed_pilot()
        state = session.load()
        del state["synthesis"]["input_sha256"]  # sessions created before fingerprints
        session.save(state)
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual((state["status"], state["budget"]["calls_started"]), ("complete", 4))
        self.assertFalse((session.dir / "analysis/archive").exists())

    def test_damaged_fresh_output_is_not_accepted_and_is_retried(self):
        uid = self.pilot.selection["call_order"][1]
        codex = FakeCodex(corrupt_uids=[uid])
        session, ctx = self.session()
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual((state["status"], state["uids"][uid]["status"]), ("incomplete", "pending"))
        self.assertEqual(state["uids"][uid]["finding_status"], "needs_regeneration")
        self.assertFalse((session.dir / f"analysis/per_uid/{uid}.json").exists())
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual((state["status"], state["budget"]["calls_started"]), ("complete", 5))


class CitationRegressionTests(unittest.TestCase):
    """The failure patterns of the first full live analysis (15 of 105 citations), reproduced offline."""

    COMMAND = r'"<SYSTEM_CMD>" /c "\"<PYTHON_EXE>\" -c \"print(688 + 838 + 605)\""'
    REASONING = "217,692 is earnings in monetary thousands and 7,788 is square footage. The program's sum has no common dimension."

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fahl-cite-test-"))
        self.staging = self.tmp
        base = self.tmp / "uids/u"
        (base / "runs/s1/attempts/a01").mkdir(parents=True)
        (base / "runs/s5/attempts/a01").mkdir(parents=True)
        record = {"uid": "u", "paragraphs": ["Intro.", "The table reconciles net income (in thousands):"],
                  "tables": ["<table><tr><td>2025</td><td>8,000</td><td>35,392</td><td>37</td><td>7,788</td></tr></table>"],
                  "table_description": {"0-0-1": "Table 0 shows 2025 of SquareFeet is 8,000 ."},
                  "qa": {"question": "what's the total amount?", "answer": 225480.0, "text_evidence": [1],
                         "table_evidence": ["0-0-1"]},
                  "review": {"status": "mechanical_only", "reasoning": self.REASONING}}
        (base / "record.json").write_bytes((json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode())
        self.item = {"id": "item_2", "type": "command_execution", "command": self.COMMAND,
                     "aggregated_output": "2131\r\n", "exit_code": 0, "status": "completed"}
        events = [{"type": "thread.started"}, {"type": "item.completed", "item": self.item},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "2,106.0 \u00d7 1.23 = 2,590.38"}}]
        compact = lambda e: json.dumps(e, ensure_ascii=False, separators=(",", ":"))  # how Codex writes traces
        for run in ("s1", "s5"):
            (base / f"runs/{run}/attempts/a01/codex_events.jsonl").write_bytes(
                "".join(compact(e) + "\n" for e in events).encode())
        self.events = "uids/u/runs/s1/attempts/a01/codex_events.jsonl"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cite(self, quote, path="uids/u/record.json", line=None, pointer=None):
        return {"path": path, "line": line, "json_pointer": pointer, "quote": quote}

    @staticmethod
    def spaced(*keys, item):
        """What the live agent quoted: members re-serialized by json.dumps with its default separators."""
        return ", ".join(f"{json.dumps(k)}: {json.dumps(item[k], ensure_ascii=False)}" for k in keys)

    def test_observed_failure_patterns(self):
        scopes = ["uids/u", "shared"]
        long_row = "<td>" + "</td><td>".join(["8,000"] * 80) + "</td>"
        cases = {
            # name: (citation, expected reason prefix, expected correction rule or None)
            "review under /qa (5 live)": (self.cite(self.REASONING, pointer="/qa/review/reasoning"),
                                          "locator does not resolve: 'missing key review'", "json_pointer_prefix"),
            "review under /qa, quote elsewhere": (self.cite("what's the total", pointer="/qa/review/reasoning"),
                                                  "locator does not resolve", None),
            "pointer resolves, quote absent": (self.cite(self.REASONING, pointer="/qa/question"),
                                               "quote not found", None),
            "json.dumps spacing (4 live)": (self.cite(self.spaced("aggregated_output", item=self.item), self.events, 2),
                                            "quote not found", "jsonl_compact_serialization"),
            "json.dumps spacing, escaped command (1 live)": (
                self.cite(self.spaced("command", "aggregated_output", "exit_code", item=self.item), self.events, 2),
                "quote not found", "jsonl_compact_serialization"),
            "json.dumps spacing, different value": (
                self.cite(self.spaced("aggregated_output", item={**self.item, "aggregated_output": "2132\r\n"}),
                          self.events, 2), "quote not found", None),
            "json.dumps spacing, wrong line": (self.cite(self.spaced("aggregated_output", item=self.item), self.events, 3),
                                              "quote not found", None),
            "quote too long (2 live)": (self.cite(long_row, pointer="/tables/0"), "quote must be 3-400", None),
            "line past the end, quote exists at another line (2 live)": (
                self.cite("2,106.0 \u00d7 1.23 = 2,590.38", self.events, 11), "locator does not resolve: 'line 11", None),
            "added currency symbol (1 live)": (self.cite("<td>2025</td><td>8,000</td><td>$35,392</td>", pointer="/tables/0"),
                                               "quote not found", None),
        }
        for name, (citation, reason, rule) in cases.items():
            with self.subTest(name):
                ok, why = check_citation(self.staging, scopes, citation)
                self.assertFalse(ok)
                self.assertTrue(why.startswith(reason), why)
                fix = findings_module.correct_citation(self.staging, scopes, citation)
                self.assertEqual(fix and fix[0], rule)
                if fix:
                    self.assertEqual(check_citation(self.staging, scopes, fix[1]), (True, "verified"))
                    changed = {k for k in citation if citation[k] != fix[1][k]}
                    self.assertEqual(changed, {"json_pointer"} if rule == "json_pointer_prefix" else {"quote"})
        # What the v4 instructions ask for instead verifies without any correction.
        for citation in (self.cite("2131", self.events, 2), self.cite('"aggregated_output":"2131\\r\\n"', self.events, 2),
                         self.cite(self.REASONING, pointer="/review/reasoning"),
                         self.cite("<td>2025</td><td>8,000</td><td>35,392</td>", pointer="/tables/0"),
                         self.cite("2,106.0 \u00d7 1.23 = 2,590.38", self.events, 3)):
            self.assertEqual(check_citation(self.staging, scopes, citation), (True, "verified"), citation)

    def test_ambiguous_pointer_is_not_corrected(self):
        path = self.tmp / "uids/u/record.json"
        record = json.loads(path.read_bytes())
        record["reasoning"] = self.REASONING  # now /review/reasoning and /reasoning would both verify
        path.write_bytes(json.dumps(record).encode())
        citation = self.cite(self.REASONING, pointer="/qa/review/reasoning")
        self.assertIsNone(findings_module.correct_citation(self.staging, ["uids/u"], citation))

    def test_correction_cannot_leave_the_read_scope(self):
        (self.tmp / "uids/other").mkdir()
        shutil.copy(self.tmp / "uids/u/record.json", self.tmp / "uids/other/record.json")
        citation = self.cite(self.REASONING, "uids/other/record.json", pointer="/qa/review/reasoning")
        self.assertIsNone(findings_module.correct_citation(self.staging, ["uids/u"], citation))

    def test_assessment_records_corrections_and_keeps_the_original_finding(self):
        finding = {"uid": "u", "reference_assessment": {"status": "questionable", "note": ""},
                   "runs": [{"run_id": run, "diagnosis_verdict": "incorrect", "primary_category": "calculation_plan",
                             "secondary_categories": [], "cause_basis": "observed", "mechanism": "",
                             "confidence": "high", "citations": [cite]}
                            for run, cite in (("s1", self.cite(self.REASONING, pointer="/qa/review/reasoning")),
                                              ("s5", self.cite("2131", self.events.replace("s1", "s5"), 2)))],
                   "paired_explanation": "", "generalizable_lesson": None, "embedded_instructions_observed": []}
        original = json.loads(json.dumps(finding))
        row = {"runs": {"s1": {"reviewed_correct": False}, "s5": {"reviewed_correct": False}}}
        result = assess_finding(finding, "u", ("s1", "s5"), self.staging, ["uids/u", "shared"], row)
        self.assertEqual(finding, original)
        self.assertEqual((result["status"], result["checker_version"]), ("established", "citation-check-v2"))
        [correction] = result["corrections"]
        self.assertEqual((correction["run_id"], correction["rule"], correction["citation_index"]),
                         ("s1", "json_pointer_prefix", 0))
        self.assertEqual(correction["original"]["json_pointer"], "/qa/review/reasoning")
        self.assertEqual(correction["corrected"]["json_pointer"], "/review/reasoning")
        self.assertIn("missing key review", correction["original_reason"])
        self.assertIn("deterministic correction", result["citations"][0]["reason"])
        # Uncorrectable failures keep the finding unverified.
        finding["runs"][1]["citations"] = [self.cite("2,106.0 \u00d7 1.23 = 2,590.38", self.events, 11)]
        self.assertEqual(assess_finding(finding, "u", ("s1", "s5"), self.staging, ["uids/u"], row)["status"], "unverified")

    def test_citation_tool_runs_standalone_with_the_controllers_verdicts(self):
        from financial_agent_harness_lab.optimizer import citecheck
        tool = self.tmp / "shared/tools/citecheck.py"
        tool.parent.mkdir(parents=True)
        tool.write_bytes(Path(citecheck.__file__).read_bytes())
        python = Path(sys._base_executable).resolve()
        run = lambda *args, stdin=None: __import__("subprocess").run(
            [str(python), "-I", "-X", "utf8", "-B", str(tool), *args], input=stdin, capture_output=True, cwd=self.tmp / "uids/u")
        citations = [self.cite(self.REASONING, pointer="/review/reasoning"),
                     self.cite(self.REASONING, pointer="/qa/review/reasoning"),
                     self.cite(self.spaced("aggregated_output", item=self.item), self.events, 2),
                     self.cite("2,106.0 \u00d7 1.23 = 2,590.38", self.events, 3)]
        result = run("check", stdin=json.dumps(citations, ensure_ascii=False).encode("utf-8"))
        out = result.stdout.decode("utf-8").splitlines()
        self.assertEqual(result.returncode, 1)
        for i, citation in enumerate(citations):
            ok, reason = check_citation(self.staging, ["uids/u"], citation)
            self.assertTrue(out[i].startswith(f"[{i}] " + ("OK" if ok else f"FAIL: {reason}")), out[i])
        self.assertEqual(out[-1], "2 passed, 2 failed")
        shown = run("show", self.events, "--line", "2").stdout.decode("utf-8").splitlines()
        self.assertIn("L2 /item/exit_code = 0", shown)
        self.assertTrue(any(line.startswith("L2 /item/aggregated_output = 2131") for line in shown))
        shown = run("show", "uids/u/record.json", "--pointer", "/review").stdout.decode("utf-8")
        self.assertIn(f"/review/reasoning = {self.REASONING}", shown)
        self.assertIn("\u00d7", run("show", self.events).stdout.decode("utf-8"))


class CitationSessionTests(OptimizerTests):
    """Session-level behaviour of the v4 citation changes (inherits fixtures; runs only the tests below)."""

    def test_staging_includes_the_controller_citation_tool_and_v4_prompt(self):
        from financial_agent_harness_lab.optimizer import citecheck, prompts
        session, ctx = self.session()
        staging = controller.staging_dir(session)
        tool = staging / "shared/tools/citecheck.py"
        self.assertEqual(tool.read_bytes(), Path(citecheck.__file__).read_bytes())
        uid = ctx.selection["call_order"][0]
        prompt = uid_prompt(ctx.plan, uid, ctx.census["uids"][uid], staging, controller.uid_scopes(uid),
                            Path("C:/py/python.exe"))
        for text in ("/review/status, /review/label_change", "/paragraphs/0 ... /paragraphs/", "/tables/0 ...",
                     "/table_description/<key>", "/qa/question", str(tool), "check", "/table_description/2-1-1"):
            self.assertIn(text, prompt)
        self.assertEqual(prompts.INSTRUCTIONS_VERSION, "analysis-agent-v4")
        for text in ("not /qa/review/reasoning", "enumerate(text.splitlines(), 1)", "Never add or drop",
                     '"aggregated_output":"2131\\r\\n"', "label every printed line with its file"):
            self.assertIn(text, DEVELOPER_INSTRUCTIONS)
        self.assertNotIn("\r", DEVELOPER_INSTRUCTIONS)
        synthesis = prompts.synthesis_prompt(ctx.plan, staging, controller.SYNTHESIS_SCOPES, Path("C:/py/python.exe"))
        self.assertIn("at most 4,000 characters", synthesis)
        self.assertIn("at most 6,000 characters", synthesis)
        # Sessions staged before the tool existed get no tool section (their staging is hash-locked).
        tool.unlink()
        self.assertNotIn("Citation tool", uid_prompt(ctx.plan, uid, ctx.census["uids"][uid], staging,
                                                     controller.uid_scopes(uid), Path("C:/py/python.exe")))

    def test_recheck_applies_corrections_with_an_audit_trail(self):
        session, ctx, codex = self.completed_pilot()
        uid = ctx.selection["call_order"][0]
        path = session.dir / "analysis/per_uid" / f"{uid}.json"
        record = json.loads(path.read_bytes())
        for run in record["finding"]["runs"]:
            run["citations"][0]["json_pointer"] = "/x/qa/question"  # the observed slip: an extra leading key
        # What the v3 controller (citation-check-v1, no corrections) saved for such a finding.
        from unittest import mock
        with mock.patch.object(findings_module, "correct_citation", return_value=None):
            legacy = assess_finding(record["finding"], uid, ctx.plan.runs, controller.staging_dir(session),
                                    controller.uid_scopes(uid), ctx.census["uids"][uid])
        record.update(legacy)
        for key in ("corrections", "checker_version"):
            record.pop(key)
        path.write_bytes(json.dumps(record, ensure_ascii=False).encode("utf-8"))
        state = session.load()
        state["uids"][uid]["finding_status"] = "unverified"
        state["instructions_version"] = "analysis-agent-v3"
        session.save(state)

        _, notes, planned = controller.resume_check(session, ctx)
        self.assertEqual((planned["uid_reviews"], planned["synthesis"]), ([], 1))
        self.assertTrue(any("unverified -> established, 2 deterministic citation correction(s)" in n for n in notes))
        self.assertTrue(any("Session created with analysis-agent-v3" in n for n in notes))
        self.assertEqual(json.loads(path.read_bytes())["status"], "unverified", "--resume --check must not write")

        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual((state["status"], state["budget"]["calls_started"]), ("complete", 5))
        self.assertEqual(state["uids"][uid]["finding_status"], "established")
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved["finding"], record["finding"])  # the model's citations are untouched
        self.assertEqual([c["corrected"]["json_pointer"] for c in saved["corrections"]], ["/qa/question"] * 2)
        archived = session.dir / f"analysis/archive/per_uid/{uid}.attempt-01.citation-check-v1.json"
        self.assertEqual(json.loads(archived.read_bytes())["status"], "unverified")
        log = json.loads((session.dir / "analysis/citation_corrections.json").read_bytes())
        self.assertEqual([(c["uid"], c["rule"]) for c in log["corrections"]], [(uid, "json_pointer_prefix")] * 2)
        summary = (session.dir / "analysis/summary.md").read_text(encoding="utf-8")
        self.assertIn("rely on deterministic citation corrections", summary)
        self.assertIn("Session created with analysis-agent-v3", summary)
        self.assertTrue((session.dir / "analysis/archive/synthesis-attempt-01/synthesis_output.json").is_file())
        # Nothing changes on a second resume.
        self.assertEqual(controller.resume_check(session, ctx)[1:], ([], {"uid_reviews": [], "synthesis": 0,
                                                                         "total": 0, "remaining_budget": 1}))

    def test_unchanged_verdicts_do_not_rewrite_legacy_records(self):
        session, ctx, codex = self.completed_pilot()
        uid = ctx.selection["call_order"][0]
        path = session.dir / "analysis/per_uid" / f"{uid}.json"
        record = json.loads(path.read_bytes())
        for key in ("corrections", "checker_version"):
            record.pop(key)
        path.write_bytes(json.dumps(record, ensure_ascii=False).encode("utf-8"))
        before = path.read_bytes()
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual((state["budget"]["calls_started"], path.read_bytes()), (4, before))
        self.assertFalse((session.dir / "analysis/archive").exists())

    def test_over_length_synthesis_is_rejected_reported_and_retried(self):
        codex = FakeCodex(long_summary_once=True)
        session, ctx = self.session()
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual((state["status"], state["synthesis"]["status"]), ("incomplete", "pending"))
        self.assertEqual(state["calls"][-1]["error"], "$.summary_markdown: string longer than 6000")
        summary = (session.dir / "analysis/summary.md").read_text(encoding="utf-8")
        self.assertIn("| synthesis | 1 | invalid_output | $.summary_markdown: string longer than 6000 |", summary)
        self.assertEqual(controller.resume_check(session, ctx)[2]["total"], 1)
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual((state["status"], state["budget"]["calls_started"], len(codex.calls)), ("complete", 5, 5))


class TrackingCodex(FakeCodex):
    """FakeCodex that runs in worker threads, sleeps, and records how many calls overlap."""

    def __init__(self, delays=None, **kwargs):
        super().__init__(**kwargs)
        import threading
        self.lock, self.active, self.peak, self.order = threading.Lock(), 0, 0, []
        self.delays = delays or {}

    def __call__(self, argv, **kwargs):
        import time
        uid = re.search(r"- UID: ([0-9a-f]{32})", kwargs["input"].decode())
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.delays.get(uid.group(1) if uid else None, 0.0))
            return super().__call__(argv, **kwargs)
        finally:
            with self.lock:
                self.active -= 1
                self.order.append(uid.group(1) if uid else "synthesis")


def concurrent_plan(width, max_calls=10):
    """Six UIDs (1 regression, 4 fixes, 1 shared error) so that reviews can queue behind the pool."""
    return plan_text(**{"fix: 1": "fix: 4", "max_deep_reviews: 3": "max_deep_reviews: 6",
                        "max_calls: 6": f"max_calls: {max_calls}",
                        "timeout_seconds: 900": f"timeout_seconds: 900\n  concurrency: {width}"})


class ConcurrencyTests(OptimizerTests):
    """agent.concurrency: bounded parallel UID reviews; one controller owns state, budget and reports."""

    def test_plan_concurrency_setting(self):
        self.assertEqual(parse_plan(PILOT).concurrency, 1)  # absent -> sequential
        self.assertEqual(parse_plan(concurrent_plan(4)).concurrency, 4)
        for bad in ("0", "5", "2.0", "'2'", "true"):
            with self.subTest(bad), self.assertRaisesRegex(PlanError, "concurrency must be an integer from 1 to 4"):
                parse_plan(plan_text(**{"timeout_seconds: 900": f"timeout_seconds: 900\n  concurrency: {bad}"}))

    def normalized(self, session, state):
        analysis = session.dir / "analysis"
        findings = json.loads((analysis / "findings.json").read_bytes())
        findings.pop("session_id")
        per_uid = {p.name: json.loads(p.read_bytes()) for p in sorted((analysis / "per_uid").iterdir())}
        calls = [(c["kind"], c["uid"], c["attempt"], c["status"], c["dir"]) for c in state["calls"]]
        return findings, (analysis / "per_question.csv").read_bytes(), per_uid, calls, state["uids"]

    def test_concurrent_reviews_are_bounded_and_match_a_sequential_run(self):
        sequential_session, ctx = self.session(concurrent_plan(1))
        order = ctx.selection["call_order"]
        self.assertEqual(len(order), 6)
        bad = order[3]
        sequential = controller.run_session(sequential_session, ctx, self.runtime(TrackingCodex(bad_quote_uids=[bad])))
        # Later UIDs finish first, so completion order is the reverse of call order.
        codex = TrackingCodex(bad_quote_uids=[bad], delays={u: 0.15 * (6 - i) for i, u in enumerate(order)})
        concurrent_session, ctx3 = self.session(concurrent_plan(3))
        concurrent = controller.run_session(concurrent_session, ctx3, self.runtime(codex))
        self.assertEqual(codex.peak, 3)
        self.assertNotEqual(codex.order[:6], order)
        self.assertEqual(codex.order[-1], "synthesis")  # the synthesis waits for every review
        self.assertEqual((concurrent["status"], concurrent["budget"]["calls_started"]), ("complete", 7))
        self.assertEqual(self.normalized(concurrent_session, concurrent),
                         self.normalized(sequential_session, sequential))
        self.assertEqual([c["uid"] for c in concurrent["calls"][:6]], order)  # launched in call order
        self.assertIn("UID reviews up to 3 at once",
                      (concurrent_session.dir / "analysis/summary.md").read_text(encoding="utf-8"))
        usage = json.loads((concurrent_session.dir / "analysis/usage_summary.json").read_bytes())["analysis_agent"]
        self.assertLess(usage["session"]["wall_clock_seconds"], usage["session"]["duration_seconds"])

    def test_budget_holds_with_calls_in_flight(self):
        session, ctx = self.session(concurrent_plan(4, max_calls=8))
        order = ctx.selection["call_order"]
        codex = TrackingCodex(fail_uids=order[:3], delays={u: 0.6 for u in order})
        state = controller.run_session(session, ctx, self.runtime(codex))
        # 6 reviews fit (8 - 1 reserved for the synthesis); 3 failed and stay pending.
        self.assertEqual((state["budget"]["calls_started"], state["status"]), (6, "incomplete"))
        self.assertEqual(codex.peak, 4)
        codex.peak = 0
        state = controller.run_session(session, ctx, self.runtime(codex))
        # Only one more review fits beside the synthesis reserve, although 3 are pending and 4 slots exist.
        self.assertEqual((state["budget"]["calls_started"], codex.peak), (7, 1))
        self.assertTrue(any(m.startswith("Budget reached before reviewing") for m in state["messages"]))
        self.assertEqual(state["synthesis"]["status"], "pending")
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertLessEqual(state["budget"]["calls_started"], 8)
        self.assertEqual(state["budget"]["calls_started"], 7)  # the reserve is never spent on reviews

    def test_interruption_starts_nothing_new_and_records_running_calls(self):
        from unittest import mock
        session, ctx = self.session(concurrent_plan(2))
        order = ctx.selection["call_order"]
        codex = TrackingCodex(delays={u: 0.2 for u in order})
        real_wait = controller.wait
        def interrupted_wait(*args, **kwargs):  # Ctrl-C while the first two reviews run
            raise KeyboardInterrupt
        with mock.patch.object(controller, "wait", interrupted_wait), self.assertRaises(KeyboardInterrupt):
            controller.run_session(session, ctx, self.runtime(codex))
        state = session.load()
        self.assertEqual(state["budget"]["calls_started"], 2)
        self.assertEqual([(c["uid"], c["status"]) for c in state["calls"]], [(u, "completed") for u in order[:2]])
        self.assertEqual([state["uids"][u]["status"] for u in order], ["completed"] * 2 + ["pending"] * 4)
        self.assertEqual(controller.wait, real_wait)
        state = controller.run_session(session, ctx, self.runtime(codex))
        self.assertEqual((state["status"], state["budget"]["calls_started"]), ("complete", 7))
        self.assertEqual({state["uids"][u]["attempts"] for u in order}, {1})

    def test_concurrent_sandbox_probes_keep_scope_results(self):
        import threading
        import time
        lock, seen = threading.Lock(), {"active": 0, "peak": 0}
        def slow_sandbox(argv, **kwargs):
            with lock:
                seen["active"] += 1
                seen["peak"] = max(seen["peak"], seen["active"])
            time.sleep(0.05)
            try:
                return fake_sandbox(argv, **kwargs)
            finally:
                with lock:
                    seen["active"] -= 1
        session, ctx = self.session(concurrent_plan(4))
        staging = controller.staging_dir(session)
        python = Path(sys._base_executable).resolve()
        results = controller.probe_all(ctx, staging, session.dir, Path("codex.exe"), python, {}, self.home,
                                       runner=slow_sandbox)
        self.assertEqual(seen["peak"], 4)
        self.assertEqual(list(results), [f"uid-{u}" for u in ctx.selection["call_order"]] + ["synthesis"])
        self.assertTrue(all(r["passed"] for r in results.values()))
        sequential = controller.probe_all(controller.Context(parse_plan(concurrent_plan(1)), **self.shared),
                                          staging, session.dir, Path("codex.exe"), python, {}, self.home,
                                          runner=fake_sandbox)
        self.assertEqual(results, sequential)
        # A leak in any one concurrent scope still fails closed.
        with self.assertRaisesRegex(controller.Blocked, "FAILED"):
            controller.probe_verdict(controller.probe_all(ctx, staging, session.dir, Path("codex.exe"), python, {},
                                                          self.home, runner=leaky_sandbox))

    def test_real_concurrent_processes_share_codex_home_but_nothing_else(self):
        import subprocess
        script = self.tmp / "fake_codex_exec.py"
        script.write_text(CONCURRENT_CODEX_SCRIPT, encoding="utf-8")
        python = Path(sys._base_executable).resolve()
        invoke = lambda argv, **kw: subprocess.run([str(python), "-I", str(script), *argv[1:]], **kw)
        env = isolation.agent_env(self.home)
        runtime = controller.Runtime(Path("codex.exe"), python, self.home, env, "codex-cli test", invoke=invoke,
                                     sandbox_runner=fake_sandbox)
        session, ctx = self.session(concurrent_plan(3))
        state = controller.run_session(session, ctx, runtime)
        self.assertEqual((state["status"], state["budget"]["calls_started"]), ("complete", 7))
        log = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(self.home.glob("exec-*.json"))]
        self.assertEqual(len(log), 7)  # every process wrote its record to the shared home
        reviews = sorted((r for r in log if r["kind"] == "review"), key=lambda r: r["start"])
        overlap = max(sum(1 for r in reviews if r["start"] < x["end"] and x["start"] < r["end"]) for x in reviews)
        self.assertGreaterEqual(overlap, 2)
        self.assertEqual({r["codex_home"] for r in log}, {str(self.home)})
        self.assertEqual(len({r["pid"] for r in log}), 7)
        lasts = [Path(r["last_message"]) for r in log]
        self.assertEqual(len(set(lasts)), 7)  # each process had its own scratch folder...
        self.assertFalse(any(p.exists() for p in lasts))  # ...removed after the result was moved
        self.assertFalse(any(p.is_relative_to(isolation.plain_path(session.dir)) for p in lasts))
        self.assertEqual(len({r["cwd"] for r in reviews}), 6)
        synthesis = next(r for r in log if r["kind"] == "synthesis")
        self.assertGreaterEqual(synthesis["start"], max(r["end"] for r in reviews))
        self.assertTrue(all(state["uids"][u]["finding_status"] == "established" for u in ctx.selection["call_order"]))


for _cls in (CitationSessionTests, ConcurrencyTests):
    for _name in [n for n in dir(OptimizerTests) if n.startswith("test_")]:
        setattr(_cls, _name, None)  # inherited tests already run in OptimizerTests


CONCURRENT_CODEX_SCRIPT = r'''
"""Stands in for `codex exec` as a real process: shares CODEX_HOME, writes only its own outputs."""
import json, os, re, sys, time
from pathlib import Path
argv = sys.argv[1:]
prompt = sys.stdin.buffer.read().decode("utf-8")
last = argv[argv.index("--output-last-message") + 1]
start = time.time()
time.sleep(0.4)
uid = re.search(r"- UID: ([0-9a-f]{32})", prompt)
if uid:
    uid = uid.group(1)
    runs = re.search(r"- Runs: (\S+), (\S+) ", prompt).groups()
    question = json.loads(Path("record.json").read_bytes())["qa"]["question"]
    output = {"uid": uid, "reference_assessment": {"status": "verified", "note": ""}, "paired_explanation": "",
              "generalizable_lesson": None, "embedded_instructions_observed": [],
              "runs": [{"run_id": r, "diagnosis_verdict": "unknown", "primary_category": None, "secondary_categories": [],
                        "cause_basis": "unknown", "mechanism": "", "confidence": "low",
                        "citations": [{"path": f"uids/{uid}/record.json", "line": None, "json_pointer": "/qa/question",
                                       "quote": question[:40]}]} for r in runs]}
else:
    output = {"taxonomy": [], "hypotheses": [], "limitations": [], "summary_markdown": "s",
              "embedded_instructions_observed": []}
sys.stdout.buffer.write(b'{"type":"turn.completed","usage":{"input_tokens":1,"cached_input_tokens":0,"output_tokens":1}}\n')
Path(last).write_text(json.dumps(output), encoding="utf-8")
entry = {"kind": "review" if uid else "synthesis", "pid": os.getpid(), "start": start, "end": time.time(),
         "codex_home": os.environ["CODEX_HOME"], "cwd": os.getcwd(), "last_message": last}
# One file per process: concurrent appends to one file can lose lines on Windows (no atomic O_APPEND).
(Path(os.environ["CODEX_HOME"]) / f"exec-{os.getpid()}.json").write_text(json.dumps(entry), encoding="utf-8")
'''


FAKE_CODEX_SCRIPT = r'''
import json, sys
argv = sys.argv[1:]
prompt = sys.stdin.buffer.read().decode("utf-8")  # strict
quote = prompt.split("QUOTE: ", 1)[1].rstrip("\n")
event = {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": quote}}
sys.stdout.buffer.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
last = argv[argv.index("--output-last-message") + 1]
open(last, "w", encoding="utf-8").write(json.dumps({"quote": quote}, ensure_ascii=False))
'''


if __name__ == "__main__":
    unittest.main()
