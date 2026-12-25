"""Publish a completed pilot report as one internal ServiceDesk note."""

import argparse
from hashlib import sha256
import html
import json
from pathlib import Path
from sd_candidates import supported_type
from sd_mentions import number, note_activity
import re
from setup_agent import connect, profile
import sys
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener
from uuid import uuid4


ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / ".sd-notes"
NOTE_FLAGS = {
    "show_to_requester": False,
    "mark_first_response": False,
    "add_to_linked_requests": False,
}
ATTACHMENT_NAME = re.compile(r"(?:script|queries)(?:\.[a-z0-9-]+)?\.txt")
MARKDOWN_INLINE = re.compile(
    r"`(?P<code>[^`\n]+)`|\*\*(?P<bold>[^*\n]+)\*\*|"
    r"\[(?P<label>[^\]\n]+)\]\((?:<(?P<angle>[^>\n]+)>|(?P<url>[^\s)]+))\)"
)
LIST_ITEM = re.compile(r"^\s*(?P<mark>[-*+]|\d+[.)])\s+(?P<text>.+)$")


def save_state(path, state):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        json.dump(state, stream)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def claim(path, state):
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(state, stream)
        return True
    except FileExistsError:
        return False


def note_text(description):
    with_breaks = re.sub(
        r"<(?:br\b[^>]*|/(?:div|p|pre|h[1-6]|li|ul|ol))>", "\n", description, flags=re.I
    )
    text = html.unescape(re.sub(r"<[^>]*>", "", with_breaks)).strip()
    # Keep delivery checks and historical appendix matching independent of decoration.
    for label, icon in ASSESSMENT_ICONS.items():
        text = text.replace(f"{icon} {label}", label)
    return text


def has_marker(note, marker):
    return note_text(note.get("description") or "").partition("\n")[0].strip() == marker


def inline_html(line):
    parts = []
    start = 0
    for token in MARKDOWN_INLINE.finditer(line):
        parts.append(html.escape(line[start:token.start()]))
        if token["code"] is not None:
            parts.append(f'<code>{html.escape(token["code"])}</code>')
        elif token["bold"] is not None:
            parts.append(f'<strong>{html.escape(token["bold"])}</strong>')
        else:
            url = token["angle"] or token["url"]
            label = html.escape(token["label"])
            if re.match(r"^https?://[^\s\x00-\x1f]+$", url, re.I):
                label = f'<a href="{html.escape(url, quote=True)}">{label}</a>'
            parts.append(label)
        start = token.end()
    parts.append(html.escape(line[start:]))
    return "".join(parts)


def render_note(marker, report):
    lines = iter(report.splitlines())
    blocks = [f"<div><strong>{html.escape(marker)}</strong></div>"]
    paragraph = []
    list_tag = ""
    for line in lines:
        heading = re.match(r"^#{1,6}\s+(.+)", line)
        item = LIST_ITEM.match(line)
        is_fence = line.lstrip().startswith("```")
        icon = ASSESSMENT_ICONS.get(line.strip())
        if not line.strip() or heading or item or is_fence or icon:
            if paragraph:
                blocks.append(f'<p>{inline_html(" ".join(paragraph))}</p>')
                paragraph.clear()
        next_list = ("ol" if item["mark"][0].isdigit() else "ul") if item else ""
        if list_tag != next_list:
            if list_tag:
                blocks.append(f"</{list_tag}>")
            if next_list:
                blocks.append(f"<{next_list}>")
            list_tag = next_list
        if is_fence:
            code = []
            for code_line in lines:
                if code_line.lstrip().startswith("```"):
                    break
                code.append(code_line)
            blocks.append(f'<pre><code>{html.escape(chr(10).join(code))}</code></pre>')
        elif icon:
            blocks.append(f'<p>{icon} {html.escape(line.strip())}</p>')
        elif heading:
            blocks.append(f'<h3>{inline_html(heading[1])}</h3>')
        elif item:
            blocks.append(f'<li>{inline_html(item["text"])}</li>')
        elif line.strip():
            paragraph.append(line.strip())
    if list_tag:
        blocks.append(f"</{list_tag}>")
    if paragraph:
        blocks.append(f'<p>{inline_html(" ".join(paragraph))}</p>')
    return "\n".join(blocks)


