"""Local Windows onboarding. No secret values on the command line."""
from datetime import datetime
import getpass
import json
from pathlib import Path
import re
import runpy
import sys
from urllib.parse import urlsplit

from telegram_delivery import dpapi

PROFILE = Path(__file__).resolve().parent / ".local" / "profile.json"


def https(value, *, origin=False):
    u = urlsplit(value)
    if (u.scheme != "https" or not u.hostname or u.username is not None
            or u.query or u.fragment or "\\" in value or any(c.isspace() for c in value)
            or (origin and u.path not in ("", "/"))):
        raise ValueError("Укажите HTTPS-адрес без логина, параметров и фрагмента.")
    return value.rstrip("/")


def required(label, default=""):
    value = input(label + (f" [{default}]" if default else "") + ": ").strip() or default
    if not value:
        raise ValueError("Пустое обязательное поле.")
    return value


def secret(label):
    value = getpass.getpass(label + ": ").strip()
    if not value or not value.isascii() or not value.isprintable():
        raise ValueError("Проверьте ключ.")
    return dpapi(value)


def setup():
    if not sys.stdin.isatty():
        raise SystemExit("Откройте локальный терминал и выполните python setup_agent.py")
    if PROFILE.exists():
        raise SystemExit("Профиль уже существует. Для другой установки используйте отдельную папку.")
    url = https(required("Корневой адрес ServiceDesk Plus (HTTPS)"), origin=True)
    groups = [x.strip() for x in required("Названия очередей через запятую").split(",")]
    author = required("Имя автора внутренних примечаний в ServiceDesk")
    closed = [x.strip() for x in required("ID закрытых статусов через запятую").split(",")]
    if not all(groups) or not all(x.isdecimal() for x in closed):
        raise ValueError("Проверьте очереди и статусы.")
    since = required("Начало обработки в ISO 8601", datetime.now().astimezone().isoformat(timespec="seconds"))
    if datetime.fromisoformat(since).utcoffset() is None:
        raise ValueError("Нужен часовой пояс.")
    header = required("Заголовок API", "TECHNICIAN_KEY")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", header):
        raise ValueError("Некорректный заголовок.")
    prefix = input("Схема авторизации, например Bearer (Enter без схемы): ").strip()
    if prefix and not re.fullmatch(r"[a-zA-Z0-9_-]+", prefix):
        raise ValueError("Некорректная схема.")
    wiki = input("Ссылка на базу знаний XWiki через настроенный коннектор (Enter пропустить): ").strip()
    context = input("Путь к описанию подключений MCP 1С без ключей (Enter пропустить): ").strip()
    bot = input("Имя бота Telegram без @ (Enter пропустить): ").strip().lstrip("@")
    if wiki:
        wiki = https(wiki)
    if context and not Path(context).is_file():
        raise ValueError("Файл описания MCP не найден.")
    print(f"Проверьте сервер перед вводом ключей: {url}")
    read = secret("Ключ чтения ServiceDesk")
    notes = secret("Отдельный ключ внутренних примечаний")
    if dpapi(read, True) == dpapi(notes, True):
        raise ValueError("Нужны разные ключи чтения и публикации.")
    data = dict(base_url=url, groups=groups, closed=closed, author=author, since=since,
                auth_header=header, auth_prefix=prefix + " " if prefix else "",
                wiki=wiki, context=context, bot=bot, read=read, notes=notes)
    PROFILE.parent.mkdir(exist_ok=True)
    with PROFILE.open("x", encoding="utf8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
    print("Профиль сохранён. Проверка без публикации — python sd_worker.py --check")
    if bot:
        print("Настройте Telegram отдельно командой python telegram_delivery.py set-token")


def profile():
    if not PROFILE.exists():
        setup()
    return json.loads(PROFILE.read_text(encoding="utf-8-sig"))


def connect(p, *, write=False):
    if p.get("skill"):
        skill = Path(p["skill"])
        client = runpy.run_path(str(skill / "scripts/client.py"))
        cfg = json.loads((skill / "config.json").read_text(encoding="utf-8-sig"))["sd"]
    else:
        import sd_client
        client = vars(sd_client)
        cfg = {k: p[k] for k in ("base_url", "auth_header", "auth_prefix")}
        cfg["api_key"] = dpapi(p["read"], True)
        if write:
            cfg["notes_api_key"] = dpapi(p["notes"], True)
    if not write:
        cfg.pop("notes_api_key", None)
    cfg.update(groups=p["groups"], author=p["author"], closed=p["closed"])
    return client, cfg


if __name__ == "__main__":
    setup()
