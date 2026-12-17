"""Offline tests for strategy intentions, plan intention/memory switches, experiment history and semantic
memory. No model calls."""
import copy
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from score import load_dataset
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures
from financial_agent_harness_lab.optimizer import campaign as camp
from financial_agent_harness_lab.optimizer import history as hist, memory, strategies
from financial_agent_harness_lab.optimizer.plan import PlanError, parse_plan

PLAN = fixtures.pairwise_plan()
SESSION = "01_pairwise_error_analysis-20261208t222000z-5babdb"
UID_A = "a" * 32
UID_B = "b" * 32
UID_UNVERIFIED = "c" * 32
VALIDATION_UID = "d" * 32
RUN, OTHER_RUN = fixtures.BASE, fixtures.CANDIDATE_RUN


def with_header(lines):
    text = PLAN.decode("utf-8").replace("\r\n", "\n")
    return text.replace("split: train\n", "split: train\n" + "".join(f"{l}\n" for l in lines), 1).encode("utf-8")


class StrategyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.campaign = camp.init_campaign("t1", "default", description="test", campaigns_dir=cls.tmp,
                                          **fixtures.SOLVER, **fixtures.AGENTS)
        first = fixtures.add_candidate(cls.campaign, "One", "FAKE-ONE")
        fixtures.add_candidate(cls.campaign, "Better", "FAKE-BETTER", parent=first)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_default_registry_is_the_seed_baseline(self):
        data = strategies.load()
        self.assertEqual([e["strategy"] for e in data["strategies"]], ["S1"])
        self.assertIsNone(data["incumbent"]["run"])

    def test_registry_matches_harnesses_and_prompt_files(self):
        data = strategies.load(self.campaign.solver_dir)
        self.assertEqual([e["strategy"] for e in data["strategies"]], ["S1", "C1", "C2"])
        self.assertEqual(strategies.lineage(data, "C2"), ["C2", "C1", "S1"])

    def test_invalid_registries_are_rejected(self):
        solver = self.campaign.solver_dir
        base = json.loads((solver / "strategies.json").read_text(encoding="utf-8"))
        cases = []
        bad = copy.deepcopy(base); bad["strategies"][2]["prompt_sha256"] = "0" * 64; cases.append(bad)
        bad = copy.deepcopy(base); bad["strategies"][1]["based_on"] = "C9"; cases.append(bad)
        bad = copy.deepcopy(base); bad["strategies"][0]["based_on"] = "C1"; cases.append(bad)  # cycle S1<->C1
        bad = copy.deepcopy(base); bad["strategies"][2]["based_on"] = None; cases.append(bad)  # needs 'unknown'
        bad = copy.deepcopy(base); bad["strategies"][1]["objective"] = "x" * 301; cases.append(bad)
        bad = copy.deepcopy(base); del bad["strategies"][2]; cases.append(bad)
        bad = copy.deepcopy(base); del bad["incumbent"]["run"]; cases.append(bad)
        for case in cases:
            self.assertTrue(strategies.validate(case, solver), case)
        self.assertEqual(strategies.validate(base, solver), [])


class PlanIntentionTests(unittest.TestCase):
    def test_existing_plan_is_unchanged_and_defaults_apply(self):
        plan = parse_plan(PLAN)
        self.assertEqual((plan.objective, plan.approach, plan.memory_read, plan.memory_write), (None, None, True, True))

    def test_objective_approach_and_memory_switches(self):
        plan = parse_plan(with_header(["objective: Find new improvements to C1.", "approach: Targeted review.",
                                       "memory:", "  read: true", "  write: false"]))
        self.assertEqual((plan.objective, plan.approach, plan.memory_read, plan.memory_write),
                         ("Find new improvements to C1.", "Targeted review.", True, False))
        plan = parse_plan(with_header(["memory:", "  read: false", "  write: false"]))
        self.assertEqual((plan.memory_read, plan.memory_write), (False, False))

    def test_invalid_intention_or_switches_are_rejected(self):
        for lines in (["memory:", "  read: false", "  write: true"], ["memory:", "  read: yes please"],
                      ["memory:", "  delete: true"], ["memory: true"], ["objective: " + "x" * 301],
                      ["objective: ''"]):
            with self.assertRaises(PlanError, msg=lines):
                parse_plan(with_header(lines))


