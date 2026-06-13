#!/usr/bin/env python3
"""Google Workspace MCP server for the Claude WebUI (Gmail + Calendar + Drive).

Reuses the existing Google OAuth credentials at ~/.hermes/google_token.json
(refresh_token → permanent, no re-consent). Scoped deliberately:

  • Gmail    — read + draft only (search, read, list_labels, create_draft).
               NO send / delete / trash, even though the token has gmail.send.
  • Calendar — read + create events (list_events, create_event). NO delete.
  • Drive    — read only (search, read/export). NO write / delete.

Run with a Python that has `mcp` + `google-api-python-client` (the Hermes agent
venv). Spawned over stdio by the WebUI harness (api/claude_harness.py).
"""
import base64
import io
from email.mime.text import MIMEText
from pathlib import Path

import functools

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload
from mcp.server.fastmcp import FastMCP

TOKEN_PATH = Path.home() / ".hermes" / "google_token.json"
ATTACH_DIR = Path.home() / ".hermes" / "webui" / "email-attachments"

mcp = FastMCP("google")


def _friendly(fn):
    """Translate Google API errors into clear, actionable messages instead of
    raising raw tracebacks at the agent — most importantly the 'API not enabled
    for this Cloud project' 403, which needs a one-time console toggle."""
    @functools.wraps(fn)
    def wrap(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except HttpError as e:
            msg = str(e)
            if "accessNotConfigured" in msg or "has not been used in project" in msg:
                api = fn.__name__.split("_")[0]
                return {
                    "error": f"The Google {api.title()} API is not enabled for your "
                             f"Cloud project. Enable it once at "
                             f"https://console.cloud.google.com/apis/library "
                             f"(search '{api.title()} API'), wait ~1 min, then retry.",
                    "needs_api_enable": True,
                }
            return {"error": msg[:400]}
    return wrap


def _creds():
    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH))
    if not creds.valid:
        creds.refresh(Request())
        TOKEN_PATH.write_text(creds.to_json())
    return creds


def _service(api: str, version: str):
    return build(api, version, credentials=_creds(), cache_discovery=False)


def _headers(payload):
    return {h["name"]: h["value"] for h in payload.get("headers", []) or []}


def _extract_body(payload) -> str:
    def dec(data):
        return base64.urlsafe_b64decode(data.encode()).decode("utf-8", "replace") if data else ""

    body = payload.get("body", {}) or {}
    if body.get("data"):
        return dec(body["data"])
    for part in payload.get("parts", []) or []:
        if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
            return dec(part["body"]["data"])
    for part in payload.get("parts", []) or []:
        nested = _extract_body(part)
        if nested:
            return nested
    return ""


# ── Gmail (read + draft only) ────────────────────────────────────────────────
@mcp.tool()
@_friendly
def gmail_list_labels() -> list:
    """List the Gmail labels (name + id) in the account."""
    svc = _service("gmail", "v1")
    res = svc.users().labels().list(userId="me").execute()
    return [{"id": l["id"], "name": l["name"]} for l in res.get("labels", [])]


@mcp.tool()
@_friendly
def gmail_search(query: str, max_results: int = 10) -> list:
    """Search Gmail with a Gmail query (e.g. 'from:bob is:unread', 'subject:invoice newer_than:7d').
    Returns {id, from, subject, date, snippet} per message."""
    svc = _service("gmail", "v1")
    res = svc.users().messages().list(userId="me", q=query, maxResults=max(1, min(max_results, 25))).execute()
    out = []
    for m in res.get("messages", []) or []:
        full = svc.users().messages().get(
            userId="me", id=m["id"], format="metadata",
            metadataHeaders=["From", "Subject", "Date"]).execute()
        h = _headers(full.get("payload", {}))
        out.append({"id": m["id"], "from": h.get("From", ""), "subject": h.get("Subject", ""),
                    "date": h.get("Date", ""), "snippet": full.get("snippet", "")})
    return out


@mcp.tool()
@_friendly
def gmail_read(message_id: str) -> dict:
    """Read a full Gmail message by id. Returns headers + plain-text body."""
    svc = _service("gmail", "v1")
    full = svc.users().messages().get(userId="me", id=message_id, format="full").execute()
    payload = full.get("payload", {})
    h = _headers(payload)
    return {"from": h.get("From", ""), "to": h.get("To", ""), "subject": h.get("Subject", ""),
            "date": h.get("Date", ""), "body": _extract_body(payload)[:20000]}


def _safe_name(name: str, fallback: str) -> str:
    """Strip any path components / nulls from an attachment filename so it can't
    escape the save directory (path-traversal guard)."""
    name = (name or "").replace("\x00", "").strip()
    name = Path(name).name  # drop directories — keep only the leaf name
    return name or fallback