def find_note(api, notes_path, marker):
    matches = []
    for start in range(1, 1001, 100):
        params = {"list_info": {"start_index": start, "row_count": 100}}
        page = api.get(notes_path, {"input_data": json.dumps(params)})
        rows = page["notes"]
        for summary in rows:
            note_id = str(summary["id"])
            if not re.fullmatch(r"[0-9]+", note_id):
                raise ValueError("Unexpected ServiceDesk note ID")
            note = summary if "description" in summary else api.get(f"{notes_path}/{note_id}")["note"]
            if has_marker(note, marker):
                matches.append(note)
        if page["list_info"]["has_more_rows"] is False:
            if len(matches) > 1:
                raise ValueError("Multiple notes with the same pilot marker")
            return next(iter(matches), None)
        if len(rows) != 100:
            raise ValueError("Incomplete ServiceDesk notes list")
    raise ValueError("ServiceDesk notes pagination limit")


def write_request(client, config, path, body, content_type, method):
    key = config.get("notes_api_key")
    if not key:
        raise ValueError("ServiceDesk notes key is missing")
    url = client["safe_url"](config["base_url"], path)
    headers = {
        "Accept": "application/vnd.manageengine.sdp.v3+json",
        "Content-Type": content_type,
        config["auth_header"]: config.get("auth_prefix", "") + key,
    }
    request = Request(url, data=body, headers=headers, method=method)
    with build_opener(client["NoRedirect"]()).open(request, timeout=30) as response:
        return json.load(response)


def post_note(client, config, notes_path, description):
    data = urlencode({"input_data": json.dumps({
        "note": {"description": description, **NOTE_FLAGS},
    }, ensure_ascii=False)}).encode("utf-8")
    return write_request(
        client, config, notes_path, data, "application/x-www-form-urlencoded; charset=utf-8", "POST"
    )


def confirm(path, note, ticket, marker, report, *, harness=None):
    state = {"ticket": ticket, "note_id": str(note.get("id") or "")}
    if harness:
        state["harness"] = harness
    settings = (
        note.get("show_to_requester") is False
        and note.get("mark_first_response") in (False, None)
        and note.get("add_to_linked_requests") in (False, None)
    )
    expected = " ".join(note_text(render_note(marker, report)).split())
    legacy = " ".join(f"{marker}\n{report}".split())
    actual = " ".join(note_text(note.get("description") or "").split())
    if not re.fullmatch(r"[0-9]+", state["note_id"]) or not settings or actual not in (expected, legacy):
        state["status"] = "needs_review"
    else:
        state["status"] = "sent"
        state["first_response_flag_confirmed"] = note.get("mark_first_response") is False
    save_state(path, state)
    return state


def is_release_task(subject):
    title = " ".join((subject or "").casefold().split())
    if re.search(r"\bпосле обновления\b", title):
        return False
    return bool(re.search(
        r"\bперенос доработок\b|^релиз\b|"
        r"\b(?:обновлени[еяю]|обновить|установка|установить|перенос|выкладка)"
        r" (?:\S+ ){0,5}релиз(?:а|ов)?\b", title))


MISSING_DATA = "Недостаточно данных для решения."
HYPOTHESIS = "## Как проверить гипотезу"
ASSESSMENTS = {
    "## Как исправить": "Вывод основан на проверенных данных.",
    HYPOTHESIS: "Гипотеза. Требуется проверка.",
    "## Что нужно для решения": MISSING_DATA,
}
ASSESSMENT_PREFIX = "Оценка ИИ — "
ASSESSMENT_ICONS = {
    ASSESSMENT_PREFIX + ASSESSMENTS["## Как исправить"]: "🟢",
    ASSESSMENT_PREFIX + ASSESSMENTS[HYPOTHESIS]: "🟡",
    ASSESSMENT_PREFIX + MISSING_DATA: "🔴",
}
SPECULATION = re.compile(r"\b(?:вероятно|предположительно|скорее всего|наиболее вероятн\w*|гипотеза)\b", re.I)


