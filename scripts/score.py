"""Evaluate saved answers locally with the public scoring-v1 contract."""
from pathlib import Path
import argparse
import hashlib
import json
import re
from tempfile import NamedTemporaryFile

from numerical_match import numeric_match, parse_answer, parse_reference

ROOT = Path(__file__).resolve().parents[1]
SPLITS = ("train", "validation")
INPUTS = {
    "data/train.jsonl": "a9aebde9a005e59275a47252ec93e782ccae07f9a4daf4f1c2ca4dd6b0294423",
    "data/validation.jsonl": "ab047c023cf5e7a1bd0fb0fbe664de4e6ee6fcd565884329c2b1905bec4f5a15",
}
MODES = ("original", "reviewed")
POLICY = {
    "ratio_absolute_tolerance": "0.0005", "quantity_absolute_tolerance": "0.01",
    "ratio_max_display_rounding": "0.005", "typed_quantity_max_rounding": "0.5",
    "allow_opposite_signs": True, "allow_single_bare_percent_conversion": True,
    "allow_explicit_magnitude_conversion": True, "max_reference_rounding": "0.05",
}
REVIEW_FIELDS = {"status", "label_change", "answer", "unit", "reasoning", "alternatives"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def rows(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def stable_write(path, data):
    if path.is_file() and path.read_bytes() == data:
        return
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(data)
        temporary = Path(handle.name)
    temporary.replace(path)


def index(items, fields):
    output = {tuple(row[field] for field in fields): row for row in items}
    if len(output) != len(items):
        raise ValueError(f"Duplicate records for {fields}")
    return output


def references(record, mode):
    review = record["review"]
    status = review["status"]
    published = {"answer": str(record["qa"]["answer"]), "unit": None, "kind": "published"}
    if mode == "original" or status == "mechanical_only":
        refs = [published]
    elif status in ("verified", "open"):
        refs = [{"answer": review["answer"], "unit": review["unit"], "kind": "primary"}] if status == "verified" else []
        refs += [{**alt, "kind": "alternative"} for alt in review["alternatives"]]
    else:
        raise ValueError(f"No reviewed target for {record['uid']}")
    if not refs:
        raise ValueError(f"No accepted reference for {record['uid']}")
    return [(ref, parse_reference(ref["answer"], ref["unit"])) for ref in refs]


def load_dataset():
    result = {}
    seen = set()
    for split in SPLITS:
        name = f"data/{split}.jsonl"
        path = ROOT / name
        if digest(path.read_bytes()) != INPUTS[name]:
            raise ValueError(f"Dataset checksum mismatch: {name}")
        batch = rows(path)
        if len(batch) != 60:
            raise ValueError(f"Unexpected {split} record count")
        for record in batch:
            uid = record["uid"]
            if not re.fullmatch(r"[a-f0-9]{32}", uid) or uid in seen:
                raise ValueError(f"Repeated or malformed UID: {uid}")
            seen.add(uid)
            if set(record["review"]) != REVIEW_FIELDS:
                raise ValueError(f"Incorrect review schema: {uid}")
            for mode in MODES:
                references(record, mode)
            result[(split, uid)] = record
    return result


def compare(answer, accepted):
    if isinstance(answer, str) and answer.strip().upper() == "UNRESOLVED":
        return {"correct": False, "match": "abstained"}
    try:
        prediction = parse_answer(answer)
    except ValueError as exc:
        return {"correct": False, "match": "invalid", "reason": str(exc)}
    matches = []
    order = {"unqualified_reference": 1, "explicit_unit_conversion": 1, "percent_conversion": 3,
             "sign_ignored": 4, "rounding": 5, "display_rounding": 5}
    for pos, (entry, ref) in enumerate(accepted):
        for transformations in numeric_match(prediction, ref, POLICY):
            priority = max((order[change] for change in transformations), default=0)
            if entry["kind"] == "alternative":
                priority = max(priority, 2)
            matches.append((priority, len(transformations), pos, transformations, entry))
    if not matches:
        return {"correct": False, "match": "no_numeric_match"}
    _, _, _, changes, ref = min(matches, key=lambda match: match[:4])
    if ref["kind"] == "alternative":
        changes = ("alternative",) + changes
    return {"correct": True, "match": changes[0] if changes else "exact",
            "reference": ref, "transformations": list(changes)}


def evaluate(folder, dataset, check_recorded=False):
    manifest = read(folder / "manifest.json")
    if manifest["dataset_sha256"] != INPUTS:
        raise ValueError(f"{folder.name}: inconsistent dataset hashes")
    return evaluate_selection(folder.name, manifest, rows(folder / "results.jsonl"), dataset, check_recorded)


def evaluate_selection(name, manifest, predictions, dataset, check_recorded=False):
    by_key = index(predictions, ("split", "uid"))
    selected = index(manifest["selection"], ("split", "uid"))
    if not selected or by_key.keys() != selected.keys() or not selected.keys() <= dataset.keys():
        raise ValueError(f"{name}: expected one answer for each frozen selection UID")
    counts = {split: {"questions": 0, "original": 0, "reviewed": 0} for split in SPLITS}
    details = []
    for key in selected:
        record = dataset[key]
        split, uid = key
        answer = by_key[key]
        batch = selected[key].get("batch")
        if (answer.get("batch") != batch or not isinstance(answer.get("answer"), str)
                or (batch is not None and (not isinstance(batch, str) or not re.fullmatch(r"batch-[1-9][0-9]*", batch)))):
            raise ValueError(f"{name}/{uid}: invalid answer or batch label")
        clarification = answer.get("scoring_answer")
        if clarification is not None and (not isinstance(clarification, str) or not answer.get("representation_note")):
            raise ValueError(f"{name}/{uid}: undocumented representation clarification")
        row = {"uid": uid, "split": split, "answer": answer["answer"]}
        if batch is not None:
            row["batch"] = batch
        counts[split]["questions"] += 1
        for mode in MODES:
            targets = references(record, mode)
            verdict = compare(answer["answer"], targets)
            if clarification is not None and not verdict["correct"]:
                clarified = compare(clarification, targets)
                if clarified["correct"]:
                    verdict = {**clarified, "scoring_answer": clarification, "representation_note": answer["representation_note"]}
            counts[split][mode] += verdict["correct"]
            if check_recorded and verdict["correct"] != answer.get(f"{mode}_correct"):
                raise ValueError(f"{name}/{uid}: {mode} stored verdict differs")
            row[mode] = verdict
        details.append(row)
    return {"policy": "scoring-v1", "reference_modes": counts}, details


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    batch = parser.add_mutually_exclusive_group(required=True)
    batch.add_argument("--run", type=Path, metavar="FOLDER", help="Score one complete run package folder")
    batch.add_argument("--verify-data", action="store_true", help="Verify the dataset checksums and schema")
    parser.add_argument("--check", action="store_true", help="Verify saved scores and verdicts without writing")
    parser.add_argument("--details", action="store_true", help="Print row-level verdicts as JSON")
    args = parser.parse_args()
    dataset = load_dataset()
    if args.verify_data:
        print("Verified reviewed-v1: 60 training and 60 validation records.")
        return
    folder = args.run
    if not (folder / "config.json").is_file():
        parser.exit(1, f"{folder}: not a run package folder.\n")
    if (folder/"evidence.json").is_file() and read(folder/"evidence.json").get("state")!="complete":
        parser.exit(1,f"{folder.name}: scoring requires a complete frozen selection.\n")
    result, details = evaluate(folder, dataset, args.check)
    saved = folder / "scores.json"
    if args.check:
        if read(saved) != result:
            raise ValueError(f"{folder.name}: stored scores differ")
    else:
        stable_write(saved, encode(result))
    if args.details:
        print(json.dumps({"run": folder.name, "questions": details}, ensure_ascii=False))
    else:
        print(folder.name, json.dumps(result["reference_modes"]))


if __name__ == "__main__":
    main()
