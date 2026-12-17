import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import score
sys.path.insert(0, str(ROOT / "src"))
from financial_agent_harness_lab.optimizer import campaign as camp, evaluation
from financial_agent_harness_lab.run_format import PAYLOAD_FIELDS, prepare_inputs

# SHA-256 of the ordered solver-payload fingerprints of all 120 questions (Train, then Validation, in dataset
# order). The published experiments were run on exactly these payloads; a change in the dataset or in
# prepare_inputs changes it.
PAYLOAD_FINGERPRINTS = "e0c8934526716f1d061d255f42faf1b2f5f9b1d7eb4ab9d6a620ca0ee8b4c73b"


class ReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = score.load_dataset()

    def test_rounding_units_format_and_lists(self):
        cases = [
            ("4651", "4651.14805", None, True),
            ("4652", "4651.14805", None, False),
            ("743.24", "743.2", "thousand barrels", True),
            ("743.26", "743.2", "thousand barrels", False),
            ("3.8 mph", "3.8", "mph", True),
            ("3.8 km/h", "3.8", "mph", False),
            ("67.95% (2014–2015, using 2014 as the baseline)", "0.67951", "ratio", True),
            ("Decreased by 16.8", "-16.8", "USD million", True),
            ("-16.8 million (an increase)", "-16.8", "USD million", False),
            ("[3149, 2536, 1995]", "7680", "million", False),
        ]
        for answer, target, unit, expected in cases:
            with self.subTest(answer=answer):
                candidate = {"answer": target, "unit": unit, "kind": "primary"}
                accepted = [(candidate, score.parse_reference(target, unit))]
                self.assertEqual(score.compare(answer, accepted)["correct"], expected)

    def test_solver_payloads_are_unchanged(self):
        checks = []
        for split in score.SPLITS:
            for key in (k for k in self.data if k[0] == split):
                payload = prepare_inputs(self.data[key])
                self.assertEqual(set(payload), set(PAYLOAD_FIELDS))
                checks.append((*key, score.digest(json.dumps(payload, ensure_ascii=False, indent=2).encode())))
        self.assertEqual(len(checks), 120)
        self.assertEqual(score.digest(score.encode(checks)), PAYLOAD_FINGERPRINTS)

    def test_default_baseline_and_reference_campaigns_are_consistent(self):
        self.assertEqual(camp.solver_problems(camp.DEFAULT_SOLVER), [])
        for name in camp.list_references():
            self.assertEqual(camp.reference(name).check(), [], name)
        default = camp.Campaign("default", ROOT)  # the repository root has the campaign solver layout
        prompt, _, schema = evaluation.solver_material(default, camp.SEED_HARNESS)
        self.assertIn(b'Python executable at "<PYTHON_EXE>"', prompt)
        self.assertEqual(set(json.loads(schema)["required"]), {"answer", "brief_work"})


if __name__ == "__main__":
    unittest.main()
