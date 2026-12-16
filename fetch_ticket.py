"""
title: Zammad Fetch
description: Fetch a Zammad ticket by ID including metadata, articles (messages/notes) and image attachments via the REST API.
"""

import base64
import html
import mimetypes
import os
import re
import requests
from pydantic import BaseModel, Field

# Formats accepted by the common vision model APIs.
IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")


def _headers(api_key: str) -> dict:
    token = api_key or os.getenv("ZAMMAD_API_KEY")
    if not token:
        return {}
    return {
        "Authorization": f"Token token={token}",
        "Accept": "application/json",
    }


def _html_to_text(content_html: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", content_html, flags=re.S | re.I)
    s = re.sub(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', r"[\2](\1)", s, flags=re.S | re.I)
    s = re.sub(r"<img[^>]*>", "[inline image]", s, flags=re.I)
    s = re.sub(r"<li[^>]*>", "- ", s, flags=re.I)
    s = re.sub(r"</li>", "\n", s, flags=re.I)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</p>", "\n\n", s, flags=re.I)
    s = re.sub(r"</(div|ul|ol|tr|table|h[1-6])>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n[ \t]+", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _attachment_type(att: dict) -> str:
    prefs = att.get("preferences") or {}
    ctype = prefs.get("Content-Type") or prefs.get("Mime-Type") or ""
    if not ctype:
        ctype = mimetypes.guess_type(att.get("filename") or "")[0] or ""
    return ctype.split(";")[0].strip().lower()


def _format_size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{max(1, size // 1024)} KB"


class Tools:
    class Valves(BaseModel):
        ZAMMAD_URL: str = Field(
            default="https://zammad.example.com",
            description="Base URL of the Zammad instance, e.g. https://zammad.example.com",
        )
        ZAMMAD_API_KEY: str = Field(
            default="",
            description="Zammad API access token. Falls back to the ZAMMAD_API_KEY environment variable if empty.",
        )
        INCLUDE_IMAGES: bool = Field(
            default=True,
            description="Pass image attachments (PNG, JPEG, GIF, WebP) to the model. Requires native function calling and a vision-capable model.",
        )
        MAX_IMAGES: int = Field(
            default=10,
            description="Maximum number of images passed to the model per ticket. The most recent images are preferred.",
        )
        MAX_IMAGE_SIZE_MB: float = Field(
            default=3.0,
            description="Images larger than this are listed but not passed to the model.",
        )

    def __init__(self):
        self.valves = self.Valves()

    def _download_image(self, base_url: str, headers: dict, ticket_id: int, article_id, att: dict):
        try:
            resp = requests.get(
                f"{base_url}/api/v1/ticket_attachment/{ticket_id}/{article_id}/{att.get('id')}",
                headers={**headers, "Accept": "*/*"},
                timeout=30,
            )
        except requests.RequestException:
            return None
        if not resp.ok or len(resp.content) > self.valves.MAX_IMAGE_SIZE_MB * 1024 * 1024:
            return None
        ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype not in IMAGE_TYPES:
            ctype = _attachment_type(att)
        if ctype not in IMAGE_TYPES:
            return None
        return f"data:{ctype};base64,{base64.b64encode(resp.content).decode('ascii')}"

    def fetch_zammad_ticket(
        self,
        ticket_id: int = Field(
            ...,
            description="The numeric ID of the Zammad ticket to fetch.",
        ),
        include_articles: bool = True,
        include_images: bool = True,
    ):
        """
        Fetch a Zammad ticket by ID and return its metadata together with the
        ticket's articles converted to Markdown-like plain text. Image attachments
        (screenshots, photos, inline images) are passed along so they can be viewed.
        :param ticket_id: The numeric ID of the Zammad ticket to fetch.
        :param include_articles: Include the ticket's articles (messages and notes).
        :param include_images: Include image attachments of the articles. Set to false if the images are not needed.
        """
        headers = _headers(self.valves.ZAMMAD_API_KEY)
        base_url = self.valves.ZAMMAD_URL.rstrip("/")
        if not headers:
            return "Error: no Zammad API token configured."

        try:
            resp = requests.get(
                f"{base_url}/api/v1/tickets/{ticket_id}",
                headers=headers,
                params={"expand": "true"},
                timeout=15,
            )
        except requests.RequestException as e:
            return f"Error contacting Zammad: {e}"

        if resp.status_code == 404:
            return f"Ticket not found: {ticket_id}"
        if resp.status_code in (401, 403):
            return f"Access denied for ticket: {ticket_id}"
        if not resp.ok:
            return f"Error fetching ticket {ticket_id}: HTTP {resp.status_code}"

        t = resp.json()
        link = f"{base_url}/#ticket/zoom/{t.get('id')}"
        lines = [
            f"# Ticket #{t.get('number', '?')}: {t.get('title') or '(no title)'}",
            f"Source: {link}",
            f"State: {t.get('state', '?')}",
            f"Priority: {t.get('priority', '?')}",
            f"Group: {t.get('group', '?')}",
            f"Owner: {t.get('owner', '?')}",
            f"Customer: {t.get('customer', '?')}",
            f"Organization: {t.get('organization', '?')}",
            f"Created: {t.get('created_at', '?')}",
            f"Updated: {t.get('updated_at', '?')}",
        ]

        if not include_articles:
            return "\n".join(lines)

        try:
            ar = requests.get(
                f"{base_url}/api/v1/ticket_articles/by_ticket/{ticket_id}",
                headers=headers,
                params={"expand": "true"},
                timeout=15,
            )
        except requests.RequestException as e:
            lines.append("")
            lines.append(f"Error fetching articles: {e}")
            return "\n".join(lines)

        if not ar.ok:
            lines.append("")
            lines.append(f"Error fetching articles: HTTP {ar.status_code}")
            return "\n".join(lines)

        articles = ar.json() or []
        want_images = include_images and self.valves.INCLUDE_IMAGES
        max_bytes = self.valves.MAX_IMAGE_SIZE_MB * 1024 * 1024

        # Pick the most recent image attachments within the limits.
        selected = set()
        if want_images:
            for a in reversed(articles):
                for att in reversed(a.get("attachments") or []):
                    if len(selected) >= self.valves.MAX_IMAGES:
                        break
                    try:
                        size = int(att.get("size") or 0)
                    except (TypeError, ValueError):
                        size = 0
                    if _attachment_type(att) in IMAGE_TYPES and size <= max_bytes:
                        selected.add((a.get("id"), att.get("id")))

        images = []
        lines.append("")
        lines.append(f"## Articles ({len(articles)})")
        for a in articles:
            sender = a.get("sender", "?")
            atype = a.get("type", "?")
            frm = a.get("from") or "?"
            to = a.get("to") or ""
            created = a.get("created_at", "?")
            internal = a.get("internal", False)
            subject = a.get("subject") or ""
            body = a.get("body") or ""
            if (a.get("content_type") or "").lower().startswith("text/html"):
                body = _html_to_text(body)
            else:
                body = body.strip()

            lines.append("")
            header = f"### [{created}] {sender}/{atype}"
            if internal:
                header += " (internal)"
            lines.append(header)
            lines.append(f"From: {frm}")
            if to:
                lines.append(f"To: {to}")
            if subject:
                lines.append(f"Subject: {subject}")
            lines.append("")
            lines.append(body)

            attachments = a.get("attachments") or []
            if attachments:
                lines.append("")
                lines.append("Attachments:")
            for att in attachments:
                filename = att.get("filename") or "(unnamed)"
                ctype = _attachment_type(att) or "unknown type"
                try:
                    size = _format_size(int(att.get("size") or 0))
                except (TypeError, ValueError):
                    size = "? KB"
                entry = f"- {filename} ({ctype}, {size})"
                if (a.get("id"), att.get("id")) in selected:
                    data = self._download_image(base_url, headers, ticket_id, a.get("id"), att)
                    if data:
                        images.append(
                            {
                                "image": len(images) + 1,
                                "article_created": created,
                                "filename": filename,
                                "data": data,
                            }
                        )
                        entry += f" - attached as image {len(images)}"
                lines.append(entry)

        text = "\n".join(lines)
        if not images:
            return text
        # Open WebUI moves base64 data URIs out of the result and hands them to the model as images.
        return {"ticket": text, "images": images}
