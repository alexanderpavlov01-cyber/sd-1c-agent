"""Read internal questions addressed to a ServiceDesk user by a native mention."""

from dataclasses import dataclass
from html.parser import HTMLParser
import json
import re


def number(value):
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise ValueError("Invalid ServiceDesk ID or time")
    return str(value)


class MentionParser(HTMLParser):
    def __init__(self, agent_id):
        super().__init__()
        self.agent_id = number(agent_id)
        self.found = False
        self.quote_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("blockquote", "pre", "code"):
            self.quote_depth += 1
        values = dict(attrs)
        if (not self.quote_depth and values.get("mention") == self.agent_id
                and values.get("mention-type", "user") == "user"):
            self.found = True

    def handle_endtag(self, tag):
        if tag in ("blockquote", "pre", "code") and self.quote_depth:
            self.quote_depth -= 1


@dataclass(frozen=True)
class Question:
    note_id: str
    added_ms: int
    description: str


def pending_questions(notes, agent_id, since_ms):
    """Only private notes strictly newer than the latest agent note are actionable."""
    agent_id = number(agent_id)
    last_answer = 0
    others = []
    for note in notes:
        author = note.get("added_by") or note.get("created_by") or {}
        stamp = note.get("added_time") or note.get("created_time") or {}
        ms = int(number(stamp.get("value")))
        if number(author.get("id")) == agent_id:
            last_answer = max(last_answer, ms)
        elif note.get("show_to_requester") is False and ms >= since_ms:
            others.append((ms, note))
    pending = []
    for ms, note in others:
        if ms <= last_answer:
            continue
        parser = MentionParser(agent_id)
        parser.feed(note["description"] or "")
        parser.close()
        if parser.found:
            pending.append(Question(number(note["id"]), ms, note["description"]))
    return tuple(sorted(pending, key=lambda q: (q.added_ms, int(q.note_id))))


def note_activity(api, ticket, agent_id, since_ms):
    agent_id = number(agent_id)
    root = f"/api/v3/requests/{number(ticket)}/notes"
    summaries = {}
    last_answer = 0
    for _ in range(100):
        page = api.get(root, {"input_data": json.dumps({"list_info": {
            "start_index": len(summaries) + 1, "row_count": 100}})})
        for row in page["notes"]:
            key = number(row["id"])
            if key in summaries:
                raise ValueError("Repeated note ID")
            summaries[key] = row
            author = row.get("added_by") or row.get("created_by") or {}
            if number(author.get("id")) == agent_id:
                stamp = row.get("added_time") or row.get("created_time") or {}
                last_answer = max(last_answer, int(number(stamp.get("value"))))
        more = page["list_info"]["has_more_rows"]
        if more is False:
            break
        if more is not True or not page["notes"]:
            raise ValueError("Incomplete notes")
    else:
        raise ValueError("Too many notes")
    # /notes usually omits HTML. Avoid fetching details already covered by an answer.
    for key, row in summaries.items():
        stamp = row.get("added_time") or row.get("created_time") or {}
        ms = int(number(stamp.get("value")))
        if (ms >= since_ms and ms > last_answer and row.get("show_to_requester") is not True
                and ("description" not in row or "show_to_requester" not in row)):
            detail = api.get(f"{root}/{key}")["note"]
            if number(detail["id"]) != key:
                raise ValueError("Note mismatch")
            summaries[key] = {**row, **detail}
    return pending_questions(summaries.values(), agent_id, since_ms), bool(last_answer)


def updated_tickets(api, config, since_ms):
    """Use the supported API update field so an older ticket can receive a new question."""
    result = set()
    for group in config["groups"]:
        start = 1
        criteria = [
            {"field": "group.name", "value": group, "condition": "eq"},
            {"field": "status.id", "values": list(config["closed"]), "condition": "not in",
             "logical_operator": "and"},
            {"field": "has_notes", "value": True, "condition": "is", "logical_operator": "and"},
            {"field": "last_updated_time", "value": str(since_ms), "condition": "greater or equal",
             "logical_operator": "and"},
        ]
        for _ in range(100):
            info = {"start_index": start, "row_count": 100, "sort_field": "last_updated_time",
                    "sort_order": "desc", "search_criteria": criteria,
                    "fields_required": ["id", "group", "status", "has_notes", "last_updated_time"]}
            page = api.get("/api/v3/requests", {"input_data": json.dumps({"list_info": info})})
            rows = page["requests"]
            for row in rows:
                status = str((row.get("status") or {}).get("id"))
                if ((row.get("group") or {}).get("name") == group and status.isdecimal()
                        and status not in config["closed"] and row.get("has_notes") is True
                        and int(row["last_updated_time"]["value"]) >= since_ms):
                    result.add(number(row["id"]))
            more = page["list_info"]["has_more_rows"]
            if more is False:
                break
            if more is not True or not rows:
                raise ValueError("Incomplete updated requests")
            start += len(rows)
        else:
            raise ValueError("Too many updated requests")
    return result
