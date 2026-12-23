"""Who ``.github/workflows/pr-auto-close.yml`` closes, decided by evaluating its ``if:``.

The workflow's whole behaviour is one expression: the job runs — comments and closes —
when it is true, and is skipped when it is false. Nothing can run it offline, so this
evaluates the expression as written in the file against the payload each kind of author
produces. A small evaluator rather than a string match on the YAML, so a clause that is
reordered, negated or mis-parenthesised is judged by what it decides.

The grammar is the subset the workflow uses — ``!``, ``&&``, ``||``, parentheses, ``==``,
``!=``, single-quoted strings, integers and dotted payload paths — and anything else is a
parse error, so widening the expression means widening this file on purpose. Comparison
follows GitHub's rules for the cases that arise here: strings compare case-insensitively,
and a missing property is null. GitHub's coercion between types (``'1' == 1`` is true there)
is deliberately not modelled: comparing a string with a number raises, so an edit that
starts relying on coercion fails here loudly rather than being judged by different rules.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "pr-auto-close.yml"

BOT_LOGIN = "tadasant-zimmer-agent[bot]"
BOT_ID = 368640181
DEPENDABOT_LOGIN = "dependabot[bot]"
DEPENDABOT_ID = 49699333

_TOKEN = re.compile(
    r"\s*(?:(?P<op>&&|\|\||==|!=|!|\(|\))|'(?P<str>(?:[^']|'')*)'|(?P<int>\d+)"
    r"|(?P<path>[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))"
)


def _tokens(expr: str) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    pos = 0
    expr = expr.strip()
    while pos < len(expr):
        m = _TOKEN.match(expr, pos)
        if m is None or m.end() == pos:
            raise ValueError(f"unsupported syntax at {expr[pos:]!r}")
        pos = m.end()
        if m.group("op") is not None:
            out.append(("op", m.group("op")))
        elif m.group("str") is not None:
            out.append(("lit", m.group("str").replace("''", "'")))
        elif m.group("int") is not None:
            out.append(("lit", int(m.group("int"))))
        else:
            out.append(("path", m.group("path")))
    return out


def _equal(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is b
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()
    if isinstance(a, str) != isinstance(b, str):
        raise ValueError(f"mixed-type comparison {a!r} == {b!r} is not modelled")
    return bool(a == b)


class _Parser:
    def __init__(self, expr: str, context: dict[str, Any]) -> None:
        self.toks = _tokens(expr)
        self.i = 0
        self.context = context

    def parse(self) -> bool:
        value = self._or()
        if self.i != len(self.toks):
            raise ValueError(f"trailing tokens: {self.toks[self.i :]}")
        return bool(value)

    def _peek(self) -> tuple[str, Any] | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def _take(self, op: str) -> bool:
        if self._peek() == ("op", op):
            self.i += 1
            return True
        return False

    def _or(self) -> Any:
        value = self._and()
        while self._take("||"):
            right = self._and()
            value = value or right
        return value

    def _and(self) -> Any:
        value = self._compare()
        while self._take("&&"):
            right = self._compare()
            value = value and right
        return value

    def _compare(self) -> Any:
        left = self._unary()
        if self._take("=="):
            return _equal(left, self._unary())
        if self._take("!="):
            return not _equal(left, self._unary())
        return left

    def _unary(self) -> Any:
        if self._take("!"):
            return not self._unary()
        if self._take("("):
            value = self._or()
            if not self._take(")"):
                raise ValueError("unbalanced parenthesis")
            return value
        tok = self._peek()
        if tok is None:
            raise ValueError("unexpected end of expression")
        self.i += 1
        kind, raw = tok
        if kind == "lit":
            return raw
        if kind == "path":
            node: Any = self.context
            for part in str(raw).split("."):
                node = node.get(part) if isinstance(node, dict) else None
            return node
        raise ValueError(f"unexpected {raw!r}")


def _workflow() -> dict[Any, Any]:
    loaded = yaml.safe_load(WORKFLOW.read_text())
    assert isinstance(loaded, dict)
    return loaded


def _condition() -> str:
    condition = _workflow()["jobs"]["close"]["if"]
    assert isinstance(condition, str)
    stripped = condition.strip()
    if stripped.startswith("${{") and stripped.endswith("}}"):
        stripped = stripped[3:-2]
    return stripped


def closes(*, login: str, user_type: str, user_id: int, association: str) -> bool:
    """True when the workflow would comment on and close a PR from this author."""
    context = {
        "github": {
            "event": {
                "pull_request": {
                    "author_association": association,
                    "user": {"login": login, "type": user_type, "id": user_id},
                }
            }
        }
    }
    return _Parser(_condition(), context).parse()


def test_the_owner_is_not_closed() -> None:
    assert not closes(login="tadasant", user_type="User", user_id=1, association="OWNER")


@pytest.mark.parametrize("association", ["MEMBER", "COLLABORATOR"])
def test_members_and_collaborators_are_not_closed(association: str) -> None:
    assert not closes(login="someone", user_type="User", user_id=2, association=association)


@pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR"])
@pytest.mark.parametrize("login", [BOT_LOGIN, "tadasant-zimmer-agent", BOT_LOGIN.upper()])
def test_the_agent_app_bot_is_not_closed(login: str, association: str) -> None:
    assert not closes(login=login, user_type="Bot", user_id=BOT_ID, association=association)


@pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR"])
def test_dependabot_is_not_closed(association: str) -> None:
    assert not closes(
        login=DEPENDABOT_LOGIN, user_type="Bot", user_id=DEPENDABOT_ID, association=association
    )


@pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR"])
def test_an_outside_user_is_closed(association: str) -> None:
    assert closes(login="octocat", user_type="User", user_id=583231, association=association)


@pytest.mark.parametrize(
    ("login", "user_type", "user_id"),
    [
        # A person who registered the bare name: right login, wrong type and id.
        ("tadasant-zimmer-agent", "User", 99),
        # Someone else's App, and GitHub's own bot — the exemption is not "any bot".
        ("some-other-app[bot]", "Bot", 12345),
        ("github-actions[bot]", "Bot", 41898282),
        # The bot's login on a different account id, and the bot's id under another login.
        (BOT_LOGIN, "Bot", 12345),
        ("some-other-app[bot]", "Bot", BOT_ID),
        # The bot's login and id on a non-Bot account type.
        (BOT_LOGIN, "User", BOT_ID),
        # The same three for Dependabot, plus one bot's login on the other's id.
        (DEPENDABOT_LOGIN, "Bot", 12345),
        ("some-other-app[bot]", "Bot", DEPENDABOT_ID),
        (DEPENDABOT_LOGIN, "User", DEPENDABOT_ID),
        (DEPENDABOT_LOGIN, "Bot", BOT_ID),
    ],
)
def test_look_alikes_and_other_bots_are_still_closed(
    login: str, user_type: str, user_id: int
) -> None:
    assert closes(login=login, user_type=user_type, user_id=user_id, association="NONE")


def test_the_trigger_is_pull_request_target_opened_and_reopened_only() -> None:
    # PyYAML reads the bare key `on` as the boolean True.
    triggers = _workflow()[True]
    assert triggers == {"pull_request_target": {"types": ["opened", "reopened"]}}


def test_the_evaluator_rejects_syntax_it_does_not_model() -> None:
    with pytest.raises(ValueError):
        _Parser("contains(github.event.pull_request.user.login, '[bot]')", {}).parse()
