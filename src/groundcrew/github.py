"""Read /claude commands from GitHub comments, and claim the ones that start work.

A comment triggers a session when its first line is `/claude`, optionally
followed by a model, and an allowed user wrote it and never edited it. The
checks run in code before any model reads the comment, because a comment can
contain text that talks a model out of a check written in its prompt.

Calls go through `gh api`, so they use the machine's existing GitHub login.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from http import HTTPStatus
from typing import Literal, NamedTuple

from pydantic import BaseModel, TypeAdapter, ValidationError

GH_TIMEOUT = 30
COMMAND = "/claude"
MODEL_ALIASES = frozenset({"opus", "sonnet", "haiku"})
CLAIM_REACTION = "eyes"

_REMOTE = re.compile(r"^(?:https://|ssh://git@|git@)github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$")


class GithubError(Exception):
    """A `gh api` call failed. The message includes the call and GitHub's response."""


class Slug(NamedTuple):
    owner: str
    repo: str

    def __str__(self) -> str:
        return f"{self.owner}/{self.repo}"


class _User(BaseModel):
    id: int
    login: str


class Comment(BaseModel):
    """An issue or PR conversation comment, as the REST API returns it."""

    id: int
    user: _User
    body: str
    created_at: str
    updated_at: str
    html_url: str
    issue_url: str

    @property
    def edited(self) -> bool:
        return self.updated_at != self.created_at

    @property
    def issue_link(self) -> str:
        """The issue or PR URL: this comment's `html_url` without its `#issuecomment` anchor."""
        return self.html_url.split("#", 1)[0]

    @property
    def issue_number(self) -> int:
        return int(self.issue_url.rsplit("/", 1)[1])


_COMMENTS = TypeAdapter(list[Comment])


@dataclass(frozen=True)
class Command:
    """What a /claude comment asks for. An empty prompt means "start on the issue"."""

    model: str | None
    prompt: str


@dataclass(frozen=True)
class Trigger:
    command: Command


@dataclass(frozen=True)
class Ignored:
    reason: Literal["not a command", "author not allowed", "edited"]


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: str


@dataclass(frozen=True)
class Page:
    comments: list[Comment]
    etag: str | None


class RepoCursor(BaseModel):
    """Where the next poll of one repo starts: GitHub's `since` and the last page's ETag."""

    since: str
    etag: str | None = None


class GithubState(BaseModel):
    """What the poller keeps across restarts, in `github.json` under the state directory.

    The cursors only limit how many comments each poll fetches. A comment polled
    twice still starts one session, because GitHub returns 200 for the second
    claim and the daemon skips it.
    """

    repos: dict[str, RepoCursor] = {}
    # "owner/repo#12" -> the session working that issue, so follow-ups reach it.
    sessions: dict[str, str] = {}


def parse_remote(url: str) -> Slug | None:
    """The `owner/repo` of a GitHub remote, in HTTPS or SSH form; None for any other host."""
    if m := _REMOTE.match(url.strip()):
        return Slug(m[1], m[2])
    return None


def _is_model(word: str) -> bool:
    return word in MODEL_ALIASES or word.startswith("claude-")


def parse_command(body: str) -> Command | None:
    """The command in a comment, or None when its first line doesn't start with /claude.

    A model word counts only when it stands alone after /claude and names a
    model, so `/claude please fix this` is all prompt.
    """
    first, _, rest = body.replace("\r\n", "\n").partition("\n")
    words = first.split()
    if not words or words[0] != COMMAND:
        return None
    args = words[1:]
    if len(args) == 1 and _is_model(args[0]):
        return Command(model=args[0], prompt=rest.strip())
    head = first.strip()[len(COMMAND) :].strip()
    return Command(model=None, prompt=f"{head}\n{rest}".strip())


