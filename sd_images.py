"""Read only the current ticket's screenshots and recognize them in memory."""
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit


MAX_IMAGE = 5 * 1024 * 1024
MAX_TOTAL = 24 * 1024 * 1024
MAX_REQUESTS = 40
MAX_IMAGES = 10
MAX_TEXT = 16000
OCR_SCRIPT = Path(__file__).with_name("windows_ocr.ps1")


class ImageTags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.urls.append(dict(attrs).get("src"))


def image_path(url, ticket, origin, *, attachment=False):
    if not isinstance(url, str) or not re.fullmatch(r"[a-zA-Z0-9:/._-]+", url):
        return None
    try:
        link = urlsplit(url)
    except ValueError:
        return None
    if link.scheme or link.netloc:
        if link.scheme != "https" or not origin or link.netloc.lower() != urlsplit(origin).netloc.lower():
            return None
    prefix = rf"/api/v3/requests/{re.escape(ticket)}/(?:(?:notifications|notes|conversations)/[0-9]+/|resolution/)?"
    suffix = r"attachments/[0-9]+/(?:_?download)" if attachment else r"images/[0-9]+"
    return link.path if re.fullmatch(prefix + suffix, link.path) else None


def sources(card):
    request = card["raw_request"]["request"]
    yield "request", request
    if isinstance(request.get("resolution"), dict):
        yield "resolution", request["resolution"]
    for event in reversed(card["events"]):
        for kind in ("note", "notification", "conversation"):
            item = (event.get("detail") or {}).get(kind)
            if isinstance(item, dict):
                yield f"{kind}/{item.get('id', '')}", item


def discover(card, ticket, origin):
    paths = {}
    skipped = 0
    for source, item in sources(card):
        parser = ImageTags()
        for field in ("description", "content", "resolution_content"):
            if isinstance(item.get(field), str):
                parser.feed(item[field])
        parser.close()
        urls = [(url, False) for url in parser.urls]
        for file in item.get("attachments") or []:
            if not isinstance(file, dict):
                continue
            name = file.get("name") or file.get("file_name") or ""
            mime = file.get("content_type") or file.get("mime_type") or ""
            if re.search(r"\.(png|jpe?g|bmp|gif)$", str(name), re.I) or str(mime).startswith("image/"):
                urls.append((file.get("content_url"), True))
        for url, attached in urls:
            path = image_path(url, ticket, origin, attachment=attached)
            if path:
                paths.setdefault(path, source)
            else:
                skipped += 1
    return paths, skipped


def recognize(data):
    if not data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"BM", b"GIF87a", b"GIF89a")):
        return {"status": "unsupported"}
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(OCR_SCRIPT)],
                            input=data, capture_output=True, timeout=20, check=True,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    fields = json.loads(result.stdout)
    if fields["status"] != "ok":
        return fields
    texts = fields["texts"]
    text = (texts.get("ru") or texts.get("en-US") or "").strip()
    if not text:
        return {"status": "empty"}
    # Preserve alternative Latin readings of mixed-script part numbers.
    codes = [word for word in texts.get("en-US", "").split()
             if re.search("[0-9]", word) and word not in text]
    if codes:
        text += "\nOCR en-US (варианты кодов): " + " ".join(dict.fromkeys(codes))[:500]
    return {"status": "ok", "text": text}


def collect_images(api, ticket, card):
    if str(card["raw_request"]["request"]["id"]) != ticket or not re.fullmatch("[1-9][0-9]*", ticket):
        raise ValueError("Ticket mismatch")
    paths, skipped = discover(card, ticket, api.cfg["base_url"])
    records = []
    seen = {}
    remaining = MAX_TOTAL
    chars = MAX_TEXT
    deadline = time.monotonic() + 90
    for path, source in paths.items():
        if (len(records) >= MAX_REQUESTS or len(seen) >= MAX_IMAGES or not remaining
                or not chars or time.monotonic() >= deadline):
            break
        entry = {"source": source, "path": path}
        records.append(entry)
        try:
            data, _ = api.read_bytes(path, limit=min(remaining, MAX_IMAGE))
            remaining -= len(data)
            digest = hashlib.sha256(data).hexdigest()
            if digest in seen:
                entry.update(status="duplicate", original=seen[digest])
                continue
            seen[digest] = path
            entry["status"] = "ocr_failed"
            entry.update(recognize(data))
            if "text" in entry:
                size = min(chars, 4000)
                if len(entry["text"]) > size:
                    entry["truncated"] = True
                    entry["text"] = entry["text"][:size]
                chars -= len(entry["text"])
        except Exception as error:
            entry.setdefault("status", "download_failed")
            entry["error"] = type(error).__name__
    return {"items": records, "skipped_links": skipped, "over_limit": len(paths) - len(records)}
