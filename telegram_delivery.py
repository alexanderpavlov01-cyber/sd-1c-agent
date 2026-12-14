"""Send incident Markdown to the configured Telegram group from this Windows account."""

import argparse
import base64
import ctypes
from ctypes import wintypes
import getpass
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4


ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".telegram"
BOT_USERNAME = ""
TOKEN_PATTERN = re.compile(r"\b[0-9]{5,}:[A-Za-z0-9_-]{25,}\b")


class DeliveryError(Exception):
    pass


class Rejected(DeliveryError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def dpapi(value, decrypt=False):
    class Blob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.c_void_p)]

    raw = base64.b64decode(value, validate=True) if decrypt else value.encode("ascii")
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.addressof(buffer))
    target = Blob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    operation.restype = wintypes.BOOL
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    try:
        # CRYPTPROTECT_UI_FORBIDDEN. The encrypted value is bound to the current Windows user.
        if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
            raise DeliveryError(f"Windows DPAPI could not access the credential (code {ctypes.get_last_error()}).")
        output = ctypes.string_at(target.data, target.length)
        return output.decode("ascii") if decrypt else base64.b64encode(output).decode("ascii")
    finally:
        ctypes.memset(buffer, 0, len(buffer))
        if target.data:
            ctypes.memset(target.data, 0, target.length)
            free(target.data)


def save(name, value):
    STATE.mkdir(exist_ok=True)
    target = STATE / name
    temporary = target.with_suffix(f".{uuid4().hex}.tmp")
    temporary.write_text(value, encoding="utf-8")
    temporary.replace(target)


def request(token, method, payload=None, content_type="application/json", proxy=None):
    if not TOKEN_PATTERN.fullmatch(token):
        raise DeliveryError("Invalid Telegram token format.")
    if not isinstance(payload, bytes):
        payload = json.dumps(payload or {}).encode("utf-8")
    request = Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=payload, headers={"Content-Type": content_type}, method="POST",
    )
    handlers = [NoRedirect()]
    proxy_file = STATE / "proxy.txt"
    if proxy is None and proxy_file.is_file():
        proxy = proxy_file.read_text(encoding="utf-8").strip()
    if proxy:
        if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", proxy):
            raise DeliveryError("The Telegram proxy must be an HTTP endpoint on localhost.")
        handlers.append(ProxyHandler({"https": proxy}))
    try:
        with build_opener(*handlers).open(request, timeout=25) as response:
            result = json.load(response)
    except HTTPError as error:
        if error.code in {400, 401, 403, 404, 409, 413, 429}:
            raise Rejected(f"Telegram rejected {method} (HTTP {error.code}).") from None
        raise DeliveryError(f"Telegram {method} returned HTTP {error.code}.") from None
    except (URLError, TimeoutError, ValueError, OSError):
        raise DeliveryError(f"Telegram {method} did not return a usable response.") from None
    if result.get("ok") is not True:
        code = result.get("error_code")
        code = code if isinstance(code, int) else "unknown"
        raise Rejected(f"Telegram rejected {method} (code {code}).")
    return result["result"]


def bot_identity(token, proxy=None):
    bot = request(token, "getMe", proxy=proxy)
    if bot.get("username", "").casefold() != BOT_USERNAME.casefold():
        raise DeliveryError(f"This credential does not belong to @{BOT_USERNAME}.")
    return bot["id"]


def token_from_disk():
    return dpapi((STATE / "token.dpapi").read_text(encoding="utf-8"), decrypt=True)


def multipart(fields, document):
    boundary = uuid4().hex
    parts = []
    for key, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode("utf-8"))
    filename = document.name.encode("utf-8")
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="'.encode("ascii")
        + filename + b'"\r\nContent-Type: text/markdown; charset=utf-8\r\n\r\n'
    )
    parts.extend((document.read_bytes(), f"\r\n--{boundary}--\r\n".encode("ascii")))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def outbox():
    STATE.mkdir(exist_ok=True)
    connection = sqlite3.connect(STATE / "outbox.sqlite")
    connection.row_factory = sqlite3.Row
    connection.execute("""
        CREATE TABLE IF NOT EXISTS deliveries (
            ticket TEXT PRIMARY KEY, caption TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued', message_id INTEGER
        )
    """)
    return closing(connection)


def document_for(ticket):
    if ticket == "TEST-001":
        return ROOT / "SD-TEST-001 - incident.md"
    if not re.fullmatch(r"[0-9]+", ticket):
        raise DeliveryError("The ServiceDesk ID must be numeric.")
    return ROOT / f"SD-{ticket} — Разбор и решение.md"


def enqueue(ticket, caption):
    if not document_for(ticket).is_file():
        raise DeliveryError("The local Markdown report is missing.")
    if len(caption.encode("utf-16-le")) // 2 > 1024:
        raise DeliveryError("Telegram document caption exceeds 1024 characters.")
    with outbox() as db, db:
        db.execute("INSERT OR IGNORE INTO deliveries(ticket, caption) VALUES (?, ?)", (ticket, caption))