ANALYSIS = "## Анализ"
SPECIALIST = "## Решение для специалиста"
QUESTIONS = "## Вопросы для уточнения"
USER_STEPS = "## Шаги для пользователя для исправления"
NO_QUESTIONS = "Уточнений нет."


def assessed_brief(brief):
    """Rebuild the optional assessment when matching archived notes."""
    if brief.startswith(ASSESSMENT_PREFIX):
        return brief
    summary, heading, *_ = (s.strip() for s in brief.splitlines() if s.strip())
    label = ASSESSMENTS[heading]
    if label == MISSING_DATA and MISSING_DATA in summary:
        brief = brief.replace(MISSING_DATA, "", 1).replace("—  ", "— ", 1)
    return f"{ASSESSMENT_PREFIX}{label}\n\n{brief}"


class UnverifiedAdvice(ValueError):
    """A new note needs another review before it can be sent."""


def split_report(report):
    """Keep archived summaries readable for the retrospective quality check."""
    brief, sep, details = report.strip().partition("\n## Подробный разбор")
    if "SD_READ_FAILED" in report or (sep and not details.startswith("\n")):
        raise ValueError("Invalid incident report")
    if not brief.startswith(ASSESSMENT_PREFIX):
        lines = [line.strip() for line in brief.splitlines() if line.strip()]
        if (not 3 <= len(lines) <= 5
                or not re.fullmatch(r"Что произошло\s*—\s*\S.+", lines[0])
                or lines[1] not in ASSESSMENTS
                or any(not re.fullmatch(rf"{i}\. \S.+", line)
                       for i, line in enumerate(lines[2:], 1))):
            raise UnverifiedAdvice("Missing assessment or invalid historical report")
    return brief.strip(), details.strip()


def _numbered(lines, *, questions=False):
    for index, line in enumerate(lines, 1):
        if not re.fullmatch(rf"{index}\. \S.+", line) or (questions and not line.endswith("?")):
            raise UnverifiedAdvice("Expected a numbered list")


def _check_sections(label, body):
    sections = {}
    current = None
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            if line in sections:
                raise UnverifiedAdvice("Duplicate section")
            current = line
            sections[current] = []
        elif current is None:
            raise UnverifiedAdvice("Expected analysis heading")
        else:
            sections[current].append(line)

    required = [ANALYSIS, SPECIALIST, QUESTIONS]
    if list(sections) not in (required, required + [USER_STEPS]) or not all(sections.values()):
        raise UnverifiedAdvice("Missing, empty or unexpected section")
    analysis = " ".join(sections[ANALYSIS])
    actions = sections[SPECIALIST]
    if any(not re.fullmatch(r"- \S.+", action) for action in actions):
        raise UnverifiedAdvice("Expected specialist actions as bullets")
    if label == ASSESSMENTS[HYPOTHESIS]:
        if (not re.fullmatch(r"\S.+[.!?]\s+Гипотеза — \S.+", analysis)
                or any(not re.match(r"- (?:Проверить|Сверить|Сравнить|Найти|Сопоставить|Уточнить) ", action)
                       for action in actions)):
            raise UnverifiedAdvice("Hypothesis requires an observation and a read-only check")
    elif SPECULATION.search(body):
        raise UnverifiedAdvice("Speculation outside hypothesis")
    if label != MISSING_DATA and MISSING_DATA in body:
        raise UnverifiedAdvice("Conflicting assessment")
    no_questions = sections[QUESTIONS] == [NO_QUESTIONS]
    if not no_questions:
        _numbered(sections[QUESTIONS], questions=True)
    if USER_STEPS in sections:
        if label != ASSESSMENTS["## Как исправить"] or not no_questions:
            raise UnverifiedAdvice("User steps require a verified answer without open questions")
        _numbered(sections[USER_STEPS])


