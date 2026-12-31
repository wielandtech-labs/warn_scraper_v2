"""Helper for the news-audit skill: talks to the warnindex.com admin news API.

Stdlib only (never imports warn_v2), so it runs under any Python with no venv.

    python news_audit.py queue [N]        kept stories nobody has audited, one per line
    python news_audit.py submit ID ...    these of the last queue are wrong, the rest are right
    python news_audit.py submit none      all of the last queue are right

The admin API key comes from $WARNINDEX_ADMIN_KEY or ~/.warnindex/admin-key and
is never printed. $WARNINDEX_BASE_URL overrides https://warnindex.com.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

BASE = os.environ.get("WARNINDEX_BASE_URL", "https://warnindex.com").rstrip("/")
UA = "WARNIndexNewsAudit/1.0 (+https://warnindex.com/about)"
# The ids of the last queue: submit marks them all, so none can be forgotten.
QUEUE = Path(tempfile.gettempdir()) / "news-audit-queue.json"


def _key() -> str:
    key = os.environ.get("WARNINDEX_ADMIN_KEY")
    if not key:
        path = Path.home() / ".warnindex" / "admin-key"
        if not path.exists():
            sys.exit(f"no admin key: set WARNINDEX_ADMIN_KEY or create {path}")
        key = path.read_text(encoding="utf-8").strip()
    return key


def _request(method: str, path: str, body: dict | None = None):
    req = urllib.request.Request(
        f"{BASE}/api/admin/articles/{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"User-Agent": UA, "Accept": "application/json",
                 "Content-Type": "application/json", "Authorization": f"Bearer {_key()}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            ctype, payload = resp.headers.get("content-type", ""), resp.read()
    except urllib.error.HTTPError as e:
        sys.exit(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:500]}")
    # Unknown /api paths return the SPA shell with a 200: insist on JSON.
    if "json" not in ctype:
        sys.exit(f"non-JSON response ({ctype}) - is the API deployed?")
    return json.loads(payload)


def queue(n: str = "200") -> None:
    items = _request("GET", f"unaudited?limit={int(n)}")
    QUEUE.write_text(json.dumps([i["id"] for i in items]), encoding="utf-8")
    print(f"{len(items)} stories: id | employer (parent) | places of its notices | "
          "topic, date, site | headline")
    for i in items:
        parent = f" ({i['parent']})" if i["parent"] else ""
        places = ", ".join(i["places"][:12]) + (", ..." if len(i["places"]) > 12 else "")
        print(f"{i['id']} | {i['employer']}{parent} | {places} | "
              f"{i['topic']}, {i['published_on']}, {i['source_name']} | {i['title']}")


def submit(*ids: str) -> None:
    if not ids:
        sys.exit("name the wrong ids, or none")
    if not QUEUE.exists():
        sys.exit("no queue to submit: run queue first")
    checked = json.loads(QUEUE.read_text(encoding="utf-8"))
    wrong = [] if ids == ("none",) else [int(i) for i in ids]
    if unknown := set(wrong) - set(checked):
        sys.exit(f"not in the last queue: {sorted(unknown)}")
    print(json.dumps(_request("POST", "audit", {"checked": checked, "wrong": wrong})))
    QUEUE.unlink()


COMMANDS = {"queue": queue, "submit": submit}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        sys.exit(__doc__)
    COMMANDS[sys.argv[1]](*sys.argv[2:])