@mcp.tool()
@_friendly
def gmail_save_attachments(message_id: str, only_images: bool = True, max_files: int = 20) -> dict:
    """Download a Gmail message's attachments to local disk and return their file PATHS.

    Use this whenever the user wants you to look at / read something ATTACHED to an
    email — an image, photo, screenshot, color palette, chart, scan, PDF page, etc.
    The other Gmail tools only return text; this saves the actual files so you can SEE
    them. By default only image/* attachments are saved (set only_images=False for all).

    AFTER calling this, use the Read tool on each returned `path` to view the image
    (Read renders images visually), then report what you see (e.g. the hex codes).

    Returns {message_id, dir, count, saved:[{filename, path, mimeType, bytes}], skipped, next}.
    """
    svc = _service("gmail", "v1")
    full = svc.users().messages().get(userId="me", id=message_id, format="full").execute()

    found = []  # (filename, mimeType, attachment_id)

    def walk(part):
        body = part.get("body", {}) or {}
        filename = part.get("filename") or ""
        att_id = body.get("attachmentId")
        if filename and att_id:
            found.append((filename, part.get("mimeType", ""), att_id))
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(full.get("payload", {}))

    wanted = [f for f in found if (f[1] or "").startswith("image/")] if only_images else found
    skipped = len(found) - len(wanted)
    wanted = wanted[: max(1, min(max_files, 50))]

    out_dir = ATTACH_DIR / _safe_name(message_id, "msg")
    out_dir.mkdir(parents=True, exist_ok=True)

    saved = []
    for idx, (filename, mime, att_id) in enumerate(wanted):
        att = svc.users().messages().attachments().get(
            userId="me", messageId=message_id, id=att_id).execute()
        data = att.get("data", "")
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)) if data else b""
        dest = out_dir / _safe_name(filename, f"attachment_{idx}")
        if dest.exists():                       # don't clobber same-named files
            dest = out_dir / f"{idx}_{dest.name}"
        dest.write_bytes(raw)
        saved.append({"filename": dest.name, "path": str(dest), "mimeType": mime, "bytes": len(raw)})

    return {"message_id": message_id, "dir": str(out_dir), "count": len(saved),
            "saved": saved, "skipped": skipped,
            "next": "Use the Read tool on each saved `path` to view the image(s), then report what they show."}


@mcp.tool()
@_friendly
def gmail_create_draft(to: str, subject: str, body: str, cc: str = "") -> dict:
    """Create a Gmail DRAFT (does NOT send — it waits in Gmail for you to review/send).
    Returns the draft id."""
    svc = _service("gmail", "v1")
    msg = MIMEText(body)
    msg["to"] = to
    msg["subject"] = subject
    if cc:
        msg["cc"] = cc
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    draft = svc.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()
    return {"draft_id": draft["id"], "status": "draft created (not sent)"}


# ── Calendar (read + create) ─────────────────────────────────────────────────
@mcp.tool()
@_friendly
def calendar_list_events(time_min: str = "", time_max: str = "", max_results: int = 10) -> list:
    """List upcoming Calendar events. time_min/time_max are RFC3339 (e.g. '2026-06-05T00:00:00Z');
    omit time_min to start from now. Returns {id, summary, start, end, location}."""
    from datetime import datetime, timezone
    svc = _service("calendar", "v3")
    tmin = time_min or datetime.now(timezone.utc).isoformat()
    kwargs = {"calendarId": "primary", "timeMin": tmin, "singleEvents": True,
              "orderBy": "startTime", "maxResults": max(1, min(max_results, 25))}
    if time_max:
        kwargs["timeMax"] = time_max
    res = svc.events().list(**kwargs).execute()
    out = []
    for e in res.get("items", []) or []:
        out.append({"id": e.get("id"), "summary": e.get("summary", "(no title)"),
                    "start": (e.get("start") or {}).get("dateTime") or (e.get("start") or {}).get("date"),
                    "end": (e.get("end") or {}).get("dateTime") or (e.get("end") or {}).get("date"),
                    "location": e.get("location", "")})
    return out


@mcp.tool()
@_friendly
def calendar_create_event(summary: str, start: str, end: str, description: str = "",
                          location: str = "", attendees: str = "") -> dict:
    """Create a Calendar event. start/end are RFC3339 datetimes (e.g. '2026-06-05T15:00:00-05:00').
    attendees = comma-separated emails (optional). Returns the event id + link."""
    svc = _service("calendar", "v3")
    body = {"summary": summary, "description": description, "location": location,
            "start": {"dateTime": start}, "end": {"dateTime": end}}
    if attendees.strip():
        body["attendees"] = [{"email": a.strip()} for a in attendees.split(",") if a.strip()]
    ev = svc.events().insert(calendarId="primary", body=body).execute()
    return {"event_id": ev.get("id"), "htmlLink": ev.get("htmlLink"), "status": "created"}


# ── Drive (read only) ────────────────────────────────────────────────────────
@mcp.tool()
@_friendly
def drive_search(query: str, max_results: int = 10) -> list:
    """Search Drive files by name/content. `query` is a plain string (matched against name & full text).
    Returns {id, name, mimeType, modifiedTime}."""
    svc = _service("drive", "v3")
    safe = query.replace("'", "\\'")
    q = f"(name contains '{safe}' or fullText contains '{safe}') and trashed = false"
    res = svc.files().list(q=q, pageSize=max(1, min(max_results, 25)), spaces="drive",
                           fields="files(id,name,mimeType,modifiedTime)").execute()
    return res.get("files", [])


@mcp.tool()
@_friendly
def drive_read(file_id: str) -> dict:
    """Read a Drive file's text content. Google Docs/Sheets/Slides are exported to text;
    plain-text files are downloaded. Returns {name, mimeType, text}."""
    svc = _service("drive", "v3")
    meta = svc.files().get(fileId=file_id, fields="id,name,mimeType").execute()
    mime = meta.get("mimeType", "")
    export_map = {
        "application/vnd.google-apps.document": "text/plain",
        "application/vnd.google-apps.spreadsheet": "text/csv",
        "application/vnd.google-apps.presentation": "text/plain",
    }
    buf = io.BytesIO()
    if mime in export_map:
        req = svc.files().export_media(fileId=file_id, mimeType=export_map[mime])
    else:
        req = svc.files().get_media(fileId=file_id)
    dl = MediaIoBaseDownload(buf, req)
    done = False
    while not done:
        _, done = dl.next_chunk()
    text = buf.getvalue().decode("utf-8", "replace")[:20000]
    return {"name": meta.get("name"), "mimeType": mime, "text": text}


if __name__ == "__main__":
    mcp.run()
