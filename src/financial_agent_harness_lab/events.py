"""Read Codex JSONL without interpreting or executing historical tool commands."""
from collections import Counter
import json

TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def summarize_events(path):
    kinds, totals = Counter(), Counter()
    count = errors = completed = usage_turns = command_outputs = 0
    terminal = None
    with path.open("rb") as stream:
        for line in stream:
            try:
                event = json.loads(line)
                terminal = event["type"]
            except (ValueError, KeyError, TypeError):
                errors += 1
                continue
            count += 1
            item = event.get("item")
            if isinstance(item, dict) and isinstance(item.get("type"), str):
                kinds[item["type"]] += 1
                if terminal == "item.completed" and item["type"] == "command_execution" and "aggregated_output" in item:
                    command_outputs += 1
            if terminal == "turn.completed":
                completed += 1
                usage = event.get("usage")
                if isinstance(usage, dict):
                    usage_turns += 1
                    for key in TOKEN_KEYS:
                        if type(usage.get(key)) is int:
                            totals[key] += usage[key]
    return {"event_count":count,"parse_errors":errors,"last_event":terminal,"completed_turns":completed,
            "usage_turns":usage_turns,"observable_items":dict(kinds),"command_outputs":command_outputs,
            "token_usage":dict(totals) if usage_turns else None}
