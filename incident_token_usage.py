"""Read token usage for a completed incident-analysis turn from a local Codex log."""

import argparse
import json
from pathlib import Path
from uuid import UUID


FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "total_tokens")


def turn_usage(log, turn_id):
    latest = dict.fromkeys(FIELDS, 0)
    active_turn = None
    before = None
    with log.open(encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("type") != "event_msg":
                continue
            payload = event.get("payload", {})
            event_type = payload.get("type")
            if event_type == "task_started":
                active_turn = payload.get("turn_id")
                before = latest
            elif event_type == "token_count":
                total = (payload.get("info") or {}).get("total_token_usage")
                if total and all(type(total.get(key)) is int for key in FIELDS):
                    latest = {key: total[key] for key in FIELDS}
            elif event_type == "task_complete" and active_turn == payload.get("turn_id"):
                if before is not None and (turn_id is None or active_turn == turn_id):
                    used = {key: latest[key] - before[key] for key in FIELDS}
                    used["uncached_input_tokens"] = used["input_tokens"] - used["cached_input_tokens"]
                    if any(count < 0 for count in used.values()) or not used["total_tokens"]:
                        raise ValueError("No reliable token usage for the completed turn")
                    if used["total_tokens"] != used["input_tokens"] + used["output_tokens"]:
                        raise ValueError("Inconsistent token totals for the completed turn")
                    return {"turn_id": active_turn, **used}
                active_turn = None
                before = None
    raise ValueError("Completed turn not found")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("thread_id", type=UUID)
    parser.add_argument("--turn-id", type=UUID, help="By default, use the first completed turn")
    parser.add_argument("--sessions-dir", type=Path, default=Path.home() / ".codex" / "sessions")
    args = parser.parse_args()
    try:
        logs = list(args.sessions_dir.rglob(f"rollout-*-{args.thread_id}.jsonl"))
        if len(logs) != 1:
            raise ValueError("Expected one local Codex log for the incident thread")
        result = turn_usage(logs[0], str(args.turn_id) if args.turn_id else None)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
