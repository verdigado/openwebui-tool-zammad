"""
title: Zammad Fetch
description: Fetch a Zammad ticket by ID including metadata, articles (messages/notes) and images via the REST API.
"""

import base64
import html
import io
import mimetypes
import os
import re
import requests
from pydantic import BaseModel, Field

# Formats accepted by the common vision model APIs.
IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
# Zammad rewrites inline "cid:" images in article bodies to attachment download URLs.
INLINE_IMG = re.compile(
    r'<img\b[^>]*?\bsrc="[^"]*?/api/v1/ticket_attachment/(\d+)/(\d+)/(\d+)[^"]*"[^>]*>',
    re.I,
)
DATA_IMG = re.compile(
    r'<img\b[^>]*?\bsrc="data:(image/[a-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)"[^>]*>',
    re.I,
)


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


def _attachment_size(att: dict):
    try:
        return int(att.get("size"))
    except (TypeError, ValueError):
        return None


def _format_size(size) -> str:
    if size is None:
        return "? KB"
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{max(1, size // 1024)} KB"


def _sniff_image_type(data: bytes):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _gif_to_png(data: bytes):
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            img.seek(0)
            out = io.BytesIO()
            img.convert("RGBA").save(out, format="PNG")
            return out.getvalue()
    except Exception:
        return None


def _image_data_uri(content: bytes):
    # Declared types are not reliable, models reject images whose data does not match the type.
    ctype = _sniff_image_type(content)
    if ctype == "image/gif":
        # Animated GIFs are rejected by several model APIs, pass the first frame as PNG.
        content = _gif_to_png(content)
        ctype = "image/png"
    if not content or ctype not in IMAGE_TYPES:
        return None
    return f"data:{ctype};base64,{base64.b64encode(content).decode('ascii')}"


def _is_html(article: dict) -> bool:
    return (article.get("content_type") or "").lower().startswith("text/html")


def _image_candidates(article: dict) -> list:
    """
    All images of an article in display order as (key, attachment, is_inline) tuples.
    Inline images come from the body and the "inline_attachments" key (Zammad 6.x+),
    regular ones from "attachments". Images embedded as data URIs in the body have no
    attachment; their key is ("data", article_id, index).
    """
    article_id = article.get("id")
    inline_meta = {att.get("id"): att for att in article.get("inline_attachments") or []}
    candidates = []
    seen = set()

    if _is_html(article):
        body = article.get("body") or ""
        for m in INLINE_IMG.finditer(body):
            if int(m.group(2)) != article_id:
                continue
            att_id = int(m.group(3))
            if att_id in seen:
                continue
            seen.add(att_id)
            candidates.append(((article_id, att_id), inline_meta.get(att_id) or {"id": att_id}, True))
        for i, m in enumerate(DATA_IMG.finditer(body)):
            if m.group(1).lower() in IMAGE_TYPES:
                size = len(re.sub(r"\s", "", m.group(2))) * 3 // 4
                candidates.append((("data", article_id, i), {"size": size}, True))

    for att_id, att in inline_meta.items():
        if att_id not in seen and _attachment_type(att) in IMAGE_TYPES:
            seen.add(att_id)
            candidates.append(((article_id, att_id), att, True))

    for att in article.get("attachments") or []:
        if att.get("id") not in seen and _attachment_type(att) in IMAGE_TYPES:
            candidates.append(((article_id, att.get("id")), att, False))

    return candidates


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
            description="Pass images (inline images and PNG, JPEG, GIF, WebP attachments) to the model. Requires native function calling and a vision-capable model.",
        )
        MAX_IMAGES: int = Field(
            default=10,
            description="Maximum number of images passed to the model per ticket. The most recent images are preferred.",
        )
        MAX_IMAGE_SIZE_MB: float = Field(
            default=3.0,
            description="Images larger than this are not passed to the model.",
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
        return _image_data_uri(resp.content)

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
        ticket's articles converted to Markdown-like plain text. Images in the
        articles (screenshots, photos, inline images) are passed along so they can be viewed.
        :param ticket_id: The numeric ID of the Zammad ticket to fetch.
        :param include_articles: Include the ticket's articles (messages and notes).
        :param include_images: Include the images of the articles. Set to false if the images are not needed.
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
        candidates = {a.get("id"): _image_candidates(a) for a in articles}
        max_bytes = self.valves.MAX_IMAGE_SIZE_MB * 1024 * 1024

        # Pick the most recent images within the limits.
        selected = set()
        if include_images and self.valves.INCLUDE_IMAGES:
            for a in reversed(articles):
                for key, att, _ in reversed(candidates[a.get("id")]):
                    size = _attachment_size(att)
                    if len(selected) < self.valves.MAX_IMAGES and (size is None or size <= max_bytes):
                        selected.add(key)

        images = []
        attached = {}

        def attach(key, att, filename, data=None):
            """Download a selected image and return its number, or None."""
            if key not in selected:
                return None
            if key in attached:
                return attached[key]
            attached[key] = None
            if data is None:
                data = self._download_image(base_url, headers, ticket_id, key[0], att)
            if not data:
                return None
            images.append(
                {
                    "image": len(images) + 1,
                    "article_id": key[1] if key[0] == "data" else key[0],
                    "filename": filename,
                    "data": data,
                }
            )
            attached[key] = len(images)
            return len(images)

        lines.append("")
        lines.append(f"## Articles ({len(articles)})")
        for a in articles:
            article_id = a.get("id")
            sender = a.get("sender", "?")
            atype = a.get("type", "?")
            frm = a.get("from") or "?"
            to = a.get("to") or ""
            created = a.get("created_at", "?")
            internal = a.get("internal", False)
            subject = a.get("subject") or ""
            body = a.get("body") or ""
            atts = {key: att for key, att, _ in candidates[article_id]}
            inline_ids = set()

            if _is_html(a):

                def replace_inline(m):
                    key = (int(m.group(2)), int(m.group(3)))
                    if key[0] != article_id or key not in atts:
                        return "[inline image]"
                    inline_ids.add(key[1])
                    att = atts[key]
                    name = att.get("filename") or ""
                    number = attach(key, att, name or "inline image")
                    label = f"inline image {number}" if number else "inline image"
                    return f"[{label}: {name}]" if name else f"[{label}]"

                data_index = iter(range(10**6))

                def replace_data(m):
                    key = ("data", article_id, next(data_index))
                    if m.group(1).lower() not in IMAGE_TYPES:
                        return "[inline image]"
                    try:
                        raw = base64.b64decode(re.sub(r"\s", "", m.group(2)))
                    except ValueError:
                        raw = b""
                    uri = _image_data_uri(raw) or ""
                    number = attach(key, atts.get(key, {}), "inline image", data=uri)
                    return f"[inline image {number}]" if number else "[inline image]"

                body = INLINE_IMG.sub(replace_inline, body)
                body = DATA_IMG.sub(replace_data, body)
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

            # Inline images not referenced in the body are listed together with the regular attachments.
            unreferenced = [
                att for att in a.get("inline_attachments") or [] if att.get("id") not in inline_ids
            ]
            attachments = unreferenced + (a.get("attachments") or [])
            if attachments:
                lines.append("")
                lines.append("Attachments:")
            for att in attachments:
                filename = att.get("filename") or "(unnamed)"
                ctype = _attachment_type(att) or "unknown type"
                entry = f"- {filename} ({ctype}, {_format_size(_attachment_size(att))})"
                key = (article_id, att.get("id"))
                if key in atts:
                    number = attach(key, att, filename)
                    if number:
                        entry += f" - attached as image {number}"
                lines.append(entry)

        text = "\n".join(lines)
        if not images:
            return text
        # Open WebUI moves base64 data URIs out of the result and hands them to the model as images.
        return {"ticket": text, "images": images}
