"""Load a Google Doc for the read-aloud server. Standard library only.

Uses the read-only Google sign-in saved by translation_review.py, so sign in
there once first. Struck-through text, tables, images and the reference list
are left out because they are not meant to be read aloud.
"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

TOKEN_FILE = Path.home() / ".config" / "translation-review" / "token.json"
TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_API = "https://www.googleapis.com/drive/v3/files/"
DOC_ID_RE = re.compile(r"/d/([A-Za-z0-9_-]{20,})|^([A-Za-z0-9_-]{20,})$")
SIGN_IN = ("Google へのログインが必要です。translation_review.py を起動し、"
           "「Drive から読み込む」で一度ログインしてからやり直してください。")

_access = {"token": None, "expires": 0.0}


class DocError(Exception):
    pass


# ---------- download ----------

def access_token():
    if _access["token"] and time.time() < _access["expires"] - 60:
        return _access["token"]
    try:
        saved = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        form = {k: saved[k] for k in ("client_id", "client_secret", "refresh_token")}
    except (OSError, ValueError, KeyError):
        raise DocError(SIGN_IN)
    try:
        expires = datetime.fromisoformat(saved["expiry"].replace("Z", "")[:19]).replace(tzinfo=timezone.utc).timestamp()
    except (KeyError, AttributeError, ValueError):
        expires = 0.0
    if saved.get("token") and time.time() < expires - 60:
        _access.update(token=saved["token"], expires=expires)
        return _access["token"]
    form["grant_type"] = "refresh_token"
    try:
        with urllib.request.urlopen(TOKEN_URL, urllib.parse.urlencode(form).encode(), timeout=30) as r:
            new = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (400, 401):  # revoked or expired
            raise DocError(SIGN_IN)
        raise DocError(f"Google のログイン情報を更新できませんでした (HTTP {e.code})")
    except OSError as e:
        raise DocError(f"Google に接続できませんでした: {e}")
    _access.update(token=new["access_token"], expires=time.time() + new.get("expires_in", 0))
    return _access["token"]


def drive_get(path, params):
    req = urllib.request.Request(DRIVE_API + path + "?" + urllib.parse.urlencode(params),
                                 headers={"Authorization": "Bearer " + access_token()})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise DocError(SIGN_IN)
        if e.code == 404:
            raise DocError("ドキュメントが見つかりません (URL と、ログイン中のアカウントのアクセス権を確認してください)")
        raise DocError(f"Google ドキュメントを取得できませんでした (HTTP {e.code})")
    except OSError as e:
        raise DocError(f"Google に接続できませんでした: {e}")


def fetch(ref):
    """Return (document name, text in the text.txt format) for a URL or ID."""
    m = DOC_ID_RE.search(ref.strip())
    if not m:
        raise DocError("Google ドキュメントの URL または ID として認識できません")
    file_id = m.group(1) or m.group(2)
    info = json.loads(drive_get(file_id, {"fields": "name,mimeType", "supportsAllDrives": "true"}))
    if info.get("mimeType") != "application/vnd.google-apps.document":
        raise DocError(f"「{info.get('name')}」は Google ドキュメントではありません")
    md = drive_get(file_id + "/export", {"mimeType": "text/markdown"}).decode("utf-8-sig")
    text = to_text(md)
    if not text:
        raise DocError(f"「{info.get('name')}」に読み上げる文がありません")
    return info.get("name", ""), text


# ---------- Markdown -> text.txt format ----------

SKIP_SECTIONS = {"references", "bibliography", "works cited", "literature cited"}
ABBR = re.compile(r"(?:\b(?:Figs?|e\.g|i\.e|et al|vs|cf|approx|Nos?|Eqs?|Refs?|spp?|ca|Inc|Co|Ltd|Corp|St|Dr|Mr|Ms|Prof)"
                  r"|\b[A-Z])\.$")


def clean(s):
    """Markdown inline text -> plain text."""
    s = re.sub(r"!\[[^\]]*\](?:\([^)]*\)|\[[^\]]*\])?", "", s)                # images
    s = re.sub(r"(?<!\\)\[\^[^\]]+\]", "", s)                               # footnote marks
    s = re.sub(r"(?<!\\)\[((?:[^\[\]\\]|\\.)*)\]\((?:[^()]|\([^()]*\))*\)", r"\1", s)  # links
    s = re.sub(r"<(https?://[^>]*)>", r"\1", s)
    s = s.replace("**", "")
    s = re.sub(r"(?<![\\\w*])\*((?:[^*\\]|\\.)+)\*(?!\w)", r"\1", s)          # italics
    s = re.sub(r"\\([^A-Za-z0-9\s])", r"\1", s)                                     # escapes
    return re.sub(r"\s+", " ", s).strip()


def split_sentences(s):
    out, start = [], 0
    for m in re.finditer(r"[.!?][)\]”\"’']*\s+(?=[A-Z'‘“\"(\[0-9]|[a-z]+[A-Z])", s):
        head = s[start:m.end()].strip()
        # not after an abbreviation, nor between "Fig. 1." and its caption
        if ABBR.search(head) or re.fullmatch(r"(?:Fig|Table)\w*\.? \d+\.", head):
            continue
        out.append(head)
        start = m.end()
    out.append(s[start:].strip())
    return [x for x in out if x]


def to_text(md):
    # drop image data, then everything struck through
    md = re.sub(r"(?m)^\[[^\]]+\]: *<?data:.*$", "", md)
    md = "\n".join(re.sub(r"(?<!\\)~~.*?(?<!\\)~~", "", line) for line in md.splitlines())

    chapters, parents, skip_level = [["", []]], {}, 0
    for raw in md.splitlines():
        line = raw.strip()
        h = re.match(r"(#{1,6})\s+(.*)", line)
        if h:
            level, title = len(h.group(1)), clean(h.group(2))
            if skip_level and level > skip_level:
                continue
            skip_level = level if title.lower().rstrip(":.") in SKIP_SECTIONS else 0
            parents = {k: v for k, v in parents.items() if k < level}
            if title and not skip_level:
                chapters.append([f"{parents[max(parents)]}: {title}" if parents else title, []])
                parents[level] = title
            continue
        if skip_level or line.startswith(("|", "```")) or re.fullmatch(r"[-*_ ]*", line):
            continue
        text = clean(re.sub(r"^(?:>\s*|[-*+]\s+|\d+\.\s+)+", "", line)).replace("||", "| |")
        if re.search(r"\w", text):
            chapters[-1][1].append(split_sentences(text))
    return "\n\n".join(
        "\n\n".join(([f"# {title}"] if title else []) + ["\n".join(p) for p in paras])
        for title, paras in chapters if paras)
