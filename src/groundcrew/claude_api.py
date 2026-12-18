"""Start a session in a supervisor's cloud environment through claude.ai's session API.

claude.ai and the Claude app ask the server to create a session in an
environment. The supervisor that registered the environment then runs the
session in its repo. This API is undocumented, so a Claude Code release can
change it. The request shape here comes from captured working requests, and
everything that depends on it lives in this module.

The request authenticates with the claude.ai login token that `claude` stores
and refreshes. groundcrew reads the token and never refreshes it, because
writing a refreshed token back would race `claude` writing the same file.
"""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from http import HTTPStatus
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from groundcrew.config import claude_home

API_URL = "https://api.anthropic.com/v1/code/sessions"
KEYCHAIN_SERVICE = (
    "Claude Code-credentials"  # the Keychain service where `claude` stores the token on macOS
)
REFRESH_HINT = "run any `claude` command to refresh the login, then retry"


class ApiError(Exception):
    """Raised when groundcrew can't create a session. The message says why and what to do."""


class Credentials(BaseModel):
    access_token: str = Field(alias="accessToken")
    organization_uuid: str = Field(alias="organizationUuid")
    expires_at_ms: int = Field(alias="expiresAt")


class _CredentialsFile(BaseModel):
    claude_ai_oauth: Credentials = Field(alias="claudeAiOauth")


class Session(BaseModel):
    id: str
    session_url: str


class _CreateReply(BaseModel):
    session: Session


def parse_credentials(text: str, now: float) -> Credentials:
    try:
        creds = _CredentialsFile.model_validate_json(text).claude_ai_oauth
    except ValidationError as exc:
        raise ApiError(f"claude login credentials unreadable: {exc}") from exc
    if creds.expires_at_ms / 1000 <= now:
        raise ApiError(f"the claude login token has expired; {REFRESH_HINT}")
    return creds


def credentials_text() -> str:
    """The credentials JSON `claude` stores: a file on Linux, the Keychain on macOS."""
    if sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            raise ApiError(f"could not run `security` to read the Keychain: {exc}") from exc
        if result.returncode != 0:
            raise ApiError(
                f"no claude login in the Keychain ({KEYCHAIN_SERVICE}): {result.stderr.strip()}"
            )
        return result.stdout
    # mypy checks one platform and flags a fall-through as unreachable; an else it skips.
    else:  # noqa: RET505
        path = claude_home() / ".credentials.json"
        try:
            return path.read_text()
        except FileNotFoundError as exc:
            raise ApiError(f"no claude login at {path}; run `claude` and log in") from exc
        except OSError as exc:
            raise ApiError(f"could not read {path}: {exc}") from exc


def _events(session_id: str, prompt: str, model: str | None) -> list[dict[str, Any]]:
    """A user message, preceded by a `set_model` event when a model is named."""
    events: list[dict[str, Any]] = []
    if model is not None:
        events.append(
            {
                "payload": {
                    "type": "control_request",
                    "request_id": f"set-model-{uuid.uuid4()}",
                    "request": {"subtype": "set_model", "model": model},
                }
            }
        )
    events.append(
        {
            "payload": {
                "uuid": str(uuid.uuid4()),
                "session_id": session_id,
                "type": "user",
                "parent_tool_use_id": None,
                "message": {"role": "user", "content": prompt},
            }
        }
    )
    return events


def session_request(
    environment_id: str, prompt: str, *, title: str, model: str | None
) -> dict[str, Any]:
    """The create-session request body. With a model, a `set_model` event precedes the prompt."""
    return {
        "title": title,
        "environment_id": environment_id,
        "session_context": {"sources": [], "outcomes": []},
        # The session has no ID until the server creates it, so the server sets it.
        "events": _events("", prompt, model),
    }


def message_request(session_id: str, prompt: str, *, model: str | None) -> dict[str, Any]:
    """The body that sends a running session a message. A model switches the session to it first."""
    return {"events": _events(session_id, prompt, model)}


def _post(creds: Credentials, url: str, body: dict[str, Any], doing: str) -> bytes:
    request = urllib.request.Request(  # noqa: S310 — every URL starts with API_URL, a fixed https URL
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {creds.access_token}",
            "x-organization-uuid": creds.organization_uuid,
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "ccr-byoc-2025-07-29",
            "content-type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:  # noqa: S310 — see above
            return reply.read()  # type: ignore[no-any-return]
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        if exc.code == HTTPStatus.UNAUTHORIZED:
            raise ApiError(f"the server rejected the claude login; {REFRESH_HINT}") from exc
        raise ApiError(f"{doing} failed ({exc.code}): {detail}") from exc
    except (OSError, http.client.HTTPException) as exc:  # URLError, timeouts, dropped connections
        raise ApiError(f"could not reach {API_URL}: {exc}") from exc


def create_session(creds: Credentials, body: dict[str, Any]) -> Session:
    raw = _post(creds, API_URL, body, "creating the session")
    try:
        return _CreateReply.model_validate_json(raw).session
    except ValidationError as exc:
        raise ApiError(f"unexpected reply from {API_URL}: {exc}") from exc


def send_message(creds: Credentials, session_id: str, body: dict[str, Any]) -> None:
    """Add a message to an existing session. Raises ApiError if it is archived or doesn't exist."""
    _post(creds, f"{API_URL}/{session_id}/events", body, f"sending to session {session_id}")
