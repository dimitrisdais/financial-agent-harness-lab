"""Deterministic helpers for the reference-review skill. No model calls.

    prepare  Split dataset records into a blind packet (what the solver sees: uid, question, paragraphs, tables)
             and a reveal packet (published answer, program and evidence annotations).
    check    Validate a consolidated reviews file against the release schema, the tag rules and the frozen
             scorer's reference parser.
    merge    Append each review to its original record. Original fields are kept unchanged.

    python -B skills/reference-review/scripts/review_packets.py prepare --data data/train.jsonl --limit 15 --out review_work
    python -B skills/reference-review/scripts/review_packets.py check --data data/train.jsonl --reviews review_work/reviews.json
    python -B skills/reference-review/scripts/review_packets.py merge --data new.jsonl --reviews review_work/reviews.json --out reviewed.jsonl
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))
from numerical_match import parse_reference  # noqa: E402
from financial_agent_harness_lab.run_format import prepare_inputs  # noqa: E402

REVIEW_FIELDS = ("status", "label_change", "answer", "unit", "reasoning", "alternatives")
ALTERNATIVE_FIELDS = {"answer", "unit", "assumption"}
LABEL_CHANGES = {"verified": {"unchanged", "corrected"}, "open": {"undecided"},
                 "mechanical_only": {"undecided"}, "not_reviewed": {"undecided"}}
REVEAL_FIELDS = ("answer", "program", "table_evidence", "text_evidence", "question_type")


def read_records(path):
    records = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    uids = [r["uid"] for r in records]
    if len(set(uids)) != len(uids):
        raise ValueError(f"{path}: repeated UIDs")
    return records


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def prepare(args):
    records = read_records(args.data)
    if args.uid:
        wanted = set(args.uid)
        records = [r for r in records if r["uid"] in wanted]
        missing = wanted - {r["uid"] for r in records}
        if missing:
            raise ValueError(f"UIDs not in {args.data}: {', '.join(sorted(missing))}")
    if args.limit:
        records = records[:args.limit]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    source = Path(args.data).name
    write_json(out / "blind.json", {"format": "reference-review-blind-v1", "source": source,
                                    "records": [prepare_inputs(r) for r in records]})
    write_json(out / "reveal.json", {"format": "reference-review-reveal-v1", "source": source,
                                     "records": [{"uid": r["uid"], **{k: r["qa"].get(k) for k in REVEAL_FIELDS}}
                                                 for r in records]})
    print(f"Prepared {len(records)} records: {out / 'blind.json'} (Pass A) and {out / 'reveal.json'} (Pass B only)")


def _number_problem(answer, unit):
    if not isinstance(answer, str) or not answer.strip():
        return "must be a non-empty numeric string"
    try:
        parse_reference(answer, unit)
    except ValueError as exc:
        return f"is not parseable by the scorer with unit {unit!r} ({exc})"
    return None


def review_problems(uid, review, record):
    """(errors, warnings) for one review against the release rules."""
    errors, warnings = [], []
    if not isinstance(review, dict) or tuple(sorted(review)) != tuple(sorted(REVIEW_FIELDS)):
        return [f"{uid}: review must have exactly the fields {', '.join(REVIEW_FIELDS)}"], []
    status, change, answer, unit = review["status"], review["label_change"], review["answer"], review["unit"]
    if status not in LABEL_CHANGES:
        return [f"{uid}: unknown status {status!r}"], []
    if change not in LABEL_CHANGES[status]:
        errors.append(f"{uid}: label_change {change!r} is not allowed with status {status}")
    if unit is not None and not isinstance(unit, str):
        errors.append(f"{uid}: unit must be a string or null")
    if status == "verified":
        problem = _number_problem(answer, unit)
        if problem:
            errors.append(f"{uid}: answer {problem}")
    elif answer is not None:
        errors.append(f"{uid}: answer must be null unless status is verified")
    if not isinstance(review["reasoning"], str) or (status != "not_reviewed" and not review["reasoning"].strip()):
        errors.append(f"{uid}: reasoning must be a non-empty string")
    alternatives = review["alternatives"]
    if not isinstance(alternatives, list):
        return errors + [f"{uid}: alternatives must be a list"], warnings
    for i, alt in enumerate(alternatives):
        if not isinstance(alt, dict) or set(alt) != ALTERNATIVE_FIELDS:
            errors.append(f"{uid}: alternative {i} must have exactly answer, unit and assumption")
            continue
        problem = _number_problem(alt["answer"], alt["unit"])
        if problem:
            errors.append(f"{uid}: alternative {i} answer {problem}")
        if not isinstance(alt["assumption"], str) or not alt["assumption"].strip():
            errors.append(f"{uid}: alternative {i} needs an assumption")
    if status == "open" and not alternatives:
        errors.append(f"{uid}: an open review needs at least one documented alternative (its only references)")
    if status == "mechanical_only" and alternatives:
        warnings.append(f"{uid}: mechanical_only alternatives are ignored by the scorer")
    if status == "verified" and not errors and record is not None:
        published = str(record["qa"]["answer"])
        same = same_number(answer, unit, published)
        if change == "unchanged" and not same:
            warnings.append(f"{uid}: 'unchanged', but the answer differs numerically from the published {published}")
        if change == "corrected" and same:
            warnings.append(f"{uid}: 'corrected', but the answer equals the published {published} up to "
                            "representation; use 'unchanged' when only the representation differs")
    return errors, warnings


def same_number(answer, unit, published):
    """True if the reviewed answer equals the published one exactly, allowing only a change of representation
    (scale word or percent vs ratio). Unlike the scorer, it ignores no sign and allows no rounding tolerance."""
    try:
        review, original = parse_reference(answer, unit), parse_reference(published, None)
    except ValueError:
        return False
    values = {review.value, review.value.scaleb(review.scale)}
    targets = {original.value, original.value.scaleb(2), original.value.scaleb(-2)}
    return any(v == t for v in values for t in targets)


def check_reviews(reviews, records):
    by_uid = {r["uid"]: r for r in records}
    if not isinstance(reviews, dict) or not isinstance(reviews.get("records"), list):
        return ["reviews file must be a JSON object with a 'records' list"], []
    errors, warnings, seen = [], [], set()
    for entry in reviews["records"]:
        uid = entry.get("uid") if isinstance(entry, dict) else None
        if not isinstance(uid, str) or set(entry) != {"uid", "review"}:
            errors.append(f"record {uid!r}: must have exactly 'uid' and 'review'")
            continue
        if uid in seen:
            errors.append(f"{uid}: reviewed more than once")
        seen.add(uid)
        if uid not in by_uid:
            errors.append(f"{uid}: not in the dataset file")
        e, w = review_problems(uid, entry["review"], by_uid.get(uid))
        errors += e
        warnings += w
    return errors, warnings


def check(args):
    records = read_records(args.data)
    reviews = json.loads(Path(args.reviews).read_text(encoding="utf-8"))
    errors, warnings = check_reviews(reviews, records)
    for line in warnings:
        print("warning:", line)
    for line in errors:
        print("error:", line)
    count = len(reviews.get("records", [])) if isinstance(reviews, dict) else 0
    print(f"{count} reviews, {len(errors)} errors, {len(warnings)} warnings")
    return 1 if errors else 0


def merge(args):
    records = read_records(args.data)
    reviews = json.loads(Path(args.reviews).read_text(encoding="utf-8"))
    errors, _ = check_reviews(reviews, records)
    if errors:
        raise SystemExit("Reviews fail the check; run 'check' first:\n" + "\n".join(errors))
    by_uid = {e["uid"]: {k: e["review"][k] for k in REVIEW_FIELDS} for e in reviews["records"]}
    missing = [r["uid"] for r in records if r["uid"] not in by_uid and "review" not in r]
    if missing and not args.allow_unreviewed:
        raise SystemExit(f"{len(missing)} records have no review; pass --allow-unreviewed to mark them not_reviewed")
    lines = []
    for record in records:
        review = by_uid.get(record["uid"]) or record.get("review") or {
            "status": "not_reviewed", "label_change": "undecided", "answer": None, "unit": None,
            "reasoning": "", "alternatives": []}
        lines.append(json.dumps({**{k: v for k, v in record.items() if k != "review"}, "review": review},
                                ensure_ascii=False))
    Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {len(lines)} records to {args.out} ({len(by_uid)} reviewed in this file)")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("prepare", help="write blind.json and reveal.json")
    p.add_argument("--data", required=True)
    p.add_argument("--uid", action="append", help="review only these UIDs (repeatable)")
    p.add_argument("--limit", type=int, help="review only the first N records")
    p.add_argument("--out", required=True, help="working folder for the packets and pass outputs")
    c = commands.add_parser("check", help="validate a consolidated reviews file")
    c.add_argument("--data", required=True)
    c.add_argument("--reviews", required=True)
    m = commands.add_parser("merge", help="append reviews to the original records")
    m.add_argument("--data", required=True)
    m.add_argument("--reviews", required=True)
    m.add_argument("--out", required=True)
    m.add_argument("--allow-unreviewed", action="store_true")
    args = parser.parse_args(argv)
    return {"prepare": prepare, "check": check, "merge": merge}[args.command](args) or 0


if __name__ == "__main__":
    raise SystemExit(main())
