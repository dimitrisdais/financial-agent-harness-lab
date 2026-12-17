"""The example plans in docs/examples/plans/ stay valid against the current plan schema (offline, no model calls).

The full `optimize.py --plan ... --check` also needs a campaign and the sandbox probe; it was run on all three
plans against a fresh `my_campaign` when they were written (see docs/WORKFLOW.md)."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))
from financial_agent_harness_lab.optimizer.plan import IMPLEMENTED_CHANGES, parse_plan

EXAMPLES = ROOT / "docs" / "examples" / "plans"
EXPECTED = {"01_autonomous_open.md": "autonomous", "02_autonomous_guided.md": "autonomous",
            "03_experiment_hypothesis.md": "experiment"}


class ExamplePlanTests(unittest.TestCase):
    def test_examples_parse_and_match_their_documented_role(self):
        self.assertEqual(sorted(p.name for p in EXAMPLES.glob("*.md")), sorted(EXPECTED))
        for name, mode in EXPECTED.items():
            with self.subTest(plan=name):
                plan = parse_plan((EXAMPLES / name).read_bytes())
                self.assertEqual(plan.mode, mode)
                self.assertEqual(plan.experiment_id, Path(name).stem)
                self.assertEqual(plan.campaign, "my_campaign")
                self.assertEqual((plan.solver_model, plan.solver_effort, plan.model, plan.effort),
                                 ("gpt-6-luna", "high", "gpt-6-sol", "high"))
                self.assertEqual({k for k, v in plan.allowed_changes.items() if v}, set(IMPLEMENTED_CHANGES))
                self.assertEqual(plan.evaluation["mode"], "full")
                self.assertEqual(plan.hypothesis is not None, mode == "experiment")

    def test_workflow_links_every_example(self):
        text = (ROOT / "docs" / "WORKFLOW.md").read_text(encoding="utf-8")
        for name in EXPECTED:
            self.assertIn(f"examples/plans/{name}", text)


if __name__ == "__main__":
    unittest.main()