def checked_answer(answer, question_count=1):
    """Validate each developer reply independently, including its assessment."""
    answer = answer.strip()
    if not answer or "SD_READ_FAILED" in answer:
        raise ValueError("Invalid internal answer")
    parts = re.split(r"(?m)^" + re.escape(ASSESSMENT_PREFIX), answer)
    if parts[0].strip() or len(parts) - 1 < question_count:
        raise UnverifiedAdvice("Missing answer assessment")
    for part in parts[1:]:
        label, _, body = part.partition("\n")
        if label.rstrip() not in ASSESSMENTS.values() or not body.strip() or ASSESSMENT_PREFIX in body:
            raise UnverifiedAdvice("Invalid assessment or empty reply")
        _check_sections(label.rstrip(), body)
    return answer


def outgoing_report(report):
    brief, details = split_report(report)
    if brief.count(ASSESSMENT_PREFIX) != 1:
        raise UnverifiedAdvice("Expected one assessment in the initial report")
    return checked_answer(brief), details


def skip_reason(card, ticket, config, allowed_group_names, *, direct=False):
    if not direct and not supported_type(card):
        return "skipped_type"
    if not direct and is_release_task(card.get("subject")):
        return "skipped_release"
    if str(card["id"]) != ticket:
        raise ValueError("Ticket mismatch")
    if (card.get("group") or {}).get("name") not in allowed_group_names:
        return "skipped_group"
    status = (card.get("status") or {}).get("id")
    if status is None or not str(status).isdecimal():
        return "skipped_unknown_status"
    if str(status) in config["closed"] or card.get("is_trashed"):
        return "skipped_closed"
    return None


def without_image_tokens(value):
    if isinstance(value, dict):
        return {k: without_image_tokens(v) for k, v in value.items() if k != "image_token"}
    if isinstance(value, list):
        return [without_image_tokens(v) for v in value]
    return value


def request_version(card):
    # Ignore read flags, SLA clocks and rotating credentials.
    return {key: without_image_tokens(card.get(key)) for key in (
        "id", "subject", "description", "resolution", "attachments", "udf_fields",
        "request_type", "group", "status", "last_updated_time", "technician",
        "requester", "priority", "category", "subcategory", "item", "template",
        "is_reopened", "closure_info", "reason_for_cancel", "cancel_requested",
    )}


def publish_note(ticket, report, api, client, config, *, allowed_group_names=(), files=None,
                 expected_version=None, since_ms=0):
    brief, details = outgoing_report(report)
    attachments = dict(files or {})
    if details:
        attachments["analysis.md"] = details.encode("utf-8")
    result = _send_brief(ticket, brief, api, client, config, allowed_group_names,
                         expected_version, since_ms=since_ms)
    return attach_files(ticket, result, attachments, api, client, config, allowed_group_names)


def delivery_key(ticket, questions):
    return number(ticket) + (f".q{number(questions[-1].note_id)}" if questions else "")


def publish_answer(ticket, answer, api, client, config, questions, since_ms, expected_version):
    if not questions or not config.get("agent_id") or not expected_version:
        raise ValueError("Missing question, agent or version")
    return _send_brief(ticket, checked_answer(answer, len(questions)), api, client, config,
                       config["groups"], expected_version, questions=questions, since_ms=since_ms)


