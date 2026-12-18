"""Read ServiceDesk Plus v3 data from the configured server only."""
import json
import re
from urllib.parse import urlencode, urlsplit
from urllib.request import build_opener, Request

from setup_agent import https
from telegram_delivery import NoRedirect


def safe_url(base, path):
    base = https(base, origin=True)
    if not re.fullmatch(r"/api/v3/requests(?:/[a-zA-Z0-9_-]+)*", path):
        raise ValueError("Unexpected ServiceDesk path")
    return base + path


class API:
    def __init__(self, config):
        self.cfg = config

    def _open(self, path, params=None, *, accept="application/vnd.manageengine.sdp.v3+json"):
        url = safe_url(self.cfg["base_url"], path)
        if params:
            url += "?" + urlencode(params)
        req = Request(url, headers={
            "Accept": accept,
            self.cfg["auth_header"]: self.cfg.get("auth_prefix", "") + self.cfg["api_key"],
        })
        return build_opener(NoRedirect()).open(req, timeout=30)

    def read_bytes(self, path, *, limit):
        with self._open(path, accept="*/*") as response:
            data = response.read(limit + 1)
            if len(data) > limit:
                raise ValueError("Attachment too large")
            return data, response.headers

    def get(self, path, params=None):
        with self._open(path, params) as response:
            return json.load(response)


def export(api, ticket):
    if not re.fullmatch(r"[1-9][0-9]*", ticket):
        raise ValueError("Invalid ticket")
    root = "/api/v3/requests/" + ticket
    card = api.get(root)
    if str(card["request"]["id"]) != ticket:
        raise ValueError("Ticket mismatch")
    events = []
    seen = set()
    for _ in range(100):
        params = {"list_info": {"start_index": len(events) + 1,
                                "row_count": 100, "sort_order": "asc"}, "notes": True}
        page = api.get(root + "/conversations", {"input_data": json.dumps(params)})
        for row in page["conversations"]:
            link = urlsplit(row["content_url"])
            if (link.netloc or link.scheme or link.query or link.fragment
                    or not link.path.startswith(root + "/") or link.path in seen):
                raise ValueError("Unexpected conversation link")
            seen.add(link.path)
            events.append({"summary": row, "detail": api.get(link.path)})
        if page["list_info"]["has_more_rows"] is False:
            return dict(raw_request=card, events=events, errors=[],
                        coverage=dict(conversation_pages="complete", details="complete",
                                      attachments="metadata_only"))
        if not page["conversations"]:
            break
    raise ValueError("Incomplete conversations")
