"""Validate released evidence and its linkage to saved predictions without source archives."""
import hashlib
import json
from pathlib import PurePosixPath
import re


PRIVATE_TEXT = re.compile(
    r'(?i)(?<!\w)[a-z]:(?:\\+|/)[^\s"<>;|]+|(?<!\w)/(?:Users|home|var/tmp|tmp|mnt/[a-z])/'
    r'|\b(?:sk-[a-z0-9_-]{20,}|gh[pousr]_[a-z0-9_]{25,}|github_pat_[a-z0-9_]{20,}'
    r'|AKIA[A-Z0-9]{16}|eyJ[a-z0-9_-]{10,}\.eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,})\b'
    r'|-----BEGIN [A-Z ]*PRIVATE KEY-----|\bBearer [a-z0-9_.-]{24,}'
    r'|(?<![a-z0-9._%+-])[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b|https?://(?:[^/\s"@]+@|localhost[/:]|127\.0\.0\.1[/:])'
)
TASK_FILES = ("task.json","AGENTS.md","answer.schema.json","invocation.json","stderr.txt","codex_events.jsonl")
DIGEST = re.compile(r"[0-9a-f]{64}")


def read(path):
    return json.loads(path.read_bytes())


def package_path(root, relative):
    pure = PurePosixPath(relative)
    if not pure.parts or pure.is_absolute() or ".." in pure.parts or "\\" in relative or ":" in relative:
        raise ValueError(f"{root.name}: invalid evidence reference {relative}")
    path = root.joinpath(*pure.parts)
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"{root.name}: evidence escapes package")
    return path


def verify_hash(folder, relative, artifact):
    path = package_path(folder,relative)
    if not DIGEST.fullmatch(artifact["original_sha256"]):
        raise ValueError(f"{relative}: invalid original hash")
    if artifact["status"]=="withheld":
        if path.exists() or not artifact.get("categories"):
            raise ValueError(f"{relative}: invalid withheld indicator")
        return None
    if not path.is_file():
        raise ValueError(f"{relative}: evidence file missing")
    contents = path.read_bytes()
    if hashlib.sha256(contents).hexdigest()!=artifact["sha256"]:
        raise ValueError(f"{relative}: evidence checksum mismatch")
    if artifact["status"]=="exact":
        if artifact["original_sha256"]!=artifact["sha256"] or artifact["substitutions"]:
            raise ValueError(f"{relative}: exact evidence differs from original")
    elif artifact["status"]!="sanitized" or not artifact["substitutions"]:
        raise ValueError(f"{relative}: missing transformation summary")
    if PRIVATE_TEXT.search(contents.decode("utf-8-sig")):
        raise ValueError(f"{relative}: publication-sensitive text marker")
    return path

