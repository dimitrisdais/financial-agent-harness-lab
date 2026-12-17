"""Citation locator and quote check shared by the controller and the analysis agent.

The controller verifies citations with these functions, and the same file is staged read-only as
shared/tools/citecheck.py so the agent can show exact locators and check its citations before answering.
Standard library only, no package imports: the staged copy must run on its own.

    python -X utf8 -B citecheck.py show <path> [--pointer P | --line N]
    python -X utf8 -B citecheck.py check < citations.json

Paths are relative to the staging root (two folders above this file in staging).
"""
import json
from pathlib import Path, PurePosixPath
import re
import sys

QUOTE_MIN, QUOTE_MAX = 3, 400


def normalize(text):
    return re.sub(r"\s+", " ", text).strip()


def strings(value):
    """Every decoded string inside a JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def read_utf8(path):
    """Strict UTF-8 (optional BOM). Raises UnicodeDecodeError instead of substituting characters."""
    return Path(path).read_bytes().decode("utf-8-sig")


def resolve_pointer(document, pointer):
    """RFC 6901 JSON pointer; list indexes are 0-based. Raises KeyError when it does not resolve."""
    if pointer == "":
        return document
    if not pointer.startswith("/"):
        raise KeyError("JSON pointer must start with '/'")
    current = document
    for token in pointer[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, list):
            if not token.isdigit() or int(token) >= len(current):
                raise KeyError(f"index {token} out of range")
            current = current[int(token)]
        elif isinstance(current, dict):
            if token not in current:
                raise KeyError(f"missing key {token}")
            current = current[token]
        else:
            raise KeyError("pointer passes through a scalar")
    return current


def lines(text):
    """Line N of a file is lines(text)[N - 1]."""
    return text.splitlines()


def target_text(text, line, pointer):
    """The text a quote must occur in: the raw location plus every decoded string inside it."""
    if line is not None and pointer is not None:
        raise KeyError("give a line or a JSON pointer, not both")
    if line is not None:
        rows = lines(text)
        if not 1 <= line <= len(rows):
            raise KeyError(f"line {line} outside 1..{len(rows)}")
        raw = rows[line - 1]
        try:
            return raw + " " + " ".join(strings(json.loads(raw)))
        except ValueError:
            return raw
    if pointer is not None:
        value = resolve_pointer(json.loads(text), pointer)
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False) + " " + " ".join(strings(value))
    try:
        return text + " " + " ".join(strings(json.loads(text)))
    except ValueError:
        return text


def check_file(file, line, pointer, quote):
    """Return (ok, reason) for a quote at a location in one file. Exact characters; only whitespace runs
    are collapsed (JSON and console line wrapping)."""
    if not Path(file).is_file():
        return False, "file does not exist"
    quote = normalize(quote)
    if not QUOTE_MIN <= len(quote) <= QUOTE_MAX:
        return False, f"quote must be {QUOTE_MIN}-{QUOTE_MAX} characters"
    try:
        text = read_utf8(file)
    except UnicodeDecodeError:
        return False, "cited file is not valid UTF-8"
    try:
        target = target_text(text, line, pointer)
    except (KeyError, ValueError) as exc:
        return False, f"locator does not resolve: {exc}"
    if quote in normalize(target):
        return True, "verified"
    return False, "quote not found at the cited location"


def relative_file(root, path):
    pure = PurePosixPath(path.replace("\\", "/"))
    if pure.is_absolute() or ".." in pure.parts or ":" in path:
        raise ValueError("path must be staging-relative")
    return Path(root).joinpath(*pure.parts)


def _leaves(value, pointer=""):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, f"{pointer}/{key.replace('~', '~0').replace('/', '~1')}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _leaves(item, f"{pointer}/{i}")
    else:
        yield pointer, value


def show(root, path, pointer=None, line=None, out=sys.stdout):
    """Print exact locators: `<pointer> = <value>` for .json, `L<n> <pointer inside the line> = <value>` for
    .jsonl (decoded values, quotable as printed), numbered raw lines for other files."""
    file = relative_file(root, path)
    text = read_utf8(file)
    if file.suffix == ".json":
        document = json.loads(text)
        base = pointer or ""
        for leaf, value in _leaves(resolve_pointer(document, base), base):
            print(f"{leaf} = {value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}", file=out)
        return
    for number, raw in enumerate(lines(text), 1):
        if line is not None and number != line:
            continue
        try:
            event = json.loads(raw) if file.suffix == ".jsonl" else None
        except ValueError:
            event = None
        if event is None:
            print(f"L{number}: {raw}", file=out)
            continue
        for leaf, value in _leaves(event):
            print(f"L{number} {leaf} = {value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}",
                  file=out)


def check_many(root, citations, out=sys.stdout):
    failures = 0
    for i, c in enumerate(citations):
        try:
            ok, reason = check_file(relative_file(root, c["path"]), c.get("line"), c.get("json_pointer"), c["quote"])
        except (KeyError, TypeError, ValueError) as exc:
            ok, reason = False, f"malformed citation: {exc}"
        failures += not ok
        print(f"[{i}] {'OK' if ok else 'FAIL: ' + reason} | {c.get('path')} line={c.get('line')} "
              f"pointer={c.get('json_pointer')}", file=out)
    print(f"{len(citations) - failures} passed, {failures} failed", file=out)
    return failures


def main(argv):
    root = Path(__file__).resolve().parents[2]
    if len(argv) >= 2 and argv[0] == "show":
        pointer = argv[argv.index("--pointer") + 1] if "--pointer" in argv else None
        line = int(argv[argv.index("--line") + 1]) if "--line" in argv else None
        show(root, argv[1], pointer, line)
        return 0
    if argv[:1] == ["check"]:
        citations = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        return 1 if check_many(root, citations if isinstance(citations, list) else [citations]) else 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
