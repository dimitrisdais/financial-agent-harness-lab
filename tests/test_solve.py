"""Offline tests for standalone solver runs (scripts/solve.py) and their reporting.

No model calls: packages are only prepared, and execution is replaced by a stub of the frozen runner's
`execute`. The test campaign starts from the default baseline (S1) and registers one candidate (C1)."""
import contextlib
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
import solve  # noqa: E402
from score import load_dataset  # noqa: E402
from financial_agent_harness_lab.run_format import load_run  # noqa: E402
from financial_agent_harness_lab.optimizer import campaign as camp, evaluation as ev, isolation  # noqa: E402

NAME = "solve_t"


class SolveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dataset = load_dataset()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fahl-solve-"))
        self.campaigns = self.tmp / "campaigns"
        self.validation = self.tmp / "campaigns_validation"
        campaign = camp.init_campaign(NAME, "default", description="test", solver_model="gpt-6-luna",
                                      solver_effort="high", agent_model="gpt-6-sol", agent_effort="medium",
                                      campaigns_dir=self.campaigns)
        camp.register_candidate(campaign, parent="S1", name="Candidate", prompt=campaign.prompt_text("S1") + "\nC1.\n",
                                task_instructions=campaign.task_instructions("S1"), objective="o", approach="a",
                                notes=None, origin="test:c1")

    def tearDown(self):
        shutil.rmtree(isolation.long_path(self.tmp), ignore_errors=True)

    def campaign(self):
        return camp.load(NAME, self.campaigns)

    def solve(self, *args, runtime_factory=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = solve.main(["--campaign", NAME, *args], campaigns_dir=self.campaigns,
                              validation_root=self.validation, runtime_factory=runtime_factory)
        return code, out.getvalue()

    def log(self, folder):
        path = folder / solve.MANUAL_LOG
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []

    def test_validation_run_is_stored_outside_the_campaign(self):
        code, out = self.solve("--harness", "C1", "--split", "validation", "--limit", "2")
        self.assertEqual(code, 0, out)
        folder = isolation.long_path(self.validation / NAME / "runs" / "m001-c1-val")
        campaign = self.campaign()
        with camp.activated(campaign):
            package = load_run(folder, self.dataset)
        self.assertEqual(package["state"], "prepared")
        self.assertEqual({r["split"] for r in package["manifest"]["selection"]}, {"validation"})
        self.assertEqual(len(package["manifest"]["selection"]), 2)
        self.assertEqual((package["config"]["harness"], package["config"]["model"],
                          package["config"]["reasoning_effort"]), ("C1", "gpt-6-luna", "high"))
        # The optimizer's view of the campaign never lists it, and nothing was written inside the campaign.
        self.assertNotIn("m001-c1-val", campaign.run_folders())
        self.assertEqual(list((self.campaigns / NAME / "runs").iterdir()), [])
        self.assertFalse((self.campaigns / NAME / solve.MANUAL_LOG).exists())
        entry = self.log(self.validation / NAME)[0]
        self.assertEqual((entry["run_id"], entry["initiated"], entry["split"], entry["subset"]),
                         ("m001-c1-val", "manual", "validation", True))
        # The frozen snapshot holds the current runner, so the unchanged runner can execute the package.
        snapshot = package["evidence"]["snapshots"][package["evidence"]["default_snapshot"]]
        for name, data in ev.runner_material().items():
            self.assertEqual(snapshot[name], ev.digest(data), name)

    def test_full_train_run_is_a_campaign_run(self):
        code, out = self.solve("--harness", "S1")
        self.assertEqual(code, 0, out)
        campaign = self.campaign()
        self.assertIn("m001-s1-train", campaign.run_folders())
        with camp.activated(campaign):
            package = load_run(campaign.run_folders()["m001-s1-train"], self.dataset)
        selection = package["manifest"]["selection"]
        self.assertEqual(len(selection), 60)
        self.assertEqual({r["split"] for r in selection}, {"train"})
        self.assertEqual(self.log(self.campaigns / NAME)[0]["subset"], False)
        # Numbering continues across both locations.
        code, _ = self.solve("--harness", "C1", "--split", "validation", "--limit", "1")
        self.assertEqual(code, 0)
        self.assertTrue((self.validation / NAME / "runs" / "m002-c1-val").is_dir())

    def test_invalid_requests_are_rejected(self):
        self.assertEqual(self.solve("--harness", "C99", "--limit", "1")[0], 1)
        self.assertEqual(self.solve("--harness", "S1", "--limit", "1", "--run-id", "x005-s1-full")[0], 1)
        self.assertEqual(self.solve("--harness", "S1", "--limit", "1", "--run-id", "mine")[0], 0)
        self.assertEqual(self.solve("--harness", "S1", "--limit", "1", "--run-id", "mine")[0], 1)
        self.assertEqual(self.solve("--resume", "mine", "--split", "train")[0], 1)
        self.assertEqual(self.solve("--resume", "missing-run")[0], 1)
        self.assertEqual(self.solve("--harness", "S1", "--concurrency", "9")[0], 1)
        self.assertEqual(self.solve("--harness", "S1", "--uid", "0" * 32)[0], 1)

    def test_execute_resumes_with_one_retry_pass_and_records_it(self):
        self.assertEqual(self.solve("--harness", "C1", "--split", "validation", "--limit", "2")[0], 0)
        calls = []

        def fake_execute(folder, dataset, runtime, *, retry_failed=False, concurrency=1, attempt_limit=None):
            calls.append((folder.name, runtime, retry_failed, concurrency))
            return "partial"

        with patch.object(solve.run_solver, "execute", fake_execute):
            code, out = self.solve("--resume", "m001-c1-val", "--concurrency", "8", "--execute",
                                   runtime_factory=lambda: "runtime")
        self.assertEqual(code, 1, out)
        self.assertEqual(calls, [("m001-c1-val", "runtime", False, 8), ("m001-c1-val", "runtime", True, 8)])
        self.assertIn("--resume m001-c1-val --execute", out)
        events = [e["event"] for e in self.log(self.validation / NAME)]
        self.assertEqual(events, ["prepared", "executed"])


if __name__ == "__main__":
    unittest.main()
