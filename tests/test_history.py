"""Offline tests for the Train-only historical view and selector. Runs come from the fixture campaign: the S1
baseline BASE and the candidate run CANDIDATE_RUN (C1, which fixes every verified baseline failure and breaks
one correct answer). No model
calls."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from score import load_dataset
from smoke_test import SMOKE_UIDS
import fixtures
from fixtures import BASE, CANDIDATE_RUN
from financial_agent_harness_lab.optimizer import campaign as camp, evaluation as ev, history as hist
from financial_agent_harness_lab.optimizer.census import transition
from financial_agent_harness_lab.optimizer.staging import forbidden_uids

TARGET = BASE


class HistoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dataset = load_dataset()
        cls.campaign = fixtures.template(cls.dataset, "pair")
        cls.runs = cls.campaign.run_folders()
        with camp.activated(cls.campaign):  # C1 is registered in the campaign, not the default solver
            cls.history = hist.build_history(cls.dataset, cls.runs, [BASE, CANDIDATE_RUN])
        cls.parents = {"S1": None, "C1": "S1"}
        cls.selection = hist.select_evidence(cls.history, TARGET, parents=cls.parents)
        answers = fixtures.baseline_answers(cls.dataset)
        solver = fixtures.FakeSolver(cls.dataset)
        cls.correct = {u for u, a in answers.items() if a == fixtures.correct_answer(cls.dataset["train", u])}
        cls.failures = set(answers) - cls.correct
        cls.fixable = set(solver.fixable)
        cls.regressed = {solver.correct[0]}

    def test_catalog_counts_every_train_question(self):
        self.assertEqual([r["run_id"] for r in self.history["runs"]], [BASE, CANDIDATE_RUN])
        scores = {r["run_id"]: r["train"]["reviewed_correct"] for r in self.history["runs"]}
        self.assertEqual(scores, {BASE: len(self.correct), CANDIDATE_RUN: len(self.correct) + len(self.fixable) - 1})
        for run in self.history["runs"]:
            train = run["train"]
            self.assertEqual((train["questions"], train["evaluated"], train["execution_failure"],
                              train["not_selected"], train["not_attempted"]), (60, 60, 0, 0, 0))
            self.assertNotIn("validation", json.dumps(run).lower())

    def test_matrix_covers_every_run_and_train_uid(self):
        train = sorted(uid for split, uid in self.dataset if split == "train")
        self.assertEqual(list(self.history["uids"]), train)
        for uid, info in self.history["uids"].items():
            self.assertEqual(len(info["outcomes"]), 2)
            self.assertEqual(sum(info["outcome_counts"].values()), 2)
            self.assertEqual(info["correct_runs"],
                             [r for r, c in info["outcomes"].items() if c["outcome"] == "correct"])
            for cell in info["outcomes"].values():
                self.assertIn(cell["outcome"], hist.OUTCOMES)
                if cell["execution"] == "unresolved":
                    self.assertEqual((cell["outcome"], cell["answer"].upper()), ("unresolved", "UNRESOLVED"))

    def test_transitions_match_the_fixture_answers(self):
        counts = {}
        for info in self.history["uids"].values():
            group = transition(info["outcomes"][BASE]["outcome"] == "correct",
                               info["outcomes"][CANDIDATE_RUN]["outcome"] == "correct")
            counts[group] = counts.get(group, 0) + 1
        self.assertEqual(counts, {"fix": len(self.fixable), "regression": 1,
                                  "shared_incorrect": len(self.failures - self.fixable),
                                  "shared_correct": len(self.correct) - 1})

    def test_selection_targets_every_failure(self):
        targets = {t["uid"]: t for t in self.selection["targets"]}
        self.assertEqual(set(targets), self.failures)
        for uid, t in targets.items():
            chosen = [s["run_id"] for s in t["selected_successes"]]
            if uid in self.fixable:
                self.assertEqual(chosen, [CANDIDATE_RUN])
                self.assertEqual(t["selected_successes"][0]["comparison"], "harness")
            else:
                self.assertEqual(chosen, [])
                self.assertIn("never_solved_elsewhere", t["tags"])
        unresolved = [t for t in targets.values() if t["target_outcome"] == "unresolved"]
        self.assertEqual(len(unresolved), 2)
        for t in unresolved:
            self.assertIn("target_unresolved", t["tags"])
        self.assertEqual(self.selection["not_evaluated_by_target"], [])

    def test_selection_caps_and_determinism(self):
        shuffled = copy.deepcopy(self.history)
        shuffled["runs"].reverse()
        self.assertEqual(hist.select_evidence(shuffled, TARGET, parents=self.parents)["targets"],
                         self.selection["targets"])
        narrow = hist.select_evidence(self.history, TARGET, max_successes=0, max_controls=0)
        for t in narrow["targets"]:
            self.assertEqual((t["selected_successes"], t["selected_controls"]), ([], []))
        with self.assertRaises(ValueError):
            hist.select_evidence(self.history, "no-such-run")
        with self.assertRaises(ValueError):
            hist.select_evidence(self.history, TARGET, max_successes=-1)

    def test_strategy_distance_follows_the_based_on_tree(self):
        parents = {"S1": None, "C1": "S1", "C2": "C1", "C3": "S1"}
        self.assertEqual(hist.strategy_distance(parents, "C1", "S1"), 1)
        self.assertEqual(hist.strategy_distance(parents, "C2", "S1"), 2)
        self.assertEqual(hist.strategy_distance(parents, "C2", "C3"), 3)
        self.assertIsNone(hist.strategy_distance({}, "C2", "S1"))

    def test_scores_by_reference_quality_regroup_the_reviewed_score(self):
        for run in self.history["runs"]:
            groups = run["train_by_reference"]
            self.assertEqual({g: v["questions"] for g, v in groups.items()},
                             {"verified/unchanged": 42, "verified/corrected": 10, "mechanical_only": 4, "open": 4})
            self.assertEqual(sum(v["correct"] for v in groups.values()), run["train"]["reviewed_correct"])

    def test_outputs_contain_no_validation_or_companion_uids(self):
        forbidden = forbidden_uids(self.dataset, self.runs.values())
        text = (hist.encode(self.history) + hist.encode(self.selection)).decode("utf-8")
        text += hist.history_markdown(self.history, self.selection)
        for uid in forbidden["validation"] | forbidden["companion"]:
            self.assertNotIn(uid, text)

    def test_markdown_preview_lists_catalog_matrix_and_selection(self):
        text = hist.history_markdown(self.history, self.selection)
        base = self.history["runs"][0]["train"]
        self.assertIn(f"| 1 | `{BASE}` | S1 | gpt-6-luna | high | {base['reviewed_correct']}/60 | "
                      f"{base['original_correct']}/60 | 60 | 2 | 0 | 0 |", text)
        # matrix, selection summary and reference-quality rows
        self.assertEqual(text.count("\n| `"), 60 + len(self.failures) + 2)
        self.assertIn("No historical run answered this UID reviewed-correct.", text)


class PartialRunTests(unittest.TestCase):
    """Canonical packages built with prepare_run/execute_run and a patched subprocess."""
    RUN = "x001-s1-trial"

    @classmethod
    def setUpClass(cls):
        cls.dataset = load_dataset()
        train = sorted(uid for split, uid in cls.dataset if split == "train")
        cls.uids = [*SMOKE_UIDS, next(uid for uid in train if uid not in SMOKE_UIDS)]

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.campaign = fixtures.build_campaign(self.tmp, self.dataset, baseline=False)

    def tearDown(self):
        shutil.rmtree(fixtures.isolation.long_path(self.tmp), ignore_errors=True)

    def test_unresolved_incorrect_failure_and_not_evaluated_are_distinct(self):
        ev.prepare_run(self.campaign, self.RUN, "S1", self.uids, self.dataset)
        calls = []

        def invoke(argv, *, cwd, input, env, stdout, stderr, timeout):
            calls.append(Path(cwd).parent.name)
            if len(calls) == 3:
                raise subprocess.TimeoutExpired(argv, timeout)
            answer = "UNRESOLVED" if len(calls) == 1 else "-123456789"
            (Path(cwd) / "answer.json").write_text(json.dumps({"answer": answer, "brief_work": "work"}))
            stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":8,"output_tokens":2}}\n')
            return SimpleNamespace(returncode=0)

        with patch("financial_agent_harness_lab.recording.subprocess.run", side_effect=invoke):
            state = ev.execute_run(self.campaign, self.RUN, self.dataset, fixtures.solver_runtime()())
        self.assertEqual(state, "failed")
        entry, cells = hist.run_view(self.campaign.run_dir(self.RUN), self.dataset)
        self.assertEqual(entry["package_state"], "failed")
        by_outcome = {}
        for uid, cell in cells.items():
            by_outcome.setdefault(cell["outcome"], []).append(uid)
        self.assertEqual({k: len(v) for k, v in by_outcome.items()},
                         {"unresolved": 1, "incorrect": 1, "execution_failure": 1, "not_evaluated": 57})
        failed = cells[by_outcome["execution_failure"][0]]
        self.assertEqual((failed["execution"], failed["reviewed_correct"], failed["answer"]),
                         ("execution_failure", None, None))
        self.assertEqual(len(failed["failed_attempts"]), 1)
        self.assertEqual(entry["train"]["evaluated"], 2)
        self.assertEqual(entry["train"]["not_selected"], 57)
        self.assertEqual(entry["train_token_usage"]["totals"]["output_tokens"], 4)

        data = hist.build_history(self.dataset, self.campaign.run_folders(), [self.RUN])
        chosen = hist.select_evidence(data, self.RUN)
        self.assertEqual(sorted(t["target_outcome"] for t in chosen["targets"]),
                         ["execution_failure", "incorrect", "unresolved"])
        self.assertEqual(len(chosen["not_evaluated_by_target"]), 57)
        self.assertIn("target_execution_failure",
                      next(t for t in chosen["targets"] if t["target_outcome"] == "execution_failure")["tags"])
        self.assertIn(f"| `{self.RUN}` | S1 | gpt-6-luna | high | 0/60 | 0/60 | 2 | 1 | 1 | 57 |",
                      hist.history_markdown(data, chosen))

    def test_prepared_but_never_attempted_is_not_evaluated(self):
        ev.prepare_run(self.campaign, self.RUN, "S1", self.uids[:1], self.dataset)
        entry, cells = hist.run_view(self.campaign.run_dir(self.RUN), self.dataset)
        self.assertEqual((entry["package_state"], entry["train"]["not_attempted"], entry["train"]["selected"]),
                         ("prepared", 1, 1))
        self.assertEqual(cells[SMOKE_UIDS[0]]["outcome"], "not_evaluated")
        self.assertIsNone(entry["train_token_usage"]["totals"])


class HistoryCliTests(unittest.TestCase):
    def test_history_options_are_rejected_without_history(self):
        script = ROOT / "scripts" / "optimize.py"
        for argv in (["--plan", "x.md", "--out", "o"], ["--history", "--execute"], ["--memory", "--execute"],
                     ["--memory", "--history"]):
            result = subprocess.run([sys.executable, "-B", str(script), *argv], capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, argv)


if __name__ == "__main__":
    unittest.main()
