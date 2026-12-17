"""Offline tests of the reference-review skill helper: packets, checks and merge against the published dataset."""
import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("review_packets",
                                              ROOT / "skills" / "reference-review" / "scripts" / "review_packets.py")
rp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rp)
TRAIN = ROOT / "data" / "train.jsonl"


class ReferenceReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records = rp.read_records(TRAIN)
        cls.reviews = {"records": [{"uid": r["uid"], "review": r["review"]} for r in cls.records]}

    def test_published_reviews_pass_the_check(self):
        errors, warnings = rp.check_reviews(self.reviews, self.records)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_merge_reproduces_the_published_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "bare.jsonl"
            bare.write_text("".join(json.dumps({k: v for k, v in r.items() if k != "review"}, ensure_ascii=False)
                                    + "\n" for r in self.records), encoding="utf-8")
            reviews = Path(tmp) / "reviews.json"
            reviews.write_text(json.dumps(self.reviews), encoding="utf-8")
            out = Path(tmp) / "merged.jsonl"
            rp.main(["merge", "--data", str(bare), "--reviews", str(reviews), "--out", str(out)])
            self.assertEqual(rp.read_records(out), self.records)

    def test_blind_packet_holds_only_the_solver_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            rp.main(["prepare", "--data", str(TRAIN), "--limit", "3", "--out", tmp])
            blind = json.loads((Path(tmp) / "blind.json").read_text(encoding="utf-8"))["records"]
            reveal = json.loads((Path(tmp) / "reveal.json").read_text(encoding="utf-8"))["records"]
        self.assertEqual([list(r) for r in blind], [["uid", "question", "paragraphs", "tables"]] * 3)
        text = json.dumps(blind)
        self.assertNotIn('"answer"', text)
        self.assertNotIn('"program"', text)
        self.assertEqual([r["answer"] for r in reveal], [r["qa"]["answer"] for r in self.records[:3]])

    def test_rule_violations_are_errors(self):
        record = self.records[0]

        def errors(**change):
            review = {**copy.deepcopy(record["review"]), **change}
            return rp.check_reviews({"records": [{"uid": record["uid"], "review": review}]}, self.records)[0]

        self.assertTrue(errors(answer=None))                                    # verified needs an answer
        self.assertTrue(errors(label_change="undecided"))                       # not allowed with verified
        self.assertTrue(errors(status="open", label_change="undecided", answer=None, alternatives=[]))
        self.assertTrue(errors(unit="furlongs per fortnight squared"))          # scorer cannot parse it
        self.assertTrue(errors(answer="2,207.201 million"))                     # not a plain numeric string
        self.assertFalse(errors())
        duplicate = {"records": [{"uid": record["uid"], "review": record["review"]}] * 2}
        self.assertTrue(rp.check_reviews(duplicate, self.records)[0])

    def test_label_change_warnings(self):
        record = next(r for r in self.records if r["review"]["label_change"] == "unchanged")
        review = {**record["review"], "label_change": "corrected"}
        warnings = rp.check_reviews({"records": [{"uid": record["uid"], "review": review}]}, self.records)[1]
        self.assertTrue(any("representation" in w for w in warnings))


if __name__ == "__main__":
    unittest.main()
