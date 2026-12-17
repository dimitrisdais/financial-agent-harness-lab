"""Structured-output schemas, schema validation, citation checks and hypothesis support rules."""
import json
import re

from .citecheck import QUOTE_MAX, QUOTE_MIN, check_file, lines, read_utf8, relative_file, resolve_pointer, strings

# Ported from the multihiertt-error-analysis skill, plus the design's priority mechanisms.
CATEGORIES = (
    "wrong_source_selection", "wrong_value_extraction", "question_interpretation", "period_selection",
    "scope_or_denominator", "calculation_plan", "missing_step", "arithmetic", "units_scaling_rounding",
    "tool_execution_failure", "output_format_or_scorer", "reference_ambiguity", "insufficient_evidence",
    "redundant_work",
)
VERDICTS = ("correct", "incorrect", "disputed", "unknown")
# Encoding damage: U+FFFD (bytes decoded with the wrong code page) and UTF-8 read as cp1252 ("â€œ", "Ã©").
CORRUPTION = re.compile(r"\ufffd|\u00e2\u20ac|\u00c3[\u0080-\u00bf]|\u00c2[\u00a0-\u00bf]")
LIMITS = {"string": 6000, "quote_min": QUOTE_MIN, "quote_max": QUOTE_MAX, "citations": 12, "array": 60}
CHECKER_VERSION = "citation-check-v2"  # v1: no deterministic corrections


def _nullable(kind, **extra):
    return {"type": [kind, "null"], **extra}


def _object(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


CITATION = _object({"path": {"type": "string"}, "line": _nullable("integer"),
                    "json_pointer": _nullable("string"), "quote": {"type": "string"}})
RUN_DIAGNOSIS = _object({
    "run_id": {"type": "string"},
    "diagnosis_verdict": {"type": "string", "enum": list(VERDICTS)},
    "primary_category": {"type": ["string", "null"], "enum": [*CATEGORIES, None]},
    "secondary_categories": {"type": "array", "items": {"type": "string", "enum": list(CATEGORIES)}},
    "cause_basis": {"type": "string", "enum": ["observed", "inferred", "unknown", "not_applicable"]},
    "mechanism": {"type": "string"},
    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
    "citations": {"type": "array", "items": CITATION},
})
UID_FINDING_SCHEMA = _object({
    "uid": {"type": "string"},
    "reference_assessment": _object({"status": {"type": "string", "enum": ["verified", "questionable", "unresolved"]},
                                     "note": {"type": "string"}}),
    "runs": {"type": "array", "items": RUN_DIAGNOSIS},
    "paired_explanation": {"type": "string"},
    "generalizable_lesson": _nullable("string"),
    "embedded_instructions_observed": {"type": "array", "items": {"type": "string"}},
})
SYNTHESIS_SCHEMA = _object({
    "taxonomy": {"type": "array", "items": _object({
        "name": {"type": "string"}, "base_category": {"type": "string", "enum": list(CATEGORIES)},
        "description": {"type": "string"}, "uids": {"type": "array", "items": {"type": "string"}},
        "run_ids": {"type": "array", "items": {"type": "string"}}, "prevalence_note": {"type": "string"}})},
    "hypotheses": {"type": "array", "items": _object({
        "id": {"type": "string"}, "title": {"type": "string"}, "mechanism": {"type": "string"},
        "supporting_uids": {"type": "array", "items": {"type": "string"}},
        "evidence_refs": {"type": "array", "items": _object({"uid": {"type": "string"}, "run_id": {"type": "string"},
                                                             "note": {"type": "string"}})},
        "proposed_change": {"type": "string"},
        "change_target": {"type": "string", "enum": ["harness_prompt", "task_instructions"]},
        "predicted_fix_uids": {"type": "array", "items": {"type": "string"}},
        "counterexample_uids": {"type": "array", "items": {"type": "string"}},
        "regression_risk": {"type": "string"},
        "evaluation_cohort": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]}})},
    "limitations": {"type": "array", "items": {"type": "string"}},
    "summary_markdown": {"type": "string"},
    "embedded_instructions_observed": {"type": "array", "items": {"type": "string"}},
})

TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}


def _type_ok(value, kind):
    if kind == "integer":
        return type(value) is int
    if kind == "number":
        return type(value) in (int, float)
    return isinstance(value, TYPES[kind])