def _send_brief(ticket, report, api, client, config, allowed_group_names, expected_version,
                *, questions=(), since_ms=None):
    key = delivery_key(ticket, questions)
    marker = (f"Ответ агента 1С · SD-{ticket} · Примечание №{questions[-1].note_id}"
              if questions else f"Автономный разбор 1С · SD-{ticket}")
    notes_path = f"/api/v3/requests/{ticket}/notes"
    STATE_DIR.mkdir(exist_ok=True)
    path = STATE_DIR / f"{key}.json"
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    if state and state["status"] == "sent":
        return state
    if state and state.get("note_id"):
        note = api.get(f'{notes_path}/{state["note_id"]}')["note"]
        if has_marker(note, marker):
            return confirm(path, note, ticket, marker, report, harness=state.get("harness"))
    else:
        note = find_note(api, notes_path, marker)
        if note:
            return confirm(path, note, ticket, marker, report, harness=(state or {}).get("harness"))
    if state:
        return state

    if config.get("agent_id") and expected_version is not None:
        current, answered = note_activity(api, ticket, config["agent_id"], since_ms or 0)
        if current != questions or (answered and not questions):
            return {"ticket": ticket, "status": "deferred_changed"}
    card = api.get(f"/api/v3/requests/{ticket}")["request"]
    reason = skip_reason(card, ticket, config, allowed_group_names, direct=bool(questions))
    if reason:
        return {"ticket": ticket, "status": reason}
    if expected_version is not None and request_version(card) != expected_version:
        return {"ticket": ticket, "status": "deferred_changed"}
    if not config.get("notes_api_key"):
        raise ValueError("ServiceDesk notes key is missing")

    pending = {"ticket": ticket, "status": "pending_confirmation"}
    if config.get("harness"):
        pending["harness"] = config["harness"]
    if not claim(path, pending):
        return json.loads(path.read_text(encoding="utf-8"))

    description = render_note(marker, report)
    try:
        result = post_note(client, config, notes_path, description)
    except HTTPError as error:
        # A timeout or gateway error may arrive after the server created the note.
        pending["http_status"] = error.code
        if error.code in (400, 401, 403, 404, 405, 413, 415, 422, 429):
            pending["status"] = "rejected"
        save_state(path, pending)
        return pending
    note_id = str((result.get("note") or {}).get("id") or "")
    if not re.fullmatch(r"[0-9]+", note_id):
        return pending
    pending["note_id"] = note_id
    save_state(path, pending)
    note = api.get(f"{notes_path}/{note_id}")["note"]
    if not has_marker(note, marker):
        return pending
    return confirm(path, note, ticket, marker, report, harness=pending.get("harness"))


def report_files(ticket):
    directory = ROOT / f"SD-{ticket} — Материалы"
    if not directory.exists():
        return {}
    if not directory.is_dir() or directory.resolve().parent != ROOT:
        raise ValueError("The report materials must be in the incident directory")
    files = {}
    for path in sorted(directory.iterdir()):
        if not ATTACHMENT_NAME.fullmatch(path.name):
            continue
        if not path.is_file() or path.resolve().parent != directory.resolve():
            raise ValueError("An attachment must be a file inside the incident directory")
        data = path.read_bytes()
        if not data.decode("utf-8-sig").strip() or b"\x00" in data:
            raise ValueError("Attachments must contain UTF-8 text")
        files[path.name] = data
    return files


def upload_file(client, config, note_path, filename, data):
    boundary = uuid4().hex
    start = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="input_file"; filename="{filename}"\r\n'
        f"Content-Type: {'text/markdown' if filename.endswith('.md') else 'text/plain'}; charset=utf-8\r\n\r\n"
    )
    body = start.encode("ascii") + data + f"\r\n--{boundary}--\r\n".encode("ascii")
    return write_request(
        client, config, note_path + "/upload", body,
        f"multipart/form-data; boundary={boundary}", "PUT"
    )


