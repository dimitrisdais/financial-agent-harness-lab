"""Offline tests for read-only access to past campaigns (campaign.json `past_campaigns`). No model calls."""
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from score import load_dataset
from financial_agent_harness_lab.optimizer import campaign as camp, loop

V1 = ROOT / "experiments" / "campaigns" / "campaign_v1"  # a published reference campaign (no campaign.json)
CONFIG = {"format": "campaign-v1", "description": "test", "created": "2026-01-01T00:00:00Z", "dataset": "reviewed-v1",
          "split": "train", "solver": {"model": "gpt-6-luna", "effort": "high"},
          "agents": {"model": "gpt-6-sol", "effort": "high"}}


def tree_digest(folder):
    return {str(p.relative_to(folder)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(folder).rglob("*")) if p.is_file()}


class PastCampaignsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dataset = load_dataset()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fahl-past-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.make("old_t", V1)
        self.make("new_t", V1, past=["old_t"])

    def make(self, name, source, past=None, reference=False):
        """A campaign folder with campaign_v1's solver material and memory (no runs); `reference`: no campaign.json."""
        root = self.tmp / name
        shutil.copytree(source / "solver", root / "solver")
        (root / "memory").mkdir(parents=True)
        for rel in ("memory/lessons.json", "memory/changes.jsonl"):
            shutil.copy2(source / rel, root / rel)
        (root / "experiments.jsonl").write_text(json.dumps({"key": "k", "candidate": "C1", "decision": "rejected"})
                                                + "\n", encoding="utf-8")
        if not reference:
            config = dict(CONFIG, name=name, **({"past_campaigns": past} if past is not None else {}))
            (root / "campaign.json").write_text(json.dumps(config), encoding="utf-8")
        return root

    def load(self, name):
        return camp.load(name, self.tmp)

    def test_files_are_staged_read_only_and_train_only(self):
        before = tree_digest(self.tmp / "old_t")
        new = self.load("new_t")
        self.assertEqual(new.check(), [])
        files = dict(new.past_campaign_files())
        self.assertIn("past_campaigns/old_t/memory.json", files)
        self.assertIn("past_campaigns/old_t/experiments.json", files)
        self.assertIn("past_campaigns/old_t/strategies.json", files)
        harnesses = json.loads((V1 / "solver" / "harnesses.json").read_text(encoding="utf-8"))["harnesses"]
        for harness in harnesses:
            self.assertIn(f"past_campaigns/old_t/prompts/{harness}.txt", files)
            self.assertIn(f"past_campaigns/old_t/prompts/{harness}.task-instructions.txt", files)
        lessons = json.loads(files["past_campaigns/old_t/memory.json"])["lessons"]
        stored = json.loads((V1 / "memory" / "lessons.json").read_text(encoding="utf-8"))["lessons"]
        self.assertEqual(lessons, stored)
        self.assertFalse(any("/runs/" in rel or "/sessions/" in rel or "traces" in rel for rel in files))
        validation = {uid for split, uid in self.dataset if split == "validation"}
        text = b"".join(files.values()).decode("utf-8")
        self.assertEqual([u for u in validation if u in text], [])
        self.assertEqual(tree_digest(self.tmp / "old_t"), before)        # nothing written in the past campaign

    def test_reference_campaigns_can_be_read(self):
        self.make("ref_t", V1, reference=True)
        self.make("uses_ref", V1, past=["ref_t"])
        campaign = self.load("uses_ref")
        self.assertEqual(campaign.check(), [])
        files = dict(campaign.past_campaign_files())
        self.assertIn("past_campaigns/ref_t/prompts/C1.txt", files)
        self.assertEqual(json.loads(files["past_campaigns/ref_t/experiments.json"])["experiments"][0]["decision"],
                         "rejected")
        with self.assertRaisesRegex(ValueError, "reference campaign"):
            self.load("ref_t")
        self.assertIn("ref_t", camp.list_references(self.tmp))
        self.assertNotIn("ref_t", camp.list_campaigns(self.tmp))

    def test_default_is_no_access(self):
        old = self.load("old_t")
        self.assertEqual(old.past_campaigns(), [])
        self.assertEqual(old.past_campaign_files(), [])
        self.assertEqual(loop._past_note(SimpleNamespace(campaign=old)), "")
        note = loop._past_note(SimpleNamespace(campaign=self.load("new_t")))
        self.assertIn("past_campaigns/<name>/", note)
        self.assertIn("old_t", note)
        self.assertIn("reproduced exactly", note)

    def test_invalid_lists_are_rejected(self):
        cases = ((["bad_0"], "campaign itself"), (["missing_t"], "not found"),
                 (["old_t", "old_t"], "twice"), (["Bad Name"], "not a campaign name"))
        for i, (past, expected) in enumerate(cases):
            self.make(f"bad_{i}", V1, past=past)
            errors = self.load(f"bad_{i}").check()
            self.assertTrue(any(expected in e for e in errors), (past, errors))
        self.assertTrue(any("campaign itself" in e for e in camp.past_campaign_problems(["x_t"], "x_t", self.tmp)))
        self.assertTrue(any("twice" in e for e in camp.past_campaign_problems(["old_t", "old_t"], "y_t", self.tmp)))
        self.assertTrue(any("not found" in e for e in camp.past_campaign_problems(["nope_t"], "y_t", self.tmp)))
        self.assertEqual(camp.past_campaign_problems(["old_t"], "y_t", self.tmp), [])

    def test_init_rejects_bad_past_campaigns_before_creating_anything(self):
        with self.assertRaises(ValueError):
            camp.init_campaign("fresh_t", "default", description="", solver_model="gpt-6-luna",
                               solver_effort="high", agent_model="gpt-6-sol", agent_effort="high",
                               campaigns_dir=self.tmp, past_campaigns=["missing_t"])
        self.assertFalse((self.tmp / "fresh_t").exists())


if __name__ == "__main__":
    unittest.main()
