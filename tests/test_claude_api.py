"""Starting a session through claude.ai's session API: the request body and the login token."""

from __future__ import annotations

import json

import pytest

from groundcrew import claude_api

NOW = 1_765_000_000.0
FAKE_LOGIN = "sk-ant-oat-test"


def credentials(*, expires_at: float) -> str:
    return json.dumps(
        {
            "claudeAiOauth": {
                "accessToken": FAKE_LOGIN,
                "organizationUuid": "org-1",
                "expiresAt": int(expires_at * 1000),
                "refreshToken": "unused",
            }
        }
    )


def test_request_without_a_model_contains_only_the_prompt() -> None:
    body = claude_api.session_request("env_01AB", "fix the build", title="fix", model=None)

    assert body["environment_id"] == "env_01AB"
    assert body["title"] == "fix"
    [event] = body["events"]
    assert event["payload"]["type"] == "user"
    assert event["payload"]["message"] == {"role": "user", "content": "fix the build"}


def test_request_with_a_model_sets_it_before_the_prompt() -> None:
    body = claude_api.session_request("env_01AB", "fix", title="fix", model="claude-opus-5-5")

    set_model, prompt = (event["payload"] for event in body["events"])
    assert set_model["type"] == "control_request"
    assert set_model["request"] == {"subtype": "set_model", "model": "claude-opus-5-5"}
    assert prompt["type"] == "user"


def test_credentials_are_read_while_the_token_is_valid() -> None:
    creds = claude_api.parse_credentials(credentials(expires_at=NOW + 60), NOW)

    assert creds.access_token == FAKE_LOGIN
    assert creds.organization_uuid == "org-1"


def test_an_expired_token_raises_with_a_refresh_hint() -> None:
    with pytest.raises(claude_api.ApiError, match="run any `claude` command"):
        claude_api.parse_credentials(credentials(expires_at=NOW - 1), NOW)


def test_a_follow_up_names_its_session_in_the_message() -> None:
    body = claude_api.message_request("cse_01AB", "and add a test", model=None)

    [event] = body["events"]
    assert event["payload"]["session_id"] == "cse_01AB"
    assert event["payload"]["message"] == {"role": "user", "content": "and add a test"}


def test_a_follow_up_with_a_model_switches_it_before_the_message() -> None:
    body = claude_api.message_request("cse_01AB", "now on opus", model="opus")

    switch, message = body["events"]
    assert switch["payload"]["request"] == {"subtype": "set_model", "model": "opus"}
    assert message["payload"]["message"]["content"] == "now on opus"
