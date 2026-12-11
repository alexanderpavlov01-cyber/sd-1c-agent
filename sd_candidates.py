"""Read recent, unresolved tickets in the ServiceDesk 1C queue."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import runpy


DEFAULT_SKILL = Path.home() / ".agents" / "skills" / "service-desk-agent"
PAGE_SIZE = 100
TERMINAL_STATUS_IDS = {"1", "4", "7"}


def candidates(api, since_ms, group_id, *, group_field="id"):
    result = {}
    for start in range(1, 100 * PAGE_SIZE + 1, PAGE_SIZE):
        response = api.get("/api/v3/requests", {"input_data": json.dumps({"list_info": {
            "row_count": PAGE_SIZE,
            "start_index": start,
            "sort_field": "created_time",
            "sort_order": "desc",
            "search_criteria": [{"field": f"group.{group_field}", "value": group_id, "condition": "eq"}],
        }})})
        page = response["list_info"]
        rows = response["requests"]
        reached_cutoff = False
        for row in rows:
            created_ms = int(row["created_time"]["value"])
            if created_ms < since_ms:
                reached_cutoff = True
                continue
            if str((row.get("group") or {}).get(group_field)) != group_id:
                continue
            status = row.get("status") or {}
            if str(status.get("id")) in TERMINAL_STATUS_IDS:
                continue
            request_id = str(row["id"])
            result[request_id] = {
                "id": request_id,
                "created_ms": created_ms,
                "subject": row.get("subject"),
                "status": status.get("name"),
                "is_service_request": row.get("is_service_request"),
            }
        if reached_cutoff or not page["has_more_rows"]:
            return sorted(result.values(), key=lambda item: (item["created_ms"], item["id"]))
        if not rows:
            raise ValueError("ServiceDesk returned an empty page and reported more rows")
    raise ValueError("ServiceDesk pagination limit reached")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", required=True, help="ISO 8601 creation cutoff including UTC offset")
    parser.add_argument("--skill", type=Path, default=DEFAULT_SKILL)
    parser.add_argument("--group-id", default="2101")
    args = parser.parse_args()
    since = datetime.fromisoformat(args.since)
    if since.utcoffset() is None:
        parser.error("--since requires a UTC offset")

    try:
        client = runpy.run_path(str(args.skill / "scripts" / "client.py"))
        config = json.loads((args.skill / "config.json").read_text(encoding="utf-8-sig"))
        since_ms = int(since.astimezone(timezone.utc).timestamp() * 1000)
        rows = candidates(client["API"](config["sd"]), since_ms, args.group_id)
    except (OSError, KeyError, ValueError) as error:
        parser.exit(1, f"ServiceDesk list failed ({type(error).__name__}).\n")
    print(json.dumps(rows, ensure_ascii=False))


if __name__ == "__main__":
    main()
