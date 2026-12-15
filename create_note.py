"""
title: Zammad Internal Note
description: Add an internal (agent-only) note to a Zammad ticket via the REST API. Cannot send customer-facing replies.
"""

import html
import os
import re
from html.parser import HTMLParser
from urllib.parse import urlparse

import requests
from pydantic import BaseModel, Field

ALLOWED_LINK_SCHEMES = ("http", "https", "mailto")
LIST_TAGS = ("ul", "ol")
DROP_CONTENT_TAGS = ("script", "style", "head", "title", "iframe", "object", "template")
URL_LIKE = re.compile(r"[a-z][a-z0-9+.-]*:|www\.|@|\b[\w-]+(\.[\w-]+)+\b", re.I)


def _headers(api_key: str) -> dict:
    token = api_key or os.getenv("ZAMMAD_API_KEY")
    if not token:
        return {}
    return {
        "Authorization": f"Token token={token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _safe_href(href: str) -> str:
    href = (href or "").strip()
    if not href or any(c.isspace() or ord(c) < 32 for c in href):
        return ""
    parsed = urlparse(href)
    if parsed.scheme.lower() not in ALLOWED_LINK_SCHEMES:
        return ""
    if parsed.scheme.lower() != "mailto" and not parsed.netloc:
        return ""
    return href


class _NoteSanitizer(HTMLParser):
    """
    Rebuilds the note body from scratch, keeping only lists (ul/ol/li) and links (a).
    All other markup is dropped and its text escaped. The visible text of every link
    is always its target URL; a differing description is kept as plain text in front of it,
    unless the description looks like a URL/domain/address, in which case it is dropped.
    Newlines in text become <br> (except between list items).
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.stack = []
        self.drop_depth = 0
        self.link_href = None
        self.link_text = []

    def handle_starttag(self, tag, attrs):
        if tag in DROP_CONTENT_TAGS:
            self.drop_depth += 1
            return
        if self.drop_depth or self.link_href is not None:
            return
        if tag in LIST_TAGS:
            self.out.append(f"<{tag}>")
            self.stack.append(tag)
        elif tag == "li" and self.stack and self.stack[-1] in LIST_TAGS:
            self.out.append("<li>")
            self.stack.append("li")
        elif tag == "a":
            self.link_href = dict(attrs).get("href") or ""
            self.link_text = []

    def handle_startendtag(self, tag, attrs):
        if tag == "a":
            self.handle_starttag(tag, attrs)
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in DROP_CONTENT_TAGS:
            self.drop_depth = max(0, self.drop_depth - 1)
            return
        if self.drop_depth:
            return
        if tag == "a" and self.link_href is not None:
            self._flush_link()
        elif tag in self.stack and self.link_href is None:
            while self.stack:
                open_tag = self.stack.pop()
                self.out.append(f"</{open_tag}>")
                if open_tag == tag:
                    break

    def handle_data(self, data):
        if self.drop_depth:
            return
        if self.link_href is not None:
            self.link_text.append(data)
            return
        if self.stack and self.stack[-1] in LIST_TAGS:
            if data.strip():
                self.out.append(f"<li>{html.escape(data.strip())}</li>")
            return
        self.out.append(html.escape(data).replace("\n", "<br>\n"))

    def _flush_link(self):
        href = _safe_href(self.link_href)
        text = " ".join("".join(self.link_text).split())
        self.link_href = None
        self.link_text = []
        if not href:
            if text:
                self.out.append(html.escape(text))
            return
        if URL_LIKE.search(text):
            text = ""
        if text and text != href:
            self.out.append(f"{html.escape(text)} (")
        escaped = html.escape(href)
        self.out.append(f'<a href="{escaped}">{escaped}</a>')
        if text and text != href:
            self.out.append(")")

    def result(self) -> str:
        if self.link_href is not None:
            self._flush_link()
        while self.stack:
            self.out.append(f"</{self.stack.pop()}>")
        return "".join(self.out).strip()


def sanitize_note_body(body: str) -> str:
    parser = _NoteSanitizer()
    parser.feed(body or "")
    parser.close()
    return parser.result()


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

    def __init__(self):
        self.valves = self.Valves()

    def create_zammad_internal_note(
        self,
        ticket_id: int,
        body: str,
        subject: str = "",
    ) -> str:
        """
        Add an internal note to a Zammad ticket. The note is only visible to agents
        and is never sent to the customer.
        :param ticket_id: The numeric ID of the Zammad ticket to add the note to.
        :param body: The text of the internal note. Plain text; the only allowed HTML is lists (<ul>, <ol>, <li>) and links (<a href="...">). Link text is always replaced by the link URL.
        :param subject: Optional subject line for the note.
        """
        headers = _headers(self.valves.ZAMMAD_API_KEY)
        base_url = self.valves.ZAMMAD_URL.rstrip("/")
        if not headers:
            return "Error: no Zammad API token configured."

        html_body = sanitize_note_body((body or "").strip())
        if not html_body:
            return "Error: note body must not be empty."

        # Type and visibility are fixed so the tool can never produce a customer-facing article.
        payload = {
            "ticket_id": int(ticket_id),
            "body": html_body,
            "content_type": "text/html",
            "subject": subject,
            "type": "note",
            "internal": True,
            "sender": "Agent",
        }

        try:
            resp = requests.post(
                f"{base_url}/api/v1/ticket_articles",
                headers=headers,
                json=payload,
                timeout=15,
            )
        except requests.RequestException as e:
            return f"Error contacting Zammad: {e}"

        if resp.status_code in (401, 403):
            return f"Access denied for ticket: {ticket_id}"
        if resp.status_code == 404:
            return f"Ticket not found: {ticket_id}"
        if not resp.ok:
            return f"Error creating note on ticket {ticket_id}: HTTP {resp.status_code}"

        data = resp.json()
        if data.get("type") != "note" or not data.get("internal"):
            return (
                f"Warning: Zammad created article {data.get('id', '?')} on ticket {ticket_id}, "
                f"but it is not an internal note (type {data.get('type')}, internal {data.get('internal')}). "
                "Please check the ticket."
            )

        article_id = data.get("id", "?")
        link = f"{base_url}/#ticket/zoom/{ticket_id}/{article_id}"
        return f"Internal note created on ticket {ticket_id} (article ID {article_id}): {link}"