class ExperimentHistoryTests(unittest.TestCase):
    def test_plans_and_sessions_are_listed_with_intentions(self):
        with tempfile.TemporaryDirectory() as d:
            plans, sessions = Path(d) / "plans", Path(d) / "sessions"
            plans.mkdir()
            (plans / "01.md").write_bytes(PLAN)
            (plans / "02.md").write_bytes(with_header(["objective: Targeted C1 analysis."]))
            (plans / "bad.md").write_text("not a plan", encoding="utf-8")
            folder = sessions / "s1"
            (folder / "analysis").mkdir(parents=True)
            sha = hist.hashlib.sha256(PLAN).hexdigest()
            (folder / "state.json").write_text(json.dumps({"session_id": "s1", "experiment_id": "x",
                                                           "plan_sha256": sha, "status": "complete"}))
            (folder / "analysis" / "findings.json").write_text(json.dumps(
                {"split": "train", "established": [UID_A, UID_B], "unverified": [UID_UNVERIFIED]}))
            data = hist.experiment_history(plans, sessions)
            self.assertEqual([p["file"] for p in data["plans"]], ["01.md", "02.md", "bad.md"])
            self.assertEqual(data["plans"][1]["objective"], "Targeted C1 analysis.")
            self.assertIn("error", data["plans"][2])
            self.assertEqual(data["sessions"][0]["plan_file"], "01.md")
            self.assertEqual((data["sessions"][0]["established"], data["sessions"][0]["unverified"]), (2, 1))
            self.assertIn("| `s1` | 01.md | complete | 2/1 |", "\n".join(hist.experiments_markdown(data)))
            self.assertEqual(hist.experiment_history(plans, None)["sessions"], [])