def validate(schema, value, path="$"):
    """Validate the subset of JSON Schema used above; returns a list of error strings."""
    errors = []
    kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    if not any(_type_ok(value, k) for k in kinds):
        return [f"{path}: expected {'/'.join(kinds)}"]
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: value not in enum")
    if isinstance(value, str) and len(value) > LIMITS["string"]:
        errors.append(f"{path}: string longer than {LIMITS['string']}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing {key}")
        if schema.get("additionalProperties") is False:
            errors += [f"{path}: unexpected {k}" for k in value if k not in props]
        for key, sub in props.items():
            if key in value:
                errors += validate(sub, value[key], f"{path}.{key}")
    if isinstance(value, list):
        if len(value) > LIMITS["array"]:
            errors.append(f"{path}: more than {LIMITS['array']} items")
        for i, item in enumerate(value):
            errors += validate(schema["items"], item, f"{path}[{i}]")
    return errors


def _fields(value, path="$"):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _fields(item, f"{path}.{key}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _fields(item, f"{path}[{i}]")


def scope_text(staging, scopes):
    """All staged text the call could read, raw and with JSON string escapes decoded."""
    parts = []
    for scope in scopes:
        for path in sorted((staging / scope).rglob("*")):
            if not path.is_file():
                continue
            try:
                text = read_utf8(path)
            except UnicodeDecodeError:
                continue  # never substitute characters: that would make U+FFFD look source-supported
            parts.append(text)
            for chunk in (text, *text.splitlines()) if path.suffix in (".json", ".jsonl") else ():
                try:
                    parts.extend(strings(json.loads(chunk)))
                except ValueError:
                    pass
    return "\n".join(parts)


def corrupted_text(finding, source_text, checked_citations=()):
    """Encoding damage in model output.

    A citation quote is damaged when it fails exact matching and carries a marker (its own location
    decides, not other files: solver traces may legitimately contain U+FFFD). Other text is damaged when
    it carries a marker that no staged source in the call's scope contains.
    """
    damaged = [{"field": f"citation {c['path']} ({c['run_id']})", "marker": marker}
               for c in checked_citations if not c["verified"]
               for marker in sorted(set(CORRUPTION.findall(c["quote"])))]
    damaged += [{"field": field, "marker": marker}
                for field, text in _fields(finding) if not re.search(r"\.citations\[\d+\]\.quote$", field)
                for marker in sorted(set(CORRUPTION.findall(text))) if marker not in source_text]
    return damaged


def check_citation(staging, scopes, citation):
    """Return (ok, reason). `scopes` are staging-relative POSIX prefixes the call could read."""
    path = citation["path"].replace("\\", "/")
    try:
        file = relative_file(staging, path)
    except ValueError:
        return False, "path must be staging-relative"
    if not any(path == s.rstrip("/") or path.startswith(s.rstrip("/") + "/") for s in scopes):
        return False, "path outside the call's read scope"
    return check_file(file, citation["line"], citation["json_pointer"], citation["quote"])


def _pointer_candidates(staging, citation):
    """A pointer that does not resolve, with leading segments dropped (/qa/review/reasoning -> /review/reasoning)."""
    pointer = citation["json_pointer"]
    if citation["line"] is not None or not pointer or not pointer.startswith("/"):
        return []
    try:
        resolve_pointer(json.loads(read_utf8(relative_file(staging, citation["path"]))), pointer)
        return []  # it resolves: the quote is simply not there, which is not a locator slip
    except (KeyError, ValueError, OSError):
        pass
    tokens = pointer[1:].split("/")
    return [("json_pointer_prefix", {**citation, "json_pointer": "/" + "/".join(tokens[k:])})
            for k in range(1, len(tokens))]


def _unique_members(pairs):
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate keys")  # a dict would silently drop one of them
    return dict(pairs)


def _serialization_candidates(staging, citation):
    """A .jsonl quote re-serialized with spaces ('"key": "value"') instead of the file's compact bytes."""
    line = citation["line"]
    if line is None or line < 1 or citation["json_pointer"] is not None or not citation["path"].endswith(".jsonl"):
        return []
    try:
        members = json.loads("{" + citation["quote"] + "}", object_pairs_hook=_unique_members)
        raw = lines(read_utf8(relative_file(staging, citation["path"])))[line - 1]
    except (ValueError, OSError, IndexError):
        return []
    if not members:
        return []
    forms = {json.dumps(members, ensure_ascii=ascii, separators=(",", ":"))[1:-1] for ascii in (False, True)}
    found = [form for form in forms if raw.count(form) == 1]
    return [("jsonl_compact_serialization", {**citation, "quote": found[0]})] if len(found) == 1 else []


def correct_citation(staging, scopes, citation):
    """Deterministic repair of a failed citation, or None.

    Only two slips observed in live runs are repaired, and only when the result is unambiguous: exactly one
    candidate, which then passes the unchanged strict check. The quoted content is never changed except to
    restore the file's own byte-exact serialization of the same JSON members. Lengths, invented characters
    and line numbers are never repaired: their intended location cannot be recovered from the source alone.
    """
    passing = [(rule, fixed) for rule, fixed in _pointer_candidates(staging, citation) +
               _serialization_candidates(staging, citation) if check_citation(staging, scopes, fixed)[0]]
    return passing[0] if len(passing) == 1 else None


def assess_finding(finding, uid, runs, staging, scopes, census_row, schema=UID_FINDING_SCHEMA):
    """Structural checks (raise), citation verification and encoding-damage detection (status).

    established: every citation verified; unverified: some citation failed or is missing;
    needs_regeneration: the output contains encoding damage absent from the sources, so it is not
    judged and the UID must be reviewed again.
    """
    errors = validate(schema, finding)
    if errors:
        raise ValueError("; ".join(errors[:8]))
    if finding["uid"] != uid:
        raise ValueError(f"finding UID {finding['uid']} differs from requested {uid}")
    if sorted(r["run_id"] for r in finding["runs"]) != sorted(runs):
        raise ValueError("finding must diagnose each plan run exactly once")
    citations, corrections, disagreements, complete = [], [], [], True
    for diagnosis in finding["runs"]:
        if not diagnosis["citations"] or len(diagnosis["citations"]) > LIMITS["citations"]:
            complete = False
        for index, citation in enumerate(diagnosis["citations"]):
            ok, reason = check_citation(staging, scopes, citation)
            fix = None if ok else correct_citation(staging, scopes, citation)
            if fix:
                # The finding keeps the model's original citation; the assessment records both.
                rule, fixed = fix
                corrections.append({"run_id": diagnosis["run_id"], "citation_index": index, "rule": rule,
                                    "original": citation, "original_reason": reason, "corrected": fixed})
                citations.append({"run_id": diagnosis["run_id"], **fixed, "verified": True,
                                  "reason": f"verified after deterministic correction ({rule})"})
                continue
            citations.append({"run_id": diagnosis["run_id"], **citation, "verified": ok, "reason": reason})
        scorer = census_row["runs"][diagnosis["run_id"]]["reviewed_correct"]
        agent = diagnosis["diagnosis_verdict"]
        if (agent == "correct" and not scorer) or (agent == "incorrect" and scorer):
            disagreements.append({"run_id": diagnosis["run_id"], "scorer_reviewed_correct": scorer,
                                  "agent_verdict": agent})
    verified = complete and all(c["verified"] for c in citations)
    corrupted = corrupted_text(finding, scope_text(staging, scopes), citations)
    status = "needs_regeneration" if corrupted else "established" if verified else "unverified"
    return {"status": status, "corrupted_text": corrupted, "citations": citations,
            "invalid_citations": [c for c in citations if not c["verified"]],
            "missing_citations": not complete, "scorer_disagreements": disagreements,
            "corrections": corrections, "checker_version": CHECKER_VERSION}


def assess_synthesis(output, max_hypotheses, established, reviewed, matched, runs):
    errors = validate(SYNTHESIS_SCHEMA, output)
    if errors:
        raise ValueError("; ".join(errors[:8]))
    hypotheses = output["hypotheses"]
    if len(hypotheses) > max_hypotheses:
        raise ValueError(f"{len(hypotheses)} hypotheses exceed the plan limit {max_hypotheses}")
    if len({h["id"] for h in hypotheses}) != len(hypotheses):
        raise ValueError("hypothesis IDs must be unique")
    for h in hypotheses:
        if not h["supporting_uids"]:
            raise ValueError(f"{h['id']}: no supporting UIDs")
        unsupported = set(h["supporting_uids"]) - established
        if unsupported:
            raise ValueError(f"{h['id']}: supporting UIDs lack established findings: {sorted(unsupported)}")
        if {r["uid"] for r in h["evidence_refs"]} - established:
            raise ValueError(f"{h['id']}: evidence references must point to established findings")
        if {r["run_id"] for r in h["evidence_refs"]} - set(runs):
            raise ValueError(f"{h['id']}: unknown run in evidence references")
        outside = (set(h["predicted_fix_uids"]) | set(h["counterexample_uids"]) | set(h["evaluation_cohort"])) - matched
        if outside:
            raise ValueError(f"{h['id']}: UIDs outside the matched Train set: {sorted(outside)}")
    for entry in output["taxonomy"]:
        if set(entry["uids"]) - reviewed:
            raise ValueError(f"taxonomy '{entry['name']}' cites UIDs without deep review")
        if set(entry["run_ids"]) - set(runs):
            raise ValueError(f"taxonomy '{entry['name']}' names unknown runs")
    return output
