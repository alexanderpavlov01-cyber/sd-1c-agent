"""Read recent, unresolved tickets in the ServiceDesk 1C queue."""

import argparse
from datetime import datetime, timezone
import json
from setup_agent import connect, profile

PAGE_SIZE = 100


def supported_type(card):
    kind = card.get("request_type")
    name = kind.get("name") if isinstance(kind, dict) else None
    return isinstance(name, str) and " ".join(name.casefold().split()) in {
        "инцидент", "запрос на обслуживание",
    }


def candidates(api, since_ms, group_id, *, closed, group_field="id"):
    result = {}
    for start in range(1, 100 * PAGE_SIZE + 1, PAGE_SIZE):
        response = api.get("/api/v3/requests", {"input_data": json.dumps({"list_info": {
            "row_count": PAGE_SIZE,
            "start_index": start,
            "sort_field": "created_time",
            "sort_order": "desc",
            "fields_required": ["id", "subject", "created_time", "group", "status",
                                "request_type", "is_service_request"],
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
            if str(status.get("id")) in closed:
                continue
            request_id = str(row["id"])
            if "request_type" not in row and request_id.isascii() and request_id.isdecimal():
                card = api.get(f"/api/v3/requests/{request_id}")["request"]
                if str(card["id"]) != request_id:
                    raise ValueError("Ticket mismatch")
                row = card
            if not supported_type(row):
                continue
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
    parser.add_argument("--group-id", required=True)
    args = parser.parse_args()
    since = datetime.fromisoformat(args.since)
    if since.utcoffset() is None:
        parser.error("--since requires a UTC offset")

    try:
        settings = profile()
        client, config = connect(settings)
        since_ms = int(since.astimezone(timezone.utc).timestamp() * 1000)
        rows = candidates(client["API"](config), since_ms, args.group_id, closed=settings["closed"])
    except (OSError, KeyError, ValueError) as error:
        parser.exit(1, f"ServiceDesk list failed ({type(error).__name__}).\n")
    print(json.dumps(rows, ensure_ascii=False))


if __name__ == "__main__":
    main()
