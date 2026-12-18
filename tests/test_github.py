"""Reading /claude commands out of GitHub comments, and deciding which ones start work."""

from __future__ import annotations

import pytest

from groundcrew import github
from groundcrew.github import Command, Comment, Ignored, Slug, Trigger

ME = 110747
STRANGER = 4242


def comment(
    body: str,
    *,
    author: int = ME,
    created: str = "2026-12-18T22:00:00Z",
    updated: str = "2026-12-18T22:00:00Z",
) -> Comment:
    return Comment.model_validate(
        {
            "id": 9001,
            "user": {"id": author, "login": "someone"},
            "body": body,
            "created_at": created,
            "updated_at": updated,
            "html_url": "https://github.com/o/r/issues/12#issuecomment-9001",
            "issue_url": "https://api.github.com/repos/o/r/issues/12",
        }
    )


# ── remotes ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/bojanrajkovic/groundcrew",
        "https://github.com/bojanrajkovic/groundcrew.git",
        "https://github.com/bojanrajkovic/groundcrew/",
        "git@github.com:bojanrajkovic/groundcrew.git",
        "ssh://git@github.com/bojanrajkovic/groundcrew.git",
    ],
)
def test_github_remotes_parse_to_owner_and_repo(url: str) -> None:
    assert github.parse_remote(url) == Slug("bojanrajkovic", "groundcrew")


@pytest.mark.parametrize(
    "url",
    ["https://gitlab.com/o/r.git", "git@example.com:o/r.git", "/srv/git/r.git", ""],
)
def test_other_remotes_are_not_github(url: str) -> None:
    assert github.parse_remote(url) is None


# ── commands ────────────────────────────────────────────────────────────────


def test_a_bare_command_has_no_model_and_no_prompt() -> None:
    assert github.parse_command("/claude") == Command(model=None, prompt="")


def test_a_model_word_alone_on_the_first_line_picks_the_model() -> None:
    body = "/claude opus\n\nfix the flaky test\nthen open a PR"

    assert github.parse_command(body) == Command(
        model="opus", prompt="fix the flaky test\nthen open a PR"
    )


def test_a_full_model_id_works_like_an_alias() -> None:
    assert github.parse_command("/claude claude-opus-5-5") == Command(
        model="claude-opus-5-5", prompt=""
    )


def test_text_after_the_command_on_one_line_is_the_prompt_not_a_model() -> None:
    assert github.parse_command("/claude please fix the tests") == Command(
        model=None, prompt="please fix the tests"
    )


def test_a_single_word_that_is_not_a_model_is_the_prompt() -> None:
    assert github.parse_command("/claude go") == Command(model=None, prompt="go")


def test_text_on_the_first_line_and_below_both_make_the_prompt() -> None:
    assert github.parse_command("/claude fix this\n\nand add a test") == Command(
        model=None, prompt="fix this\n\nand add a test"
    )


def test_windows_line_endings_from_the_web_editor_parse_the_same() -> None:
    assert github.parse_command("/claude sonnet\r\n\r\nfix it\r\nplease") == Command(
        model="sonnet", prompt="fix it\nplease"
    )


@pytest.mark.parametrize(
    "body",
    ["/claudex do it", "please /claude do it", "thanks!\n/claude do it", "", "   "],
)
def test_only_a_first_line_starting_with_the_command_counts(body: str) -> None:
    assert github.parse_command(body) is None


# ── deciding ────────────────────────────────────────────────────────────────


def test_a_command_from_an_allowed_user_triggers() -> None:
    assert github.decide(comment("/claude opus\n\nfix it"), {ME}) == Trigger(
        Command(model="opus", prompt="fix it")
    )


def test_ordinary_comments_are_ignored() -> None:
    assert github.decide(comment("looks good to me"), {ME}) == Ignored("not a command")


def test_a_command_from_anyone_else_is_ignored() -> None:
    assert github.decide(comment("/claude do it", author=STRANGER), {ME}) == Ignored(
        "author not allowed"
    )


def test_an_edited_command_is_ignored_even_from_an_allowed_user() -> None:
    edited = comment("/claude do it", updated="2026-12-18T22:05:00Z")

    assert github.decide(edited, {ME}) == Ignored("edited")


# ── what the session is told ────────────────────────────────────────────────


def test_a_prompt_starts_with_the_issue_link() -> None:
    link = "https://github.com/o/r/issues/12"

    assert github.prompt(link, Command(model=None, prompt="fix it")) == f"Issue: {link}\n\nfix it"


def test_no_prompt_means_start_working_on_the_issue() -> None:
    link = "https://github.com/o/r/issues/12"

    assert github.prompt(link, Command(model=None, prompt="")) == f"Start working on issue {link}"


def test_issue_link_drops_the_comment_anchor() -> None:
    c = comment("/claude")

    assert c.issue_link == "https://github.com/o/r/issues/12"
    assert c.issue_number == 12


# ── gh api -i output ────────────────────────────────────────────────────────


def test_a_response_splits_into_status_headers_and_body() -> None:
    raw = 'HTTP/2.0 200 OK\r\nEtag: W/"abc"\r\nContent-Type: application/json\r\n\r\n[{"id": 1}]'

    reply = github.parse_response(raw)

    assert reply.status == 200
    assert reply.headers["etag"] == 'W/"abc"'
    assert reply.body == '[{"id": 1}]'


def test_a_not_modified_response_has_no_body() -> None:
    reply = github.parse_response('HTTP/2.0 304 Not Modified\nEtag: W/"abc"\n')

    assert reply.status == 304
    assert reply.body == ""