def lesson(**changes):
    value = {"kind": "observation", "text": "C1 misses this question.", "support": "One run.",
             "scope": {"strategies": ["C1"], "models": ["gpt-6-luna"], "efforts": ["high"]},
             "evidence": [{"run": RUN, "uid": UID_A}]}
    value.update(changes)
    return value


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.dir = self.tmp / "memory"
        sessions = self.tmp / "sessions"
        (sessions / "sess-1" / "analysis").mkdir(parents=True)
        (sessions / "sess-1" / "analysis" / "findings.json").write_text(json.dumps(
            {"split": "train", "established": [UID_A], "unverified": [UID_UNVERIFIED]}))
        self.ctx = memory.Context([RUN, OTHER_RUN], [UID_A, UID_B, UID_UNVERIFIED],
                                  ["S1", "C1", "C2"], ["gpt-6-luna", "gpt-6-sol"], ["low", "high"], sessions)
        self.origin = {"session": "sess-2", "split": "train", "actor": "synthesis", "instructions_version": "v1"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def apply(self, *proposals, write=True):
        return memory.apply(self.dir, list(proposals), self.ctx, self.origin, write=write)

    def test_add_revise_retire_skip_are_applied_and_logged(self):
        added = self.apply({"op": "add", "reason": "new", "lesson": lesson()})[0]
        self.assertEqual((added["status"], added["id"], added["new"]["version"]), ("applied", "L001", 1))
        self.assertEqual(added["new"]["origin"]["session"], "sess-2")
        finding = {"session": "sess-1", "finding": UID_A, "status": "established"}
        revised = self.apply({"op": "revise", "id": "L001", "base_version": 1, "reason": "finding",
                              "lesson": lesson(kind="diagnosis", evidence=[finding])})[0]
        self.assertEqual((revised["status"], revised["new"]["version"]), ("applied", 2))
        self.assertEqual(revised["previous"]["text"], "C1 misses this question.")
        self.apply({"op": "add", "reason": "second", "lesson": lesson(text="Another.")})
        retired = self.apply({"op": "retire", "id": "L001", "base_version": 2, "reason": "superseded"})[0]
        self.assertEqual((retired["status"], retired["previous"]["version"], retired["new"]), ("applied", 2, None))
        skipped = self.apply({"op": "skip", "reason": "nothing new"})[0]
        self.assertEqual(skipped["status"], "applied")
        data, _ = memory.read(self.dir)
        self.assertEqual([x["id"] for x in data["lessons"]], ["L002"])
        log = memory.changes(self.dir)
        self.assertEqual([e["op"] for e in log], ["add", "revise", "add", "retire", "skip"])
        self.assertEqual(log[3]["previous"]["kind"], "diagnosis")  # retired content kept in the log
        self.assertEqual(memory.check(self.dir, self.ctx)["errors"], [])
        third = self.apply({"op": "add", "reason": "third", "lesson": lesson(text="Third.")})[0]
        self.assertEqual(third["id"], "L003")  # retired IDs are never reused

    def test_invalid_proposals_are_rejected_and_logged(self):
        self.apply({"op": "add", "reason": "new", "lesson": lesson()})
        cases = {
            "stale version": {"op": "revise", "id": "L001", "base_version": 3, "reason": "r", "lesson": lesson()},
            "unknown lesson": {"op": "retire", "id": "L999", "base_version": 1, "reason": "r"},
            "cites a lesson": {"op": "add", "reason": "r", "lesson": lesson(evidence=[{"lesson": "L001"}])},
            "lesson id as value": {"op": "add", "reason": "r", "lesson": lesson(evidence=[{"run": "L001"}])},
            "unverified finding": {"op": "add", "reason": "r", "lesson": lesson(evidence=[
                {"session": "sess-1", "finding": UID_UNVERIFIED, "status": "unverified"}])},
            "finding not established": {"op": "add", "reason": "r", "lesson": lesson(evidence=[
                {"session": "sess-1", "finding": UID_UNVERIFIED, "status": "established"}])},
            "missing session": {"op": "add", "reason": "r", "lesson": lesson(evidence=[
                {"session": "gone", "finding": UID_A, "status": "established"}])},
            "validation uid": {"op": "add", "reason": "r", "lesson": lesson(evidence=[
                {"run": RUN, "uid": VALIDATION_UID}])},
            "unknown run": {"op": "add", "reason": "r", "lesson": lesson(evidence=[{"run": "x999-unknown"}])},
            "too long": {"op": "add", "reason": "r", "lesson": lesson(text="x" * 601)},
            "bad kind": {"op": "add", "reason": "r", "lesson": lesson(kind="rumour")},
            "bad scope": {"op": "add", "reason": "r", "lesson": lesson(scope={"strategies": ["S9"], "models": [],
                                                                              "efforts": []})},
            "no evidence": {"op": "add", "reason": "r", "lesson": lesson(evidence=[])},
            "untested conclusion": {"op": "add", "reason": "r", "lesson": lesson(kind="tested_conclusion")},
            "no reason": {"op": "skip", "reason": ""},
            "extra key": {"op": "add", "reason": "r", "lesson": lesson(), "id": "L005"},
            "bad op": {"op": "delete", "reason": "r"},
        }
        before = memory.read(self.dir)
        results = self.apply(*cases.values())
        for name, result in zip(cases, results):
            self.assertEqual(result["status"], "rejected", name)
            self.assertTrue(result["errors"], name)
        self.assertEqual(memory.read(self.dir), before)
        self.assertEqual(len(memory.changes(self.dir)), 1 + len(cases))

    def test_write_off_changes_nothing(self):
        results = self.apply({"op": "add", "reason": "new", "lesson": lesson()}, write=False)
        self.assertEqual(results[0]["status"], "applied")
        self.assertFalse(self.dir.exists() and any(self.dir.iterdir()))

    def test_single_writer_lock_and_train_only(self):
        with memory.lock(self.dir, "other-session"):
            with self.assertRaises(memory.MemoryLocked):
                self.apply({"op": "skip", "reason": "x"})
        self.apply({"op": "skip", "reason": "x"})  # lock released
        with self.assertRaises(memory.LessonStoreError):
            memory.apply(self.dir, [], self.ctx, {**self.origin, "split": "validation"})

    def test_check_reports_unavailable_sessions_and_tampering(self):
        finding = {"session": "sess-1", "finding": UID_A, "status": "established"}
        self.apply({"op": "add", "reason": "new", "lesson": lesson(kind="diagnosis", evidence=[finding])})
        shutil.rmtree(self.tmp / "sessions" / "sess-1")
        report = memory.check(self.dir, self.ctx)
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["unavailable"]), 1)
        path = self.dir / "lessons.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["lessons"][0]["text"] = "Edited outside the change log."
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(any("change log" in e for e in memory.check(self.dir, self.ctx)["errors"]))


class ReferenceMemoryTests(unittest.TestCase):
    def test_published_memory_is_readable_and_train_only(self):
        names = camp.list_references()
        if not names:
            self.skipTest("no reference campaigns")
        validation = {uid for split, uid in load_dataset() if split == "validation"}
        for name in names:
            directory = camp.reference(name).memory_dir
            if not (directory / "lessons.json").is_file():
                continue
            text = (directory / "lessons.json").read_text(encoding="utf-8")
            text += (directory / "changes.jsonl").read_text(encoding="utf-8")
            self.assertFalse(any(uid in text for uid in validation), name)
            for item in memory.read(directory)[0]["lessons"]:
                self.assertLessEqual(len(item["text"]), memory.MAX_TEXT, name)


if __name__ == "__main__":
    unittest.main()
