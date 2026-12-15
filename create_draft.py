"""
title: Zammad Draft
description: Create a shared draft answer for a Zammad ticket via the REST API so an agent can review and send it.
"""

import os
import uuid
import requests
from pydantic import BaseModel, Field


def _headers(api_key: str) -> dict:
    token = api_key or os.getenv("ZAMMAD_API_KEY")
    if not token:
        return {}
    return {
        "Authorization": f"Token token={token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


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

    def create_zammad_draft(
        self,
        ticket_id: int,
        body: str,
        subject: str = "",
        article_type: str = "email",
        to: str = "",
        internal: bool = False,
    ) -> str:
        """
        Create a shared draft answer on a Zammad ticket. The draft is stored on the
        ticket so an agent can open it in the reply composer, review, and send it.
        :param ticket_id: The numeric ID of the Zammad ticket to create the draft answer for.
        :param body: The text of the draft answer. Plain text is converted to HTML line breaks.
        :param subject: Optional subject line for the draft answer.
        :param article_type: Article type for the draft: 'email' for a customer reply (default) or 'note' for an internal note.
        :param to: Optional recipient address for an email draft answer.
        :param internal: Whether the drafted article is internal (agent-only). Defaults to false so the draft is a customer-facing reply.
        """
        headers = _headers(self.valves.ZAMMAD_API_KEY)
        base_url = self.valves.ZAMMAD_URL.rstrip("/")
        if not headers:
            return "Error: no Zammad API token configured."

        text = (body or "").strip()
        if not text:
            return "Error: draft body must not be empty."

        html_body = text.replace("\n", "<br>\n")
        payload = {
            "form_id": uuid.uuid4().hex,
            "new_article": {
                "body": html_body,
                "content_type": "text/html",
                "type": article_type,
                "internal": bool(internal),
                "subject": subject,
                "to": to,
                "cc": "",
                "in_reply_to": "",
                "subtype": "",
                "ticket_id": int(ticket_id),
            },
            "ticket_attributes": {},
        }

        try:
            resp = requests.put(
                f"{base_url}/api/v1/tickets/{ticket_id}/shared_draft",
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
            return f"Error creating draft on ticket {ticket_id}: HTTP {resp.status_code}"

        data = resp.json()
        draft_id = data.get("shared_draft_id", "?")
        link = f"{base_url}/#ticket/zoom/{ticket_id}"
        return (
            f"Shared draft answer created on ticket {ticket_id} "
            f"(draft ID {draft_id}, type {article_type}): {link}"
        )
