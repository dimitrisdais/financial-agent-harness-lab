"""The frozen runner (run_solver.execute) on packages prepared for a campaign; the solver is faked."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from smoke_test import SMOKE_UIDS
from score import evaluate, load_dataset
from financial_agent_harness_lab.optimizer import campaign as camp, evaluation as ev
from financial_agent_harness_lab.run_format import load_run
from financial_agent_harness_lab.runtime import build_command, launch_prefix, portable_launch, python_runtime


class ExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = load_dataset()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.campaign = camp.init_campaign("exec_t", "default", description="test", solver_model="gpt-6-luna",
                                           solver_effort="high", agent_model="gpt-6-sol", agent_effort="medium",
                                           campaigns_dir=Path(self.tmp.name))

    def prepare(self, uids, run="trial"):
        return ev.prepare_run(self.campaign, run, "S1", list(uids), self.data)

    def execute(self, run="trial", **kw):
        return ev.execute_run(self.campaign, run, self.data, self.runtime(), **kw)

    def load(self, folder):
        with camp.activated(self.campaign):
            return load_run(folder, self.data)

    def runtime(self):
        return SimpleNamespace(python=python_runtime(), codex=Path("codex.exe"), env={}, metadata={},
                               verify=lambda full=False: None)

    def test_portable_and_historical_flags(self):
        task = Path(self.tmp.name) / "one-task"
        python = python_runtime()
        _, instructions, _ = ev.solver_material(self.campaign, "S1")
        plan = portable_launch("gpt-6-luna", "high", instructions)
        argv = build_command(launch_prefix("codex.exe", "gpt-6-luna", "high", instructions), task, python)
        self.assertEqual(argv.count("exec"), 1)
        for flag in ("--ignore-user-config", "--ignore-rules", "--ephemeral", "--json", "--output-schema"):
            self.assertIn(flag, argv)
        self.assertIn("windows.sandbox=mxc", argv)
        self.assertIn('":root" = "deny"', " ".join(argv))
        self.assertIn("network = { enabled = false }", " ".join(argv))
        self.assertIn(json.dumps(str(task.resolve())), " ".join(argv))
        self.assertNotIn(str(ROOT), json.dumps(plan))
        self.assertEqual(plan["cwd"], "<TASK_DIR>")

    def test_prepare_retry_and_unresolved_use_the_canonical_contract(self):
        folder = self.prepare(SMOKE_UIDS)
        self.assertEqual(self.load(folder)["state"], "prepared")
        self.assertFalse((folder / "scores.json").exists())
        self.assertEqual(self.prepare(SMOKE_UIDS), folder)  # same frozen settings: the package is kept
        with self.assertRaisesRegex(ValueError, "different settings"):
            self.prepare(SMOKE_UIDS[:1])

        attempts = []

        def invoke(argv, *, cwd, input, env, stdout, stderr, timeout):
            attempts.append(cwd.parent.name)
            stdout.write((json.dumps({"type": "item.completed", "item": {"type": "command_execution",
                          "aggregated_output": f"observed task {cwd.resolve()}"}}) + "\n").encode())
            if len(attempts) == 2:
                stderr.write(b'imitation timeout after emitting a tool call')
                raise subprocess.TimeoutExpired(argv, timeout)
            answer = "UNRESOLVED" if len(attempts) == 1 else "10"
            (cwd / "answer.json").write_text(json.dumps({"answer": answer, "brief_work": "retained work"}))
            stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":8,"output_tokens":2}}\n')
            return SimpleNamespace(returncode=0)

        with patch("financial_agent_harness_lab.recording.subprocess.run", side_effect=invoke):
            self.assertEqual(self.execute(), "failed")
            unsuccessful = self.load(folder)
            self.assertEqual(unsuccessful["counts"]["selected"], 1)
            self.assertFalse((folder / "scores.json").exists())
            self.assertEqual(self.execute(), "failed")
            self.assertEqual(len(attempts), 2)
            self.assertEqual(self.execute(retry_failed=True), "complete")
            self.assertEqual(self.execute(retry_failed=True), "complete")
        self.assertEqual(len(attempts), 3)
        final = self.load(folder)
        self.assertEqual(final["counts"], {"selected": 2, "companion": 0, "retryable_failure": 1})
        self.assertEqual(len(final["evidence"]["retry_links"]), 1)
        self.assertEqual(evaluate(folder, self.data, True)[0]["reference_modes"]["train"]["questions"], 2)
        events = (folder / f"traces/train/{SMOKE_UIDS[0]}/a001/codex_events.jsonl").read_text()
        self.assertIn("<TASK_DIR>", events)
        self.assertNotIn(self.tmp.name, events)

    def test_resume_rejects_modified_manifest(self):
        folder = self.prepare(SMOKE_UIDS)
        manifest = folder / "manifest.json"
        manifest.write_bytes(manifest.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.execute()

    def test_malformed_response_is_not_scored(self):
        folder = self.prepare(SMOKE_UIDS[:1])

        def invoke(argv, *, cwd, input, env, stdout, stderr, timeout):
            (cwd / "answer.json").write_text('{"answer": 22}')
            stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":8}}\n')
            return SimpleNamespace(returncode=0)

        with patch("financial_agent_harness_lab.recording.subprocess.run", side_effect=invoke):
            self.assertEqual(self.execute(), "failed")
        attempted = self.load(folder)
        self.assertEqual(attempted["attempts"][0]["status"], "error")
        self.assertIsNone(attempted["scores"])
        self.assertEqual((folder / "results.jsonl").read_bytes(), b"")


if __name__ == "__main__":
    unittest.main()
