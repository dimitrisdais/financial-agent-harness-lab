"""Offline tests for the configurable evaluation policy (full by default for new campaigns, screening as in the
campaign_v1 reference plan). No model calls and no solver runs: the controller's run execution is stubbed."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from financial_agent_harness_lab.optimizer import evaluation as ev, loop
from financial_agent_harness_lab.optimizer.plan import PlanError, parse_plan

V1_PLAN = ROOT / "experiments" / "campaigns" / "campaign_v1" / "plans" / "01_autonomous.md"
V2_PLAN = ROOT / "experiments" / "campaigns" / "campaign_v2" / "plans" / "01_autonomous.md"


def with_evaluation(raw, extra):
    return raw.replace(b"evaluation:\n", b"evaluation:\n" + extra.encode(), 1)


def campaign(config=None):
    return SimpleNamespace(config=config or {})


class PlanParsingTest(unittest.TestCase):
    def test_campaign_v1_plan_is_unchanged(self):
        plan = parse_plan(V1_PLAN.read_bytes())
        self.assertEqual(set(plan.evaluation), set(("screening_controls", "max_screening_targets", "min_screening_gain",
                                                    "min_promotion_gain", "sample_seed", "max_review_questions",
                                                    "implementation_attempts")))
        policy = loop.evaluation_policy(plan, campaign())
        self.assertEqual(policy, {"mode": "screening", "min_full_runs": 1, "baseline_replicates": 0,
                                  "fresh_incumbent_only": False})

    def test_optional_policy_keys(self):
        raw = with_evaluation(V1_PLAN.read_bytes(), "  mode: full\n  min_full_runs: 3\n  baseline_replicates: 1\n")
        plan = parse_plan(raw)
        self.assertEqual((plan.evaluation["mode"], plan.evaluation["min_full_runs"],
                          plan.evaluation["baseline_replicates"]), ("full", 3, 1))
        for bad in ("  mode: quick\n", "  min_full_runs: 0\n", "  baseline_replicates: 9\n", "  repeats: 2\n"):
            with self.assertRaises(PlanError, msg=bad):
                parse_plan(with_evaluation(V1_PLAN.read_bytes(), bad))

    def test_defaults_follow_the_campaign_and_the_plan_overrides(self):
        plan = parse_plan(V1_PLAN.read_bytes())
        full = loop.evaluation_policy(plan, campaign({"evaluation_mode": "full"}))
        self.assertEqual(full, {"mode": "full", "min_full_runs": 2, "baseline_replicates": 2,
                                "fresh_incumbent_only": True})
        screening = parse_plan(with_evaluation(V1_PLAN.read_bytes(), "  mode: screening\n"))
        self.assertEqual(loop.evaluation_policy(screening, campaign({"evaluation_mode": "full"}))["mode"], "screening")

    def test_campaign_v2_plan(self):
        plan = parse_plan(V2_PLAN.read_bytes())
        self.assertEqual(plan.campaign, "campaign_v2")
        self.assertEqual((plan.solver_model, plan.solver_effort, plan.solver_concurrency), ("gpt-6-luna", "high", 8))
        self.assertEqual((plan.model, plan.effort, plan.concurrency), ("gpt-6-sol", "high", 4))
        self.assertEqual(plan.evaluation["mode"], "full")
        self.assertEqual(plan.evaluation["min_promotion_gain"], 2)
        self.assertEqual(plan.budget["max_solver_tasks"], 1200)
        self.assertEqual(plan.budget["max_full_evaluations"], 18)
        self.assertFalse(any(plan.allowed_changes[k] for k in ("model_configuration", "solver_orchestration", "tools")))
        self.assertNotIn("validation", plan.body.lower())
        self.assertEqual(plan.baseline, "s1-luna-high")  # the reference plan names its incumbent run


def history(runs):
    """A minimal history: {run_id: (harness, verified-correct count)} over 3 verified questions."""
    uids = {f"{i:032x}": {"reference": {"status": "verified", "label_change": "unchanged"}, "outcomes": {}}
            for i in range(3)}
    entries = []
    for run, (harness, correct) in runs.items():
        entries.append({"run_id": run, "harness": harness, "model": "gpt-6-luna", "effort": "high",
                        "package_state": "complete", "train": {"selected": ev.FULL_TRAIN, "reviewed_correct": correct},
                        "train_by_reference": {}})
        for i, uid in enumerate(uids):
            uids[uid]["outcomes"][run] = {"outcome": "correct" if i < correct else "incorrect", "answer": None}
    return {"runs": entries, "uids": uids}


class FullComparisonTest(unittest.TestCase):
    def test_runs_can_be_excluded(self):
        h = history({"m001-s1-train": ("S1", 3), "x001-s1-rep": ("S1", 1), "x002-s1-rep": ("S1", 2),
                     "x003-c1-full": ("C1", 3)})
        both = ev.full_comparison(h, "C1", "S1", "gpt-6-luna", "high")
        fresh = ev.full_comparison(h, "C1", "S1", "gpt-6-luna", "high", exclude=("m001-s1-train",))
        self.assertEqual(both["incumbent"]["verified_mean"], 2.0)
        self.assertEqual(fresh["incumbent"]["verified_mean"], 1.5)
        self.assertEqual(sorted(fresh["incumbent"]["runs"]), ["x001-s1-rep", "x002-s1-rep"])


def summary(candidate_runs, gain, incumbent_runs=2):
    return {"candidate": {"runs": {f"c{i}": 0 for i in range(candidate_runs)}},
            "incumbent": {"runs": {f"i{i}": 0 for i in range(incumbent_runs)}}, "verified_gain": gain}


class FullGateTest(unittest.TestCase):
    """full_gate: one new run; more (up to min_full_runs in total) only while the mean verified gain is positive."""

    def gate(self, policy, summaries, affordable=True, existing=()):
        lctx = SimpleNamespace(policy=policy, dataset={("train", f"{i:032x}"): {} for i in range(3)})
        it = {"n": 1, "incumbent_at_start": {"run": "x001-s1-rep", "harness": "S1"},
              "run_ids": {k: f"x0{i}-c1-full" for i, k in enumerate(existing)}}
        state = {"messages": []}
        executed = []
        results = iter(summaries)

        def allocate(state_, it_, key, harness, kind, lctx_):
            return it_["run_ids"].setdefault(key, f"x{len(it_['run_ids']) + 10:03d}-c1-{kind}")

        with patch.object(loop, "_allocate", allocate), \
                patch.object(loop, "_execute", lambda *a, **k: executed.append(a[4]) or True), \
                patch.object(loop, "_full_summary", lambda *a: next(results)), \
                patch.object(loop, "affordable", lambda *a, **k: affordable), \
                patch.object(loop, "_save_iteration_file", lambda *a: None):
            full, first = loop.full_gate(SimpleNamespace(save=lambda s: None), lctx, state, it, "C1", lambda: None)
        return full, first, executed, state

    FULL = {"mode": "full", "min_full_runs": 2, "baseline_replicates": 2, "fresh_incumbent_only": True}
    SCREENING = {"mode": "screening", "min_full_runs": 1, "baseline_replicates": 0, "fresh_incumbent_only": False}

    def test_positive_gain_gets_a_second_run(self):
        full, first, executed, _ = self.gate(self.FULL, [summary(1, 1.0), summary(2, 2.5)])
        self.assertEqual(len(executed), 2)
        self.assertEqual(first, executed[0])
        self.assertEqual(full["verified_gain"], 2.5)

    def test_no_gain_stops_after_one_run(self):
        for gain in (0.0, -2.0, None):
            _, _, executed, _ = self.gate(self.FULL, [summary(1, gain)])
            self.assertEqual(len(executed), 1, gain)

    def test_second_run_not_affordable(self):
        _, _, executed, state = self.gate(self.FULL, [summary(1, 3.0)], affordable=False)
        self.assertEqual(len(executed), 1)
        self.assertTrue(state["messages"])

    def test_re_evaluation_adds_one_run(self):
        _, _, executed, _ = self.gate(self.FULL, [summary(3, 1.0)])
        self.assertEqual(len(executed), 1)

    def test_screening_policy_keeps_one_full_run(self):
        _, _, executed, _ = self.gate(self.SCREENING, [summary(1, 3.0)])
        self.assertEqual(len(executed), 1)


class PolicyDecisionTest(unittest.TestCase):
    def lctx(self, policy, runs):
        """`runs` complete full Train runs of the incumbent strategy S1 (the first is the incumbent run)."""
        h = history({f"x00{i}-s1-rep": ("S1", 2) for i in range(1, runs + 1)})
        return SimpleNamespace(policy=policy, view=lambda: (h, None),
                               campaign=SimpleNamespace(config={"solver": {"model": "gpt-6-luna", "effort": "high"}}))

    def state(self, controller_iterations=0, run="x001-s1-rep"):
        return {"incumbent": {"run": run, "harness": "S1"},
                "iterations": [{"decision": {"controller": True}} for _ in range(controller_iterations)]}

    def test_replicates_before_the_planner(self):
        with patch.object(loop, "affordable", lambda *a, **k: True):
            d = loop._policy_decision(self.lctx(FullGateTest.FULL, 1), self.state())
            self.assertEqual((d["action"], d["evaluate"]["strategy"], d["evaluate"]["scope"], d["controller"]),
                             ("evaluate", "S1", "full", True))
            self.assertIsNotNone(loop._policy_decision(self.lctx(FullGateTest.FULL, 1), self.state(1)))
            self.assertIsNone(loop._policy_decision(self.lctx(FullGateTest.FULL, 2), self.state(1)))
            self.assertIsNone(loop._policy_decision(self.lctx(FullGateTest.FULL, 1), self.state(2)))  # tried twice
            self.assertIsNone(loop._policy_decision(self.lctx(FullGateTest.SCREENING, 1), self.state()))
        with patch.object(loop, "affordable", lambda *a, **k: False):
            self.assertIsNone(loop._policy_decision(self.lctx(FullGateTest.FULL, 1), self.state()))

    def test_a_new_campaign_starts_with_its_first_baseline(self):
        for policy in (FullGateTest.FULL, FullGateTest.SCREENING):
            with patch.object(loop, "affordable", lambda *a, **k: True):
                d = loop._policy_decision(self.lctx(policy, 0), self.state(run=None))
            self.assertEqual((d["evaluate"]["strategy"], d["evaluate"]["scope"], d["controller"]), ("S1", "full", True))
            self.assertIn("first baseline", d["rationale"])
        with patch.object(loop, "affordable", lambda *a, **k: False), self.assertRaises(loop.Blocked):
            loop._policy_decision(self.lctx(FullGateTest.FULL, 0), self.state(run=None))


class PatienceTest(unittest.TestCase):
    def test_candidate_counted_once_under_full(self):
        full = SimpleNamespace(policy=FullGateTest.FULL)
        screening = SimpleNamespace(policy=FullGateTest.SCREENING)
        step = loop.next_streak
        self.assertEqual(step(full, "experiment", {"decision": "rejected"}, 2), 3)
        self.assertEqual(step(full, "experiment", {"decision": "inconclusive"}, 2), 3)
        self.assertEqual(step(full, "evaluate", {"decision": "inconclusive"}, 3), 3)   # re-evaluation
        self.assertEqual(step(full, "evaluate", {"decision": "accepted"}, 3), 0)
        self.assertEqual(step(full, "evaluate", {"decision": "observation"}, 3), 3)   # incumbent replicate
        self.assertEqual(step(full, "investigate", {}, 3), 3)
        self.assertEqual(step(screening, "evaluate", {"decision": "rejected"}, 3), 4)  # screening counts each


if __name__ == "__main__":
    unittest.main()
