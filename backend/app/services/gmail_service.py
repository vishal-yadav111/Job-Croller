"""Gmail API: OAuth2, drafts, sends, push watch, history deltas and Pub/Sub push verification.

The Google client library is synchronous and httplib2 is not thread-safe, so every call builds its own
service object (cheap: discovery documents ship with the library) and runs in a worker thread.

One-time authorisation, run on the host (it opens a browser):

    cd backend && python -m app.services.gmail_service authorize
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import sys
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage as MimeMessage
from email.utils import formataddr, make_msgid, parseaddr
from typing import Any, TypeVar

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import id_token
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from app.core.config import Settings, settings as default_settings
from app.core.security import OutboundBlocked, BlockReason, SendPermit

log = logging.getLogger(__name__)
R = TypeVar("R")


class GmailNotAuthorized(RuntimeError):
    """token.json is missing or can no longer be refreshed: run the `authorize` command."""


class HistoryExpired(RuntimeError):
    """startHistoryId is older than Gmail keeps (~1 week). Resync from the current profile historyId."""


class PushVerificationError(PermissionError):
    pass


# --------------------------------------------------------------------------------------------------
# Value objects
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OutgoingEmail:
    to: str
    subject: str
    body_text: str
    outreach_id: int
    to_name: str | None = None
    # Follow-ups: thread on the original message so they land in the same conversation.
    gmail_thread_id: str | None = None
    in_reply_to: str | None = None  # RFC 822 Message-ID of the message being followed up
    references: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DraftResult:
    draft_id: str
    gmail_message_id: str
    gmail_thread_id: str
    rfc822_message_id: str


@dataclass(frozen=True, slots=True)
class SentResult:
    gmail_message_id: str
    gmail_thread_id: str
    rfc822_message_id: str
    sent_at: datetime


@dataclass(frozen=True, slots=True)
class WatchResult:
    history_id: int
    expiration: datetime


@dataclass(frozen=True, slots=True)
class InboundEmail:
    gmail_message_id: str
    gmail_thread_id: str
    from_address: str
    from_name: str | None
    to_address: str | None
    subject: str | None
    snippet: str
    body_text: str
    internal_date: datetime
    label_ids: tuple[str, ...]
    rfc822_message_id: str | None
    # Header-level hints (RFC 3834 Auto-Submitted, X-Autoreply, Precedence). The Jev classifier decides;
    # these are extra evidence passed into its state.
    auto_reply_headers: bool


@dataclass(frozen=True, slots=True)
class PushNotification:
    email_address: str
    history_id: int
    pubsub_message_id: str | None


@dataclass(slots=True)
class HistoryDelta:
    new_history_id: int
    added: list[tuple[str, str, tuple[str, ...]]] = field(default_factory=list)  # (message id, thread id, labels)


# --------------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------------


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _headers(payload: dict[str, Any]) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in payload.get("headers", [])}


def _extract_plain_text(payload: dict[str, Any]) -> str:
    """Depth-first: first text/plain part wins; fall back to tag-stripped text/html."""
    html_fallback: str | None = None
    stack = [payload]
    while stack:
        part = stack.pop(0)
        mime = part.get("mimeType", "")
        data = part.get("body", {}).get("data")
        if data and mime == "text/plain":
            return _b64url_decode(data).decode("utf-8", errors="replace")
        if data and mime == "text/html" and html_fallback is None:
            from app.services.ats_connectors import html_to_text  # local import: avoid a cycle at load time

            html_fallback = html_to_text(_b64url_decode(data).decode("utf-8", errors="replace"))
        stack.extend(part.get("parts", []))
    return html_fallback or ""


def _strip_quoted_reply(text: str) -> str:
    """Drop the quoted original below a reply, so the classifier sees only what the person wrote."""
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(">"):
            continue
        if stripped.startswith("On ") and stripped.endswith("wrote:"):
            break
        if stripped in {"-----Original Message-----", "________________________________"}:
            break
        lines.append(line)
    return "\n".join(lines).strip()


def _has_auto_reply_headers(headers: dict[str, str]) -> bool:
    auto_submitted = headers.get("auto-submitted", "no").lower()
    precedence = headers.get("precedence", "").lower()
    return (
        auto_submitted not in {"", "no"}
        or "x-autoreply" in headers
        or "x-autorespond" in headers
        or precedence in {"auto_reply", "bulk", "junk"}
    )


def build_mime(email: OutgoingEmail, sender: str, sender_name: str | None = None) -> tuple[str, str]:
    """Return (base64url raw message, RFC 822 Message-ID). Plain text only: better deliverability."""
    msg = MimeMessage()
    domain = sender.rsplit("@", 1)[-1]
    message_id = make_msgid(domain=domain)
    msg["Message-ID"] = message_id
    msg["From"] = formataddr((sender_name, sender)) if sender_name else sender
    msg["To"] = formataddr((email.to_name, email.to)) if email.to_name else email.to
    subject = email.subject
    if email.in_reply_to and not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    msg["Subject"] = subject
    if email.in_reply_to:
        msg["In-Reply-To"] = email.in_reply_to
        refs = list(email.references)
        if email.in_reply_to not in refs:
            refs.append(email.in_reply_to)
        msg["References"] = " ".join(refs)
    msg.set_content(email.body_text)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    return raw, message_id


# --------------------------------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------------------------------


class GmailService:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or default_settings
        self._creds: Credentials | None = None
        self._lock = threading.Lock()

    # --- auth --------------------------------------------------------------------------------------

    def _credentials(self) -> Credentials:
        with self._lock:
            creds = self._creds
            if creds is None:
                path = self.settings.gmail_token_path
                if not path.exists():
                    raise GmailNotAuthorized(f"{path} not found; run `python -m app.services.gmail_service authorize`")
                creds = Credentials.from_authorized_user_file(str(path), self.settings.gmail_scopes)
            if not creds.valid:
                if not creds.refresh_token:
                    raise GmailNotAuthorized("token has no refresh_token; re-run authorize")
                try:
                    creds.refresh(GoogleAuthRequest())
                except RefreshError as exc:
                    raise GmailNotAuthorized(f"token refresh failed ({exc}); re-run authorize") from exc
                self.settings.gmail_token_path.write_text(creds.to_json(), encoding="utf-8")
            self._creds = creds
            return creds

    def _service(self) -> Any:
        return build("gmail", "v1", credentials=self._credentials(), cache_discovery=False)

    async def _run(self, fn: Callable[[Any], R]) -> R:
        def call() -> R:
            return fn(self._service().users())

        return await asyncio.to_thread(call)

    @property
    def sender(self) -> str:
        if not self.settings.gmail_sender_email:
            raise RuntimeError("GMAIL_SENDER_EMAIL is not configured")
        return self.settings.gmail_sender_email

    # --- drafts & sending -------------------------------------------------------------------------

    async def create_draft(self, email: OutgoingEmail, sender_name: str | None = None) -> DraftResult:
        """Always allowed, including in DRY_RUN_MODE: a draft never leaves the mailbox."""
        raw, message_id = build_mime(email, self.sender, sender_name)
        message: dict[str, Any] = {"raw": raw}
        if email.gmail_thread_id:
            message["threadId"] = email.gmail_thread_id
        draft = await self._run(lambda u: u.drafts().create(userId="me", body={"message": message}).execute())
        return DraftResult(
            draft_id=draft["id"],
            gmail_message_id=draft["message"]["id"],
            gmail_thread_id=draft["message"]["threadId"],
            rfc822_message_id=message_id,
        )

    async def delete_draft(self, draft_id: str) -> None:
        try:
            await self._run(lambda u: u.drafts().delete(userId="me", id=draft_id).execute())
        except HttpError as exc:
            if exc.resp.status != 404:
                raise

    async def send(self, email: OutgoingEmail, permit: SendPermit, sender_name: str | None = None) -> SentResult:
        """Send for real. Requires a permit from OutboundGuard.acquire(); refuses in DRY_RUN_MODE."""
        if self.settings.dry_run_mode:
            raise OutboundBlocked(BlockReason.DRY_RUN, "send() called while DRY_RUN_MODE=true")
        if not isinstance(permit, SendPermit):
            raise OutboundBlocked(BlockReason.NOT_APPROVED, "a SendPermit is required")
        permit.consume(inbox=self.sender, outreach_id=email.outreach_id)

        raw, message_id = build_mime(email, self.sender, sender_name)
        body: dict[str, Any] = {"raw": raw}
        if email.gmail_thread_id:
            body["threadId"] = email.gmail_thread_id
        sent = await self._run(lambda u: u.messages().send(userId="me", body=body).execute())
        return SentResult(
            gmail_message_id=sent["id"],
            gmail_thread_id=sent["threadId"],
            rfc822_message_id=message_id,
            sent_at=datetime.now(timezone.utc),
        )

    # --- reading -----------------------------------------------------------------------------------

    async def get_profile(self) -> dict[str, Any]:
        return await self._run(lambda u: u.getProfile(userId="me").execute())

    async def get_message(self, message_id: str) -> InboundEmail:
        msg = await self._run(lambda u: u.messages().get(userId="me", id=message_id, format="full").execute())
        return self._parse_message(msg)

    async def search_message_ids(self, query: str, max_results: int = 100) -> list[str]:
        """Message ids matching a Gmail search query, newest first (read-only)."""

        def fetch(users: Any) -> list[str]:
            ids: list[str] = []
            token = None
            while len(ids) < max_results:
                resp = users.messages().list(
                    userId="me", q=query, maxResults=min(100, max_results - len(ids)), pageToken=token
                ).execute()
                ids += [m["id"] for m in resp.get("messages", [])]
                token = resp.get("nextPageToken")
                if not token:
                    break
            return ids

        return await self._run(fetch)

    async def get_message_bodies(self, message_id: str) -> dict[str, Any]:
        """Subject, sender, date and both the HTML and plain-text bodies of one message (read-only)."""
        msg = await self._run(lambda u: u.messages().get(userId="me", id=message_id, format="full").execute())
        payload = msg.get("payload", {})
        headers = _headers(payload)
        html_body = text_body = ""
        stack = [payload]
        while stack:
            part = stack.pop(0)
            data = part.get("body", {}).get("data")
            mime = part.get("mimeType", "")
            if data and mime == "text/html" and not html_body:
                html_body = _b64url_decode(data).decode("utf-8", errors="replace")
            elif data and mime == "text/plain" and not text_body:
                text_body = _b64url_decode(data).decode("utf-8", errors="replace")
            stack.extend(part.get("parts", []))
        return {
            "id": msg["id"],
            "from": parseaddr(headers.get("from", ""))[1].lower(),
            "subject": headers.get("subject", ""),
            "date": datetime.fromtimestamp(int(msg.get("internalDate", "0")) / 1000, tz=timezone.utc),
            "html": html_body,
            "text": text_body,
        }

    @staticmethod
    def _parse_message(msg: dict[str, Any]) -> InboundEmail:
        payload = msg.get("payload", {})
        headers = _headers(payload)
        from_name, from_addr = parseaddr(headers.get("from", ""))
        _, to_addr = parseaddr(headers.get("to", ""))
        return InboundEmail(
            gmail_message_id=msg["id"],
            gmail_thread_id=msg["threadId"],
            from_address=from_addr.lower(),
            from_name=from_name or None,
            to_address=to_addr.lower() or None,
            subject=headers.get("subject"),
            snippet=msg.get("snippet", ""),
            body_text=_strip_quoted_reply(_extract_plain_text(payload)),
            internal_date=datetime.fromtimestamp(int(msg.get("internalDate", "0")) / 1000, tz=timezone.utc),
            label_ids=tuple(msg.get("labelIds", [])),
            rfc822_message_id=headers.get("message-id"),
            auto_reply_headers=_has_auto_reply_headers(headers),
        )

    # --- push notifications ------------------------------------------------------------------------

    async def watch(self, label_ids: Iterable[str] = ("INBOX",)) -> WatchResult:
        """Start/renew push notifications. Gmail expires a watch after 7 days; renew every <=6."""
        if not self.settings.gmail_pubsub_topic:
            raise RuntimeError("GMAIL_PUBSUB_TOPIC is not configured")
        body = {
            "topicName": self.settings.gmail_pubsub_topic,
            "labelIds": list(label_ids),
            "labelFilterBehavior": "INCLUDE",
        }
        resp = await self._run(lambda u: u.watch(userId="me", body=body).execute())
        return WatchResult(
            history_id=int(resp["historyId"]),
            expiration=datetime.fromtimestamp(int(resp["expiration"]) / 1000, tz=timezone.utc),
        )

    async def stop_watch(self) -> None:
        await self._run(lambda u: u.stop(userId="me").execute())

    async def list_history(self, start_history_id: int) -> HistoryDelta:
        """All messages added since `start_history_id`, following pagination."""

        def fetch(users: Any) -> HistoryDelta:
            delta = HistoryDelta(new_history_id=start_history_id)
            page_token: str | None = None
            while True:
                try:
                    resp = (
                        users.history()
                        .list(
                            userId="me",
                            startHistoryId=str(start_history_id),
                            historyTypes=["messageAdded"],
                            pageToken=page_token,
                            maxResults=500,
                        )
                        .execute()
                    )
                except HttpError as exc:
                    if exc.resp.status == 404:
                        raise HistoryExpired(str(start_history_id)) from exc
                    raise
                for record in resp.get("history", []):
                    for added in record.get("messagesAdded", []):
                        m = added["message"]
                        delta.added.append((m["id"], m["threadId"], tuple(m.get("labelIds", []))))
                delta.new_history_id = max(delta.new_history_id, int(resp.get("historyId", start_history_id)))
                page_token = resp.get("nextPageToken")
                if not page_token:
                    return delta

        return await self._run(fetch)

    async def fetch_inbound_since(
        self, start_history_id: int, tracked_thread_ids: set[str] | None = None
    ) -> tuple[int, list[InboundEmail]]:
        """New messages written by someone else, optionally limited to threads we started.

        Returns (new history id to persist, inbound messages). Our own sends and drafts are skipped.
        """
        delta = await self.list_history(start_history_id)
        own = self.sender.lower()
        seen: set[str] = set()
        inbound: list[InboundEmail] = []
        for message_id, thread_id, labels in delta.added:
            if message_id in seen or "SENT" in labels or "DRAFT" in labels:
                continue
            if tracked_thread_ids is not None and thread_id not in tracked_thread_ids:
                continue
            seen.add(message_id)
            try:
                email = await self.get_message(message_id)
            except HttpError as exc:
                if exc.resp.status == 404:  # deleted between notification and fetch
                    continue
                raise
            if email.from_address != own:
                inbound.append(email)
        return delta.new_history_id, inbound

    async def list_thread_messages(self, gmail_thread_id: str) -> list[tuple[str, tuple[str, ...]]]:
        """(message id, label ids) for every message in a thread. Used to rescan after historyId expiry."""
        try:
            thread = await self._run(
                lambda u: u.threads().get(userId="me", id=gmail_thread_id, format="minimal").execute()
            )
        except HttpError as exc:
            if exc.resp.status == 404:
                return []
            raise
        return [(m["id"], tuple(m.get("labelIds", []))) for m in thread.get("messages", [])]

    # --- Pub/Sub push --------------------------------------------------------------------------------

    def verify_push(self, authorization_header: str | None) -> dict[str, Any]:
        """Verify the OIDC token Pub/Sub attaches to authenticated push requests."""
        audience = self.settings.pubsub_push_audience
        if not audience:
            if self.settings.is_production:
                raise PushVerificationError("PUBSUB_PUSH_AUDIENCE must be set in production")
            log.warning("Pub/Sub push verification skipped: PUBSUB_PUSH_AUDIENCE not set (dev only)")
            return {}
        if not authorization_header or not authorization_header.lower().startswith("bearer "):
            raise PushVerificationError("missing bearer token")
        token = authorization_header.split(" ", 1)[1]
        try:
            claims: dict[str, Any] = id_token.verify_oauth2_token(token, GoogleAuthRequest(), audience=audience)
        except ValueError as exc:
            raise PushVerificationError(f"invalid push token: {exc}") from exc
        expected = self.settings.pubsub_push_service_account
        if expected and (claims.get("email") != expected or not claims.get("email_verified")):
            raise PushVerificationError("push token was not issued for the configured service account")
        return claims

    @staticmethod
    def decode_push(body: dict[str, Any]) -> PushNotification:
        try:
            message = body["message"]
            data = json.loads(_b64url_decode(message["data"]))
            return PushNotification(
                email_address=str(data["emailAddress"]).lower(),
                history_id=int(data["historyId"]),
                pubsub_message_id=message.get("messageId") or message.get("message_id"),
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError(f"malformed Pub/Sub push body: {exc}") from exc


_gmail_service: GmailService | None = None


def get_gmail_service() -> GmailService:
    global _gmail_service
    if _gmail_service is None:
        _gmail_service = GmailService()
    return _gmail_service


# --------------------------------------------------------------------------------------------------
# CLI: one-time OAuth consent
# --------------------------------------------------------------------------------------------------


def _authorize() -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow

    s = default_settings
    if not s.gmail_credentials_path.exists():
        sys.exit(f"OAuth client file not found at {s.gmail_credentials_path}")
    flow = InstalledAppFlow.from_client_secrets_file(str(s.gmail_credentials_path), s.gmail_scopes)
    # access_type=offline + prompt=consent guarantees a refresh_token.
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    s.gmail_token_path.parent.mkdir(parents=True, exist_ok=True)
    s.gmail_token_path.write_text(creds.to_json(), encoding="utf-8")
    print(f"Saved Gmail token to {s.gmail_token_path}")


if __name__ == "__main__":
    if sys.argv[1:] == ["authorize"]:
        _authorize()
    else:
        sys.exit("usage: python -m app.services.gmail_service authorize")