def decide(comment: Comment, allowed_user_ids: frozenset[int] | set[int]) -> Trigger | Ignored:
    """Whether a comment starts work."""
    command = parse_command(comment.body)
    if command is None:
        return Ignored("not a command")
    if comment.user.id not in allowed_user_ids:
        return Ignored("author not allowed")
    # A maintainer can edit someone else's comment without changing its author,
    # so edited text can't be trusted as the author's.
    if comment.edited:
        return Ignored("edited")
    return Trigger(command)


def prompt(issue_link: str, command: Command) -> str:
    """What the session is told: the issue's link, then the command's own text."""
    if not command.prompt:
        return f"Start working on issue {issue_link}"
    return f"Issue: {issue_link}\n\n{command.prompt}"


def parse_response(raw: str) -> Response:
    """Split `gh api -i` output into the status code, lower-cased headers, and body."""
    head, _, body = raw.replace("\r\n", "\n").partition("\n\n")
    status_line, *header_lines = head.split("\n")
    headers = {
        name.strip().lower(): value.strip()
        for name, sep, value in (line.partition(":") for line in header_lines)
        if sep
    }
    return Response(status=int(status_line.split()[1]), headers=headers, body=body)


def _gh(args: list[str]) -> Response:
    try:
        # gh exits 1 on a 304 but still prints the response, so the status line
        # is checked instead of the exit code.
        proc = subprocess.run(
            ["gh", "api", "-i", *args],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GithubError(f"gh api {args[-1]}: {exc}") from exc
    if not proc.stdout.startswith("HTTP/"):
        raise GithubError(f"gh api {args[-1]}: {proc.stderr.strip() or 'no response'}")
    return parse_response(proc.stdout)


def fetch_comments(slug: Slug, since: str, etag: str | None) -> Page | None:
    """Comments updated at or after `since`, oldest first; None when nothing changed.

    A 304 to a request with an ETag doesn't count against the rate limit, which
    every other `gh` call on the machine shares.
    """
    path = f"repos/{slug}/issues/comments?since={since}&sort=updated&direction=asc&per_page=100"
    args = ["-H", f"If-None-Match: {etag}", path] if etag else [path]
    reply = _gh(args)
    if reply.status == HTTPStatus.NOT_MODIFIED:
        return None
    if reply.status != HTTPStatus.OK:
        raise GithubError(f"listing comments on {slug} failed ({reply.status}): {reply.body}")
    try:
        return Page(comments=_COMMENTS.validate_json(reply.body), etag=reply.headers.get("etag"))
    except ValidationError as exc:
        raise GithubError(f"unexpected comment list from {slug}: {exc}") from exc


def claim(slug: Slug, comment_id: int) -> int | None:
    """Claim a comment with a 👀 reaction. Returns its ID, or None if the reaction was there.

    GitHub returns 201 for a new reaction and 200 for one this account already
    added. Every machine reacts as the same account, so a 200 means another
    machine (or an earlier pass) claimed the comment first.
    """
    reply = _gh(
        [
            "-X",
            "POST",
            "-f",
            f"content={CLAIM_REACTION}",
            f"repos/{slug}/issues/comments/{comment_id}/reactions",
        ]
    )
    if reply.status == HTTPStatus.OK:
        return None
    if reply.status != HTTPStatus.CREATED:
        raise GithubError(f"reacting to comment {comment_id} failed ({reply.status}): {reply.body}")
    try:
        return int(json.loads(reply.body)["id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise GithubError(f"unexpected reaction reply for comment {comment_id}: {exc}") from exc


def release(slug: Slug, comment_id: int, reaction_id: int) -> None:
    """Remove a claim after a failed start, so 👀 marks only comments the daemon acted on."""
    reply = _gh(
        ["-X", "DELETE", f"repos/{slug}/issues/comments/{comment_id}/reactions/{reaction_id}"]
    )
    if reply.status != HTTPStatus.NO_CONTENT:
        raise GithubError(f"removing the claim on comment {comment_id} failed ({reply.status})")