def verify_attachment(api, note_path, filename, data):
    listing = api.get(note_path + "/attachments", {"input_data": json.dumps({
        "list_info": {"start_index": 1, "row_count": 100},
    })})
    if listing["list_info"]["has_more_rows"] is not False:
        raise ValueError("The note attachment list is incomplete")
    matches = [row for row in listing["attachments"] if row.get("name") == filename]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("Multiple attachments have the same filename")
    attachment = matches[0]
    attachment_id = str(attachment.get("id") or "")
    if not re.fullmatch(r"[0-9]+", attachment_id):
        raise ValueError("Unexpected attachment ID")
    attachment_path = f"{note_path}/attachments/{attachment_id}"
    reported_url = attachment.get("content_url")
    download = f"{attachment_path}/download"
    if reported_url == f"{attachment_path}/_download":
        download = reported_url
    downloaded, _ = api.read_bytes(download, limit=len(data))
    if downloaded != data:
        raise ValueError("The attached file differs from the reviewed local file")
    return attachment_id


def deliver_file(ticket, note_path, filename, data, api, client, config):
    path = STATE_DIR / f"{ticket}.{filename}.json"
    state = {"name": filename, "sha256": sha256(data).hexdigest(), "status": "pending_confirmation"}
    attempted = False
    try:
        previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        attachment_id = verify_attachment(api, note_path, filename, data)
        if not attachment_id:
            if previous:
                if state["sha256"] != previous["sha256"] or previous["status"] == "sent":
                    return {**state, "status": "needs_review"}
                return previous
            if not claim(path, state):
                return state
            attempted = True
            upload_file(client, config, note_path, filename, data)
            attachment_id = verify_attachment(api, note_path, filename, data)
        if attachment_id:
            state.update(status="sent", attachment_id=attachment_id)
            save_state(path, state)
    except (OSError, ValueError, KeyError) as error:
        state["error_type"] = type(error).__name__
        if isinstance(error, HTTPError):
            state["http_status"] = error.code
        if attempted:
            save_state(path, state)
    return state


def publish(ticket):
    report = (ROOT / f"SD-{ticket} — Разбор и решение.md").read_text(encoding="utf-8-sig").strip()
    files = report_files(ticket)
    client, config = connect(profile(), write=True)
    api = client["API"](config)
    return publish_note(ticket, report, api, client, config, allowed_group_names=config["groups"], files=files)


def attach_files(ticket, result, files, api, client, config, allowed_group_names):
    if result["status"] != "sent" or not files:
        return result
    note_id = result["note_id"]
    if not re.fullmatch(r"[0-9]+", note_id):
        raise ValueError("Unexpected note ID")
    note_path = f"/api/v3/requests/{ticket}/notes/{note_id}"
    note = api.get(note_path)["note"]
    if not has_marker(note, f"Автономный разбор 1С · SD-{ticket}") or note.get("show_to_requester") is not False:
        return {**result, "status": "needs_review"}
    attachments = []
    for name, data in files.items():
        current = api.get(f"/api/v3/requests/{ticket}")["request"]
        if skip_reason(current, ticket, config, allowed_group_names):
            return {**result, "status": "attachments_skipped", "attachments": attachments}
        attachments.append(deliver_file(ticket, note_path, name, data, api, client, config))
    status = "sent" if all(item["status"] == "sent" for item in attachments) else "attachments_pending"
    return {**result, "status": status, "attachments": attachments}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    for command in ("publish", "check"):
        sub = subcommands.add_parser(command)
        sub.add_argument("ticket")
    args = parser.parse_args()
    if not re.fullmatch(r"[1-9][0-9]*", args.ticket):
        parser.error("A numeric ticket ID is required")
    try:
        if args.command == "publish":
            result = publish(args.ticket)
        else:
            client, config = connect(profile())
            page = client["API"](config).get(f"/api/v3/requests/{args.ticket}/notes")
            result = {"ticket": args.ticket, "status": "reachable", "notes_on_page": len(page["notes"])}
    except (OSError, ValueError, KeyError) as error:
        result = {"ticket": args.ticket, "status": "error", "error_type": type(error).__name__}
        if isinstance(error, HTTPError):
            result["http_status"] = error.code
        print(json.dumps(result))
        return 1
    print(json.dumps(result))
    return 0 if result["status"] in ("sent", "reachable") else 1


if __name__ == "__main__":
    sys.exit(main())