def deliver(ticket=None):
    destination = json.loads((STATE / "destination.json").read_text(encoding="utf-8"))
    token = token_from_disk()
    with outbox() as db:
        # Claim once before transmission. An interrupted or ambiguous delivery stays claimed.
        with db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute(
                "SELECT ticket, caption FROM deliveries WHERE state = 'queued' "
                "AND ((? IS NULL AND ticket <> 'TEST-001') OR ticket = ?) ORDER BY rowid LIMIT 1",
                (ticket, ticket),
            ).fetchone()
            if pending is None:
                return {"state": "idle"}
            current = pending["ticket"]
            document = document_for(current)
            if not document.is_file() or document.stat().st_size > 50_000_000:
                raise DeliveryError("Markdown report is missing or exceeds 50 MB.")
            if TOKEN_PATTERN.search(document.read_text(encoding="utf-8")):
                raise DeliveryError("The report contains a Telegram credential.")
            payload, content_type = multipart(
                {"chat_id": destination["id"], "caption": pending["caption"]}, document,
            )
            db.execute("UPDATE deliveries SET state = 'sending' WHERE ticket = ?", (current,))

        try:
            response = request(token, "sendDocument", payload, content_type)
        except Rejected:
            with db:
                db.execute("UPDATE deliveries SET state = 'queued' WHERE ticket = ?", (current,))
            raise
        except DeliveryError as error:
            raise DeliveryError(f"Delivery for {current} is unconfirmed. Check Telegram before retrying. {error}") from None

        if response.get("chat", {}).get("id") != destination["id"] or not isinstance(response.get("message_id"), int):
            raise DeliveryError(f"Delivery receipt for {current} is unconfirmed. Check Telegram before retrying.")
        with db:
            db.execute("UPDATE deliveries SET state = 'sent', message_id = ? WHERE ticket = ?", (response["message_id"], current))
        return {"state": "sent", "ticket": current, "message_id": response["message_id"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("chats", "status", "send-next", "send-test"):
        commands.add_parser(name)
    setup = commands.add_parser("set-token")
    setup.add_argument("--proxy")
    bind = commands.add_parser("bind")
    bind.add_argument("chat_id", type=int)
    queue = commands.add_parser("enqueue")
    queue.add_argument("ticket")
    for name in ("created", "started", "duration"):
        queue.add_argument(f"--{name}", required=True)
    global BOT_USERNAME
    args = parser.parse_args()
    from setup_agent import profile, connect
    settings = profile()
    BOT_USERNAME = settings.get("bot", "")
    if not BOT_USERNAME and args.command != "status":
        raise DeliveryError("Configure Telegram bot username first.")

    if args.command == "set-token":
        if not sys.stdin.isatty():
            raise DeliveryError("Enter the token in an interactive terminal with hidden input.")
        token = getpass.getpass(f"@{BOT_USERNAME} token: ").strip()
        bot_identity(token, proxy=args.proxy)
        save("token.dpapi", dpapi(token))
        if args.proxy:
            save("proxy.txt", args.proxy)
        return {"bot": f"@{BOT_USERNAME}", "token_saved": True}
    if args.command == "chats":
        groups = {}
        for update in request(token_from_disk(), "getUpdates", {"limit": 100}):
            event = update.get("my_chat_member") or update.get("message") or {}
            chat = event.get("chat", {})
            if chat.get("type") in {"group", "supergroup"}:
                groups[chat["id"]] = {"id": chat["id"], "title": chat.get("title")}
        return {"groups": list(groups.values())}
    if args.command == "bind":
        token = token_from_disk()
        identity = bot_identity(token)
        chat = request(token, "getChat", {"chat_id": args.chat_id})
        if chat["id"] != args.chat_id or chat.get("type") not in {"group", "supergroup"}:
            raise DeliveryError("The destination must be the confirmed Telegram group.")
        member = request(token, "getChatMember", {"chat_id": chat["id"], "user_id": identity})
        if member.get("status") not in {"creator", "administrator", "member"}:
            raise DeliveryError("The bot is not an unrestricted member of the selected group.")
        if member["status"] == "member" and chat.get("permissions", {}).get("can_send_documents") is False:
            raise DeliveryError("Telegram group members cannot send documents.")
        destination = STATE / "destination.json"
        if destination.exists() and json.loads(destination.read_text(encoding="utf-8"))["id"] != chat["id"]:
            raise DeliveryError("A different group is already configured. Confirm the destination change first.")
        group = {"id": chat["id"], "title": chat.get("title"), "type": chat["type"],
                 "username": chat.get("username")}
        save("destination.json", json.dumps(group, ensure_ascii=False))
        return group
    if args.command == "enqueue":
        if not re.fullmatch(r"[0-9]+", args.ticket):
            raise DeliveryError("The ServiceDesk ID must be numeric.")
        _, cfg = connect(settings)
        caption = (
            f"Разбор заявки № {args.ticket}\n"
            f"{cfg['base_url'].rstrip('/')}/WorkOrder.do?woMode=viewWO&woID={args.ticket}\n"
            f"Появилась в СД — {args.created}\nНачало разбора — {args.started}\n"
            f"Затрачено — {args.duration}\n\nПолный разбор — в файле Markdown."
        )
        enqueue(args.ticket, caption)
        return {"ticket": args.ticket, "accepted": True}
    if args.command == "send-test":
        enqueue("TEST-001", "Тест доставки SD-TEST-001. Вымышленный разбор приложен как файл Markdown.")
        return deliver("TEST-001")
    if args.command == "send-next":
        return deliver()

    with outbox() as db:
        rows = [dict(row) for row in db.execute("SELECT ticket, state, message_id FROM deliveries ORDER BY rowid")]
    return {"token_saved": (STATE / "token.dpapi").is_file(),
            "group_configured": (STATE / "destination.json").is_file(), "deliveries": rows}


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except DeliveryError as error:
        print(error, file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        print(f"Telegram setup or delivery failed ({type(error).__name__}).", file=sys.stderr)
        sys.exit(1)
