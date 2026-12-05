import base64
import dataclasses
import itertools
import json
import os
import time
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from unittest.mock import MagicMock, call, patch

import pytest
import requests as _requests  ## used by test_token_introspection

from rcpond import config, servicenow
from rcpond.config import AuthMode
from rcpond.servicenow import (
    ComputeAllocationRequestTicket,
    NoteEntry,
    RelatedTicketMatch,
    ServiceNow,
    Ticket,
    TicketStateFilter,
)


def test_fullticket_alias_warns_and_resolves_to_new_class():
    with pytest.warns(DeprecationWarning, match="FullTicket is deprecated"):
        alias = servicenow.FullTicket
    assert alias is ComputeAllocationRequestTicket


def test_fullticket_alias_is_listed_in_dir():
    assert "FullTicket" in dir(servicenow)


def test_ticketstate_alias_warns_and_resolves_to_new_enum():
    with pytest.warns(DeprecationWarning, match="TicketState is deprecated"):
        alias = servicenow.TicketState
    assert alias is TicketStateFilter


def test_ticketstate_alias_is_listed_in_dir():
    assert "TicketState" in dir(servicenow)


def test_unknown_attribute_still_raises():
    """The alias table must not turn a typo into a silent miss."""
    with pytest.raises(AttributeError, match="no attribute 'NoSuchName'"):
        _ = servicenow.NoSuchName


def _make_jwt(sub: str) -> str:
    """Build a minimal JWT with the given sub claim (no real signature)."""
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.fake-sig"


@pytest.fixture()
def dev_instance_config(monkeypatch, tmp_path) -> config.Config:
    ## XDG_CONFIG_HOME is pointed at an empty tmp_path so the repo-root `.env` is the only
    ## file that loads. The default XDG config names the *production* instance, and these
    ## tests write to tickets.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    ## `ServiceNow` reads none of the rules/templates config — only the URLs, auth mode,
    ## query and ticket type. Requiring them here would make these tests fail when an
    ## unrelated Jinja2 template broke, and would need a rules file none of them use.
    return config.Config(".env", require_rules_and_templates=False)


@pytest.fixture()
def dev_instance_sn(dev_instance_config) -> servicenow.ServiceNow:
    return servicenow.ServiceNow(dev_instance_config)


@pytest.fixture()
def ticket():
    return Ticket(
        sys_id="abc123",
        number="RES0001000",
        opened_at="01/01/2026 09:00:00",
        requested_for="Test User",
        u_category="HPC",
        u_sub_category="New",
        short_description="Request access to HPC and cloud computing facilities",
        state="New",
        assigned_to="",
        work_notes="",
        comments="",
    )


## ── Authentication wiring in __init__ ───────────────────────────────────────

_SUBSCRIPTION_KEY_HEADER = "Ocp-Apim-Subscription-Key"
_TEST_QUERY = "short_description=Request access to HPC and cloud computing facilities"


_CLIENT_ID_COUNTER = itertools.count()


def _unique_client_id() -> str:
    """Return a client ID unique to the calling test.

    The client-credentials token cache is process-wide and keyed by client ID, so two
    tests sharing one would share cached tokens — and a test could pass by reading a
    token another test fetched. pytest exports the running test's node ID, so deriving
    the default from it makes uniqueness automatic rather than something each test author
    has to remember. The counter disambiguates several configs built within one test.
    """
    node = os.environ.get("PYTEST_CURRENT_TEST", "unknown-test").partition(" ")[0]
    return f"{node}-{next(_CLIENT_ID_COUNTER)}"


def _sn_config(
    auth_mode: AuthMode,
    servicenow_token: str | None = None,
    ticket_type: str | None = None,
    client_id: str | None = None,
) -> MagicMock:
    """A config sufficient to construct ServiceNow, in the given auth mode.

    ``client_id`` defaults to a value unique to the running test; pass one explicitly
    only when the test asserts on it.
    """
    cfg = MagicMock()
    cfg.ticket_type = ticket_type
    cfg.servicenow_auth_mode = auth_mode
    cfg.servicenow_url = "https://example.com/api/now/table"
    cfg.servicenow_web_url = "https://example.com"
    cfg.servicenow_query = _TEST_QUERY
    cfg.servicenow_token = servicenow_token
    cfg.servicenow_client_id = client_id or _unique_client_id()
    cfg.servicenow_client_secret = "csec"
    return cfg


def _make_sn(
    auth_mode: AuthMode = AuthMode.token,
    *,
    id_token: str | None = None,
    servicenow_token: str | None = "gw-key",
    ticket_type: str | None = None,
) -> ServiceNow:
    """Build a ServiceNow through its real constructor, then stub out the HTTP session.

    Going through ``__init__`` means the auth wiring under test — mode, headers, whether
    an id_token is adopted — is exercised rather than bypassed. Tests therefore describe
    a *configuration*, not a set of internal attributes to poke.

    The token functions are patched at their source so no browser opens and no token
    endpoint is contacted; ``id_token`` is what ``get_id_token()`` would have returned.
    """
    cfg = _sn_config(auth_mode, servicenow_token, ticket_type)
    with (
        patch("rcpond.auth.get_bearer_token", return_value="tok"),
        patch("rcpond.auth.get_id_token", return_value=id_token),
    ):
        sn = ServiceNow(cfg)

    ## Replace the real session; every test below asserts on calls, not on the wire.
    ## Header assertions live in test_auth_header_composition, which keeps the real one.
    sn.session = MagicMock()
    return sn


@pytest.fixture()
def sn_instance():
    """A ServiceNow in static-token mode with the HTTP session replaced by a MagicMock."""
    return _make_sn()


@pytest.mark.parametrize(
    ("auth_mode", "servicenow_token", "expect_bearer", "expect_subscription_key"),
    [
        (AuthMode.token, "gw-key", False, True),
        (AuthMode.oauth_user, None, True, False),
        (AuthMode.oauth_user, "gw-key", True, True),
        (AuthMode.oauth_client_credentials, None, True, False),
        (AuthMode.oauth_client_credentials, "gw-key", True, True),
    ],
    ids=[
        "token_sends_key_only",
        "interactive_sends_bearer_only",
        "interactive_sends_both_when_key_configured",
        "client_credentials_sends_bearer_only",
        "client_credentials_sends_both_when_key_configured",
    ],
)
def test_auth_header_composition(auth_mode, servicenow_token, expect_bearer, expect_subscription_key):
    """The gateway subscription key and the OAuth bearer are independent.

    The key authenticates the caller to the API gateway; the bearer authenticates the
    principal to ServiceNow. Either, both or neither may be needed, so presence of one
    must not suppress the other.
    """
    cfg = _sn_config(auth_mode, servicenow_token)

    with (
        patch("rcpond.auth.get_bearer_token", return_value="tok") as mock_bearer,
        patch("rcpond.auth.get_id_token", return_value=None),
    ):
        sn = ServiceNow(cfg)
        ## Applied inside the patch: the hook calls get_bearer_token at request time, so
        ## outside this block it would reach the real one and the MagicMock config.
        actual_auth_token = (
            sn.session.auth(_prepared_request()).headers.get("Authorization") if sn.session.auth else None
        )

    headers = sn.session.headers
    ## The bearer arrives per request via session.auth, not as a fixed header — see
    ## "Per-request token refresh" below. The subscription key is a fixed header.
    assert (sn.session.auth is not None) is expect_bearer
    assert (_SUBSCRIPTION_KEY_HEADER in headers) is expect_subscription_key
    if expect_bearer:
        assert actual_auth_token == "Bearer tok"
    else:
        assert "Authorization" not in headers
        mock_bearer.assert_not_called()
    if expect_subscription_key:
        assert headers[_SUBSCRIPTION_KEY_HEADER] == servicenow_token


## ── Per-request token refresh ───────────────────────────────────────────────
##
## A batch run holds one ServiceNow for the whole job. Setting the Authorization header
## once at construction means a token that expires mid-run keeps being sent until every
## request 401s — so the expiry check has to run per request, not per instance.


def _prepared_request():
    return _requests.Request("GET", "https://example.com/api").prepare()


def _token_factory(fetches: list, lifetime: int):
    """Return a _run_client_credentials_flow stand-in issuing distinct, numbered tokens."""

    def _flow(_config):
        fetches.append(1)
        return {"access_token": f"token-{len(fetches)}", "expires_at": time.time() + lifetime}

    return _flow


def test_expired_token_is_refetched_on_a_long_lived_instance():
    """The case the construction-time fetch cannot cover: expiry during a long run.

    Token-cache isolation is automatic: _sn_config derives a client ID from the running
    test's node ID, so no two tests share a cache entry.
    """
    fetches: list = []
    ## lifetime -1: every issued token is already expired, modelling a token that lapses
    ## partway through a batch.
    flow = _token_factory(fetches, lifetime=-1)

    with patch("rcpond.auth._run_client_credentials_flow", side_effect=flow):
        sn = ServiceNow(_sn_config(AuthMode.oauth_client_credentials))
        first = sn.session.auth(_prepared_request()).headers["Authorization"]
        second = sn.session.auth(_prepared_request()).headers["Authorization"]

    ## One fetch at construction (so bad credentials fail early), then one per request
    ## because each cached token is already expired.
    assert len(fetches) == 3
    assert first == "Bearer token-2"
    assert second == "Bearer token-3"


def test_valid_token_is_reused_across_requests():
    """Per-request refresh must not mean per-request refetch."""
    fetches: list = []
    flow = _token_factory(fetches, lifetime=3600)

    with patch("rcpond.auth._run_client_credentials_flow", side_effect=flow):
        sn = ServiceNow(_sn_config(AuthMode.oauth_client_credentials))
        headers = [sn.session.auth(_prepared_request()).headers["Authorization"] for _ in range(3)]

    assert len(fetches) == 1
    assert headers == ["Bearer token-1"] * 3


def test_static_token_mode_installs_no_auth_hook():
    """Nothing to refresh without OAuth; the subscription key is a fixed header."""
    with patch("rcpond.auth.get_bearer_token") as mock_bearer:
        sn = ServiceNow(_sn_config(AuthMode.token, "gw-key"))

    assert sn.session.auth is None
    mock_bearer.assert_not_called()


def test_client_credentials_does_not_adopt_a_cached_user_id_token():
    """A machine session must not inherit a human's identity from the on-disk cache.

    get_id_token() reads $XDG_CACHE_HOME/rcpond/tokens.json, which only the browser-based
    flow ever writes — a Client Credentials `rcpond login` leaves it untouched. It
    therefore holds the tokens of whoever last completed a browser login on this host,
    who need not be the person or process running now. Reading it in Client Credentials
    mode would make the bot act as that person.
    """
    cfg = _sn_config(AuthMode.oauth_client_credentials)

    with (
        patch("rcpond.auth.get_bearer_token", return_value="tok"),
        patch("rcpond.auth.get_id_token", return_value=_make_jwt("some-human-sys-id")) as mock_id_token,
    ):
        sn = ServiceNow(cfg)

    assert sn._id_token is None
    mock_id_token.assert_not_called()


## No direct test of the _acts_as_user / _is_oauth flags: they are internal derivations,
## and their observable effects are covered by test_auth_header_composition (bearer vs
## gateway key), test_client_credentials_does_not_adopt_a_cached_user_id_token (identity)
## and test_get_tickets_state_combinations (which filtering branch is taken).


def test_web_url_returns_correct_url(sn_instance, ticket):
    url = sn_instance.web_url(ticket)
    assert url == f"https://example.com/x_tati_resmgt_research.do?sys_id={ticket.sys_id}"


def test_web_url_strips_trailing_slash(sn_instance, ticket):
    sn_instance._web_base_url = "https://example.com/"
    url = sn_instance.web_url(ticket)
    assert "example.com//" not in url


## ── assign_to_me ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "auth_mode",
    [AuthMode.token, AuthMode.oauth_client_credentials],
    ids=["static_token", "client_credentials"],
)
def test_assign_to_me_raises_without_an_interactive_user(ticket, auth_mode):
    """Only the interactive flow may claim a ticket.

    Static token auth carries no identity at all. Client Credentials resolves to a
    service account and *could* technically assign — see the recorded result in
    test_client_credentials_identity_resolution — but assigning tickets to the bot is
    not believed to be a useful ServiceNow workflow, so it is blocked by choice.
    """
    sn = _make_sn(auth_mode)
    with pytest.raises(NotImplementedError, match="OAuth"):
        sn.assign_to_me(ticket)


def test_assign_to_me_calls_assign_to_with_current_user(ticket):
    """With OAuth, assign_to_me decodes the id_token sub and calls assign_to."""
    sn = _make_sn(AuthMode.oauth_user, id_token=_make_jwt("user-sys-id-123"))
    with patch.object(sn, "assign_to") as mock_assign:
        sn.assign_to_me(ticket)
    mock_assign.assert_called_once_with(ticket, "user-sys-id-123")


def test_current_user_sys_id_decodes_jwt(sn_instance):
    """_current_user_sys_id extracts the sub claim from the id_token."""
    sn_instance._id_token = _make_jwt("abc-xyz-456")
    assert sn_instance._current_user_sys_id() == "abc-xyz-456"


def test_current_user_sys_id_raises_without_id_token(sn_instance):
    """_current_user_sys_id raises RuntimeError when no id_token and sys_user fallback also fails."""
    sn_instance._id_token = None
    sn_instance.session.get.return_value.ok = False
    sn_instance.session.get.return_value.status_code = 401
    with pytest.raises(RuntimeError, match="401"):
        sn_instance._current_user_sys_id()


def test_fetch_current_user_claims_raises_on_http_error(sn_instance):
    """HTTP error from sys_user endpoint raises RuntimeError containing the status code."""
    sn_instance._id_token = None
    sn_instance.session.get.return_value.ok = False
    sn_instance.session.get.return_value.status_code = 403
    with pytest.raises(RuntimeError, match="403"):
        sn_instance._fetch_current_user_claims()


def test_fetch_current_user_claims_raises_on_empty_result(sn_instance):
    """Empty sys_user result raises RuntimeError."""
    sn_instance._id_token = None
    sn_instance.session.get.return_value.ok = True
    sn_instance.session.get.return_value.json.return_value = {"result": []}
    with pytest.raises(RuntimeError, match="no user record"):
        sn_instance._fetch_current_user_claims()


def test_ticket_assign_to_me_delegates_to_service_now(ticket):
    """Ticket.assign_to_me delegates to service_now.assign_to_me."""
    sn = MagicMock(spec=ServiceNow)
    ticket.assign_to_me(sn)
    sn.assign_to_me.assert_called_once_with(ticket)


def test_assign_to_valid_assignee(sn_instance, ticket):
    """When ServiceNow recognises the assignee, the new assignee dict is returned.
    (Makes assumptions about the internal working of `assign_to`)
    """
    original = {"display_value": "Alice Smith", "value": "orig-sys-id"}
    new = {"display_value": "Bob Jones", "value": "bob-sys-id"}

    with (
        patch.object(sn_instance, "get_assignee", side_effect=[original, new]),
        patch.object(sn_instance, "_attempt_assign_to") as mock_attempt,
    ):
        result = sn_instance.assign_to(ticket, "bob@example.com")

    assert result == new
    mock_attempt.assert_called_once_with(ticket, "bob@example.com")


def test_assign_to_invalid_assignee_reverts(sn_instance, ticket):
    """When ServiceNow does not recognise the assignee, the ticket is reverted and ValueError raised.
    (Makes assumptions about the internal working of `assign_to`)
    """
    original = {"display_value": "Alice Smith", "value": "orig-sys-id"}
    not_recognised = {"display_value": "", "value": ""}

    with (
        patch.object(sn_instance, "get_assignee", side_effect=[original, not_recognised]),
        patch.object(sn_instance, "_attempt_assign_to") as mock_attempt,
        pytest.raises(ValueError, match="nobody@example.com"),
    ):
        sn_instance.assign_to(ticket, "nobody@example.com")

    assert mock_attempt.call_args_list == [
        call(ticket, "nobody@example.com"),
        call(ticket, "orig-sys-id"),
    ]


def test_assign_to_empty_string_unassigns(sn_instance, ticket):
    """Passing assignee='' unassigns the ticket and returns the empty assignee dict.
    (Makes assumptions about the internal working of `assign_to`)
    """
    original = {"display_value": "Alice Smith", "value": "orig-sys-id"}
    unassigned = {"display_value": "", "value": ""}

    with (
        patch.object(sn_instance, "get_assignee", side_effect=[original, unassigned]),
        patch.object(sn_instance, "_attempt_assign_to") as mock_attempt,
    ):
        result = sn_instance.assign_to(ticket, "")

    assert result == unassigned
    mock_attempt.assert_called_once_with(ticket, "")


def test_parse_comment_display_values():
    input = (
        "11/03/2026 13:32:41 - Research API User (Work notes)\n"
        "A multiline \n"
        "work note\n"
        "\n"
        "11/03/2026 11:18:09 - Joe Bloggs (Work notes)\n"
        "[code]<p>Manually added work note.</p>[/code]\n"
        "\n"
        "11/03/2026 11:00:20 - Research API User (Work notes)\n"
        "A work note...\n"
        "\n"
        "... which is extended over a blank line"
        "\n"
        "11/03/2026 11:00:21 - Research API User (Work notes)\n"
        "A work note\n"
        "\n"
    )

    expected_output = [
        NoteEntry(datetime(2026, 3, 11, 13, 32, 41), "Research API User", "Work notes", "A multiline \nwork note"),
        NoteEntry(
            datetime(2026, 3, 11, 11, 18, 9),
            "Joe Bloggs",
            "Work notes",
            "[code]<p>Manually added work note.</p>[/code]",
        ),
        NoteEntry(
            datetime(2026, 3, 11, 11, 0, 20),
            "Research API User",
            "Work notes",
            "A work note...\n\n... which is extended over a blank line",
        ),
        NoteEntry(datetime(2026, 3, 11, 11, 0, 21), "Research API User", "Work notes", "A work note"),
    ]

    actual_output = servicenow._parse_comment_display_values(input)

    assert len(actual_output) == len(expected_output)
    assert actual_output == expected_output


## ── get_comments / post_comment ─────────────────────────────────────────────


@pytest.fixture()
def _comments_enabled(monkeypatch):
    """Open the customer-visible-comment gate for the duration of one test.

    Every test here sets `ALLOW_COMMENTS_ON_SN_TICKETS` explicitly, in whichever direction
    it needs, rather than relying on the module default. The default is expected to change
    as this feature is rolled out, and a test that silently depends on it would start
    passing or failing for reasons that have nothing to do with the code under test.
    """
    monkeypatch.setattr(servicenow, "ALLOW_COMMENTS_ON_SN_TICKETS", True)


@pytest.fixture()
def _comments_disabled(monkeypatch):
    """Close the customer-visible-comment gate. See `_comments_enabled`."""
    monkeypatch.setattr(servicenow, "ALLOW_COMMENTS_ON_SN_TICKETS", False)


## A `comments` display-value string as ServiceNow returns it. Note the journal name:
## `comments` is surfaced as "Additional comments", not "Work notes".
_COMMENTS_DISPLAY_VALUE = (
    "11/03/2026 13:32:41 - Joe Bloggs (Additional comments)\n"
    "A reply from the requester\n"
    "\n"
    "11/03/2026 11:18:09 - RCPond (Additional comments)\n"
    "An earlier comment\n"
    "\n"
)


def test_get_comments_parses_the_comments_field(sn_instance, ticket):
    """get_comments reads `comments` and parses it, mirroring get_work_notes."""
    with patch.object(sn_instance, "_fetch_fields", return_value={"comments": _COMMENTS_DISPLAY_VALUE}) as mock_fetch:
        result = sn_instance.get_comments(ticket)

    ## It must request `comments` and nothing else — reading work_notes here would make
    ## the two journals indistinguishable to callers.
    mock_fetch.assert_called_once_with(ticket.sys_id, {"comments"})
    assert result == [
        NoteEntry(
            datetime(2026, 3, 11, 13, 32, 41),
            "Joe Bloggs",
            "Additional comments",
            "A reply from the requester",
        ),
        NoteEntry(datetime(2026, 3, 11, 11, 18, 9), "RCPond", "Additional comments", "An earlier comment"),
    ]


def test_get_comments_on_a_ticket_with_none(sn_instance, ticket):
    """A ticket with no comments yields an empty list, not an error."""
    with patch.object(sn_instance, "_fetch_fields", return_value={"comments": ""}):
        assert sn_instance.get_comments(ticket) == []


@pytest.mark.usefixtures("_comments_disabled")
def test_post_comment_raises_when_the_gate_is_closed(sn_instance, ticket):
    """With comments disabled, post_comment refuses loudly and writes nothing.

    Refusing rather than quietly doing nothing is deliberate. A silent no-op is exactly the
    failure mode that made the `state` field so expensive to diagnose: the caller is told
    the write succeeded, the recipient never hears, and nothing looks wrong.
    """
    with pytest.raises(RuntimeError, match="ALLOW_COMMENTS_ON_SN_TICKETS"):
        sn_instance.post_comment(ticket, "Hello researcher", tool_name="post_freeform_comment")

    sn_instance.session.patch.assert_not_called()


@pytest.mark.usefixtures("_comments_enabled")
def test_post_comment_patches_only_the_comments_field(sn_instance, ticket):
    """post_comment writes `comments`, and must not touch `work_notes`."""
    sn_instance.post_comment(ticket, "Hello researcher", tool_name="post_freeform_comment")

    sn_instance.session.patch.assert_called_once()
    url = sn_instance.session.patch.call_args.args[0]
    payload = sn_instance.session.patch.call_args.kwargs["json"]

    assert url.endswith(f"/{ticket.sys_id}")
    assert set(payload) == {"comments"}
    assert payload["comments"].endswith("Hello researcher")


@pytest.mark.usefixtures("_comments_enabled")
def test_post_comment_is_recognised_as_an_rcpond_note(sn_instance, ticket):
    """A comment RCPond posts must be identifiable as RCPond's own by the audit logic.

    This is decision (a) in planning/post-comments.md: comments carry the same prefix as
    work notes, so ``is_rcpond_processed``, ``rcpond_note_count`` and
    ``has_subsequent_manual_interaction`` keep working for this field. If the prefix
    format is ever changed, this is the test that should fail first.
    """
    sn_instance.post_comment(ticket, "Hello researcher", tool_name="post_freeform_comment")
    posted = sn_instance.session.patch.call_args.kwargs["json"]["comments"]

    entry = NoteEntry(datetime(2026, 1, 1, 12, 0, 0), "RCPond", "Additional comments", posted)
    assert servicenow._is_rcpond_note(entry)
    assert not servicenow._is_manual_note(entry)


@pytest.mark.usefixtures("_comments_enabled")
def test_post_comment_records_the_tool_name(sn_instance, ticket):
    """The posting tool is recoverable from the comment, as it is for work notes."""
    sn_instance.post_comment(ticket, "Hello researcher", tool_name="github_onboarding")
    posted = sn_instance.session.patch.call_args.kwargs["json"]["comments"]

    match = servicenow._RCPOND_TOOL_NAME_RE.match(posted)
    assert match is not None
    assert match.group(1) == "github_onboarding"


@pytest.mark.usefixtures("_comments_enabled")
def test_post_comment_raises_on_http_error(sn_instance, ticket):
    """A failed write is not swallowed: comments reach a researcher, so silence is unsafe."""
    sn_instance.session.patch.return_value.raise_for_status.side_effect = _requests.HTTPError("500")

    with pytest.raises(_requests.HTTPError):
        sn_instance.post_comment(ticket, "Hello researcher", tool_name="post_freeform_comment")


## ── get_watchers / add_watcher ──────────────────────────────────────────────

## Synthetic sys_ids. No real identifier belongs in the repo, but the *shape* is part of what
## these tests check — 32 hex characters, and in particular never containing a comma — so
## these keep the shape while being obviously invented.
_WATCHER_A = "a" * 31 + "1"
_WATCHER_B = "b" * 31 + "2"
_WATCHER_B_EMAIL = "second.watcher@example.com"


class _FakeResponse:
    """Just enough of a `requests.Response` for the ServiceNow client."""

    def __init__(self, payload: dict, error: Exception | None = None, status_code: int = 200) -> None:
        self._payload = payload
        self._error = error
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self._error is not None:
            raise self._error

    def json(self) -> dict:
        return self._payload


class _FakeWatchListSession:
    """A session that models the ServiceNow behaviour which makes this feature dangerous.

    Two real behaviours, both established by `scripts/probe_watch_list.py`:

    1. **A PATCH replaces `watch_list`; it does not append.** This is the whole reason
       `add_watcher` is not a one-line method.
    2. **An unrecognised identifier is silently dropped** — HTTP 200, nothing stored.

    Modelling them rather than scripting replies matters. A canned `side_effect` list hands
    back whatever the test author expected, so it cannot fail when the code under test is
    wrong about how the API behaves: it would confirm the author's model, not the method.
    Here the fake is faithful and uncooperative, so a destructive `add_watcher` genuinely
    loses a watcher and the assertion genuinely fails.
    """

    def __init__(
        self,
        sys_ids: list[str],
        *,
        resolves: dict[str, str] | None = None,
        display: str = "",
        emails: dict[str, str] | None = None,
        sys_user_status: int = 200,
    ) -> None:
        self.value = ",".join(sys_ids)
        self.display = display
        ## Identifiers ServiceNow would recognise, mapped to the sys_id they resolve to.
        ## Anything not in here (and not already a known sys_id) is dropped on write.
        self.resolves = {_WATCHER_A: _WATCHER_A, _WATCHER_B: _WATCHER_B, **(resolves or {})}
        ## What `GET /sys_user/{sys_id}` returns. Separate from `resolves` on purpose: the
        ## gateway exposes these two directions independently, and the whole point of the
        ## disambiguation is that only this one is a lookup RCPond can perform itself.
        self.emails = emails or {}
        ## 404 here models the gateway withholding `sys_user` on an instance, which is the
        ## case the code has to degrade through rather than crash on.
        self.sys_user_status = sys_user_status
        self.patches: list[dict] = []
        self.sys_user_gets: list[str] = []

        self.patch_error: Exception | None = None

    def get(self, url: str = "", **_kwargs) -> _FakeResponse:
        if "/sys_user/" in url:
            sys_id = url.rsplit("/", 1)[-1]
            self.sys_user_gets.append(sys_id)
            if self.sys_user_status != 200:
                return _FakeResponse({}, status_code=self.sys_user_status)
            record = {"sys_id": sys_id, "name": ""}
            if sys_id in self.emails:
                record["email"] = self.emails[sys_id]
            return _FakeResponse({"result": record})
        return _FakeResponse({"result": {"watch_list": {"value": self.value, "display_value": self.display}}})

    def _store(self, submitted: str) -> None:
        kept = [self.resolves[e] for e in (x.strip() for x in submitted.split(",")) if e in self.resolves]
        self.value = ",".join(dict.fromkeys(kept))

    def patch(self, *_args, **kwargs) -> _FakeResponse:
        ## Every PATCH is recorded in order, including the `comments` write, because the
        ## ordering between the two is itself the thing `notify_with_comment` must get
        ## right: a watcher added after the comment is notified of nothing.
        self.patches.append(kwargs["json"])
        if self.patch_error is None and "watch_list" in kwargs["json"]:
            self._store(kwargs["json"]["watch_list"])
        return _FakeResponse({"result": {}}, error=self.patch_error)


class _LosesExistingWatchersSession(_FakeWatchListSession):
    """A server that keeps only the last identifier written.

    Not behaviour anyone has observed — it exists so that `add_watcher`'s "did everyone
    already there survive?" check is covered by a test rather than merely asserted in a
    comment. The faithful fake above will never produce this, which is precisely why it
    needs its own stub.
    """

    def _store(self, submitted: str) -> None:
        last = [x.strip() for x in submitted.split(",") if x.strip()][-1]
        self.value = self.resolves.get(last, "")


def test_get_watchers_on_an_empty_watch_list(sn_instance, ticket):
    """No watchers yields an empty list, not a list containing one empty string."""
    sn_instance.session = _FakeWatchListSession([])
    assert sn_instance.get_watchers(ticket) == []


def test_get_watchers_pairs_display_names_when_unambiguous(sn_instance, ticket):
    """When the two sides agree in length, each sys_id carries its name."""
    sn_instance.session = _FakeWatchListSession([_WATCHER_A, _WATCHER_B], display="First Watcher,Second Watcher")

    assert sn_instance.get_watchers(ticket) == [
        {"value": _WATCHER_A, "display_value": "First Watcher"},
        {"value": _WATCHER_B, "display_value": "Second Watcher"},
    ]


def test_get_watchers_does_not_mis_pair_a_name_containing_a_comma(sn_instance, ticket):
    """A display name with a comma must not corrupt the list.

    Both sides come back comma-separated. Splitting `display_value` turns
    'Surname, Forename' into two entries, which would shift every later name onto the wrong
    sys_id — wrong, and silently so. The sys_ids are fixed-width hex and never contain a
    comma, so they are authoritative; names are dropped when the two sides disagree rather
    than guessed at.
    """
    sn_instance.session = _FakeWatchListSession([_WATCHER_A, _WATCHER_B], display="Surname, Forename,Second Watcher")

    watchers = sn_instance.get_watchers(ticket)

    assert [w["value"] for w in watchers] == [_WATCHER_A, _WATCHER_B]
    assert [w["display_value"] for w in watchers] == ["", ""]


def test_add_watcher_preserves_the_existing_watchers(sn_instance, ticket):
    """The whole point: a PATCH overwrites `watch_list`, so the write must carry everyone.

    The fake drops whatever the write omits, exactly as ServiceNow does, so an
    `add_watcher` that sends only the new identifier really does lose the existing watcher
    here. A ticket with an *empty* watch list could not catch that — appending and
    overwriting are indistinguishable from empty — which is how this would reach production.
    """
    fake = _FakeWatchListSession([_WATCHER_A])
    sn_instance.session = fake

    sn_instance.add_watcher(ticket, _WATCHER_B)

    assert fake.value.split(",") == [_WATCHER_A, _WATCHER_B]


def test_add_watcher_resolves_an_email_address(sn_instance, ticket):
    """An email address is accepted, as it is by `assign_to`; ServiceNow resolves it."""
    fake = _FakeWatchListSession([_WATCHER_A], resolves={_WATCHER_B_EMAIL: _WATCHER_B})
    sn_instance.session = fake

    result = sn_instance.add_watcher(ticket, _WATCHER_B_EMAIL)

    assert fake.value.split(",") == [_WATCHER_A, _WATCHER_B]
    assert [w["value"] for w in result] == [_WATCHER_A, _WATCHER_B]


def test_add_watcher_is_idempotent(sn_instance, ticket):
    """Adding someone already watching changes nothing and writes nothing."""
    fake = _FakeWatchListSession([_WATCHER_A, _WATCHER_B])
    sn_instance.session = fake

    result = sn_instance.add_watcher(ticket, _WATCHER_B)

    assert fake.patches == []
    assert [w["value"] for w in result] == [_WATCHER_A, _WATCHER_B]


def test_add_watcher_raises_when_the_identifier_is_not_recognised(sn_instance, ticket):
    """An unrecognised address must fail loudly, and must not drop the existing watchers.

    ServiceNow signals an unknown reference by accepting the write and storing nothing —
    HTTP 200, no error. Left unchecked that would post a comment nobody is notified of,
    which is the failure mode this whole feature exists to avoid. The fake reproduces it
    rather than being told to return it.
    """
    fake = _FakeWatchListSession([_WATCHER_A])
    sn_instance.session = fake

    with pytest.raises(RuntimeError, match="nobody@example.com"):
        sn_instance.add_watcher(ticket, "nobody@example.com")

    ## The pre-existing watcher is still there: failing must not also destroy the list.
    assert fake.value == _WATCHER_A


## ── add_watcher: telling "already watching" from "not recognised" ───────────

## Both leave the stored list unchanged after an *email* write, because ServiceNow resolves
## the address itself and dedupes. The two are distinguished by resolving each sys_id
## already on the list back to an address — `GET /sys_user/{sys_id}`, the one direction the
## APIM gateway serves (the collection search is 404). See planning/post-comments.md.


def test_add_watcher_accepts_an_email_for_someone_already_watching(sn_instance, ticket):
    """The case that used to raise: an address belonging to an existing watcher.

    Nothing is stored because ServiceNow resolves the address to a sys_id already on the
    list. That is success — the intended recipient *will* be notified — and treating it as
    failure made `add_watcher` unusable for the common "add a watcher, comment repeatedly"
    pattern, since the second call always failed.
    """
    fake = _FakeWatchListSession(
        [_WATCHER_B],
        resolves={_WATCHER_B_EMAIL: _WATCHER_B},
        emails={_WATCHER_B: _WATCHER_B_EMAIL},
    )
    sn_instance.session = fake

    result = sn_instance.add_watcher(ticket, _WATCHER_B_EMAIL)

    assert [w["value"] for w in result] == [_WATCHER_B]


def test_add_watcher_matches_an_address_regardless_of_case(sn_instance, ticket):
    """Addresses are case-insensitive, and the two sides come from different systems.

    The caller's address is typed by a human or lifted from a ticket field; the stored one
    comes from `sys_user`. Comparing them literally would make the disambiguation fail on a
    capitalised address and fall through to a misleading "not recognised".
    """
    fake = _FakeWatchListSession(
        [_WATCHER_B],
        resolves={_WATCHER_B_EMAIL.upper(): _WATCHER_B},
        emails={_WATCHER_B: _WATCHER_B_EMAIL},
    )
    sn_instance.session = fake

    assert [w["value"] for w in sn_instance.add_watcher(ticket, _WATCHER_B_EMAIL.upper())] == [_WATCHER_B]


def test_add_watcher_error_names_the_single_cause_when_the_list_was_checked(sn_instance, ticket):
    """With every watcher resolved and none matching, "not recognised" is now a fact.

    The old message had to offer both causes. Once the list has been checked the remaining
    explanation is the only one, and the message should say so rather than hedge — an error
    that lists two possibilities invites the reader to assume the harmless one.
    """
    fake = _FakeWatchListSession([_WATCHER_B], emails={_WATCHER_B: _WATCHER_B_EMAIL})
    sn_instance.session = fake

    with pytest.raises(RuntimeError, match="does not recognise") as excinfo:
        sn_instance.add_watcher(ticket, "nobody@example.com")

    assert "already watching" not in str(excinfo.value)
    assert fake.value == _WATCHER_B


def test_add_watcher_keeps_the_ambiguity_when_the_lookup_is_unavailable(sn_instance, ticket):
    """A gateway that withholds `sys_user` degrades to the previous behaviour, and says so.

    ACLs are per-instance, so this route working on Dev proves nothing about production.
    When the list cannot be checked the honest answer is still "one of these two things",
    and the message must not claim the certainty the test above asserts.
    """
    fake = _FakeWatchListSession([_WATCHER_B], sys_user_status=404)
    sn_instance.session = fake

    with pytest.raises(RuntimeError, match="already watching") as excinfo:
        sn_instance.add_watcher(ticket, "nobody@example.com")

    assert "could not be checked" in str(excinfo.value)
    assert fake.value == _WATCHER_B


def test_add_watcher_does_not_look_up_anyone_on_the_happy_path(sn_instance, ticket):
    """The lookups cost one request per existing watcher, so they run only when needed.

    Deferring them to the failure branch keeps the normal case — adding someone who is not
    yet watching — at exactly the cost it had before, while still buying the certainty.
    """
    fake = _FakeWatchListSession([_WATCHER_A], resolves={_WATCHER_B_EMAIL: _WATCHER_B})
    sn_instance.session = fake

    sn_instance.add_watcher(ticket, _WATCHER_B_EMAIL)

    assert fake.sys_user_gets == []


def test_add_watcher_does_not_look_up_anyone_for_a_sys_id(sn_instance, ticket):
    """A sys_id needs no lookup: it is compared against the stored list directly.

    An unrecognised *sys_id* is therefore already unambiguous, so spending requests to
    resolve the list would buy nothing.
    """
    fake = _FakeWatchListSession([_WATCHER_A], emails={_WATCHER_A: "first.watcher@example.com"})
    sn_instance.session = fake

    with pytest.raises(RuntimeError, match="does not recognise"):
        sn_instance.add_watcher(ticket, "c" * 31 + "3")

    assert fake.sys_user_gets == []


def test_add_watcher_raises_if_an_existing_watcher_was_lost(sn_instance, ticket):
    """A write that silently drops someone is caught by the re-read, not assumed away."""
    fake = _LosesExistingWatchersSession([_WATCHER_A])
    sn_instance.session = fake

    with pytest.raises(RuntimeError, match=_WATCHER_A):
        sn_instance.add_watcher(ticket, _WATCHER_B)


def test_add_watcher_raises_on_http_error(sn_instance, ticket):
    """A failed write is not swallowed."""
    fake = _FakeWatchListSession([])
    fake.patch_error = _requests.HTTPError("500")
    sn_instance.session = fake

    with pytest.raises(_requests.HTTPError):
        sn_instance.add_watcher(ticket, _WATCHER_B)


def test_remove_watcher_removes_only_the_named_watcher(sn_instance, ticket):
    """Removal is the same read-modify-write, and must not take anyone else with it."""
    fake = _FakeWatchListSession([_WATCHER_A, _WATCHER_B])
    sn_instance.session = fake

    result = sn_instance.remove_watcher(ticket, _WATCHER_B)

    assert fake.value == _WATCHER_A
    assert [w["value"] for w in result] == [_WATCHER_A]


def test_remove_watcher_is_a_no_op_when_not_watching(sn_instance, ticket):
    """Removing someone who is not on the list writes nothing and raises nothing.

    The integration test calls this unconditionally to establish its precondition, so a
    no-op on an absent watcher is required behaviour, not merely tolerated.
    """
    fake = _FakeWatchListSession([_WATCHER_A])
    sn_instance.session = fake

    result = sn_instance.remove_watcher(ticket, _WATCHER_B)

    assert fake.patches == []
    assert [w["value"] for w in result] == [_WATCHER_A]


def test_remove_watcher_empties_the_list_when_removing_the_last_watcher(sn_instance, ticket):
    """Clearing the final watcher writes an empty string, and is not mistaken for a failure."""
    fake = _FakeWatchListSession([_WATCHER_A])
    sn_instance.session = fake

    assert sn_instance.remove_watcher(ticket, _WATCHER_A) == []
    assert fake.value == ""


def test_add_watcher_is_not_gated_by_the_comment_toggle(sn_instance, ticket):
    """Adding a watcher sends no mail, so the customer-visible-comment gate does not apply.

    Asserted explicitly, and with the gate shut, so that someone later tempted to tidy up by
    putting every outward-facing write behind one flag has to change a test that says why.
    """
    fake = _FakeWatchListSession([])
    sn_instance.session = fake

    with patch.object(servicenow, "ALLOW_COMMENTS_ON_SN_TICKETS", False):
        sn_instance.add_watcher(ticket, _WATCHER_B)

    assert fake.value == _WATCHER_B


## ── notify_with_comment ─────────────────────────────────────────────────────

## The helper exists for one reason: the two writes it makes are order-dependent and the
## ordering is not self-evident from either method's name. Every test below is about the
## sequence or about what happens when one half fails, rather than about the writes
## themselves, which the sections above already cover.


def _watch_list_patches(fake: _FakeWatchListSession) -> list[dict]:
    return [p for p in fake.patches if "watch_list" in p]


def _comment_patches(fake: _FakeWatchListSession) -> list[dict]:
    return [p for p in fake.patches if "comments" in p]


def test_notify_with_comment_adds_the_watcher_before_posting(sn_instance, ticket):
    """The ordering constraint, asserted directly.

    ServiceNow notifies the watch list as it stands *when the comment is posted*. A watcher
    added afterwards is notified of nothing, and nothing about the resulting ticket looks
    wrong — the watcher is there, the comment is there, and no mail was ever sent. That is
    unfalsifiable after the fact, so it is pinned here.
    """
    fake = _FakeWatchListSession([])
    sn_instance.session = fake

    with patch.object(servicenow, "ALLOW_COMMENTS_ON_SN_TICKETS", True):
        sn_instance.notify_with_comment(ticket, "Your request is in progress.", "t", notify=_WATCHER_B)

    ## Each PATCH reduced to the field it wrote, in the order the calls were made. The
    ## values are dropped deliberately: what matters here is which write came first.
    assert [list(p) for p in fake.patches] == [["watch_list"], ["comments"]]
    assert fake.value == _WATCHER_B


def test_notify_with_comment_checks_the_gate_before_touching_the_watch_list(sn_instance, ticket):
    """A shut gate must leave the ticket completely unmodified.

    `add_watcher` is deliberately not gated, so the naive ordering — add, then comment —
    mutates the watch list and *then* discovers it is not allowed to comment. The ticket is
    left with a watcher nobody asked for, who is then mailed the next time a human comments
    on it. Checking the gate first is what makes the helper abort cleanly.
    """
    fake = _FakeWatchListSession([_WATCHER_A])
    sn_instance.session = fake

    with (
        patch.object(servicenow, "ALLOW_COMMENTS_ON_SN_TICKETS", False),
        pytest.raises(RuntimeError, match="ALLOW_COMMENTS_ON_SN_TICKETS"),
    ):
        sn_instance.notify_with_comment(ticket, "Your request is in progress.", "t", notify=_WATCHER_B)

    assert fake.patches == []
    assert fake.value == _WATCHER_A


def test_notify_with_comment_does_not_post_if_the_watcher_cannot_be_added(sn_instance, ticket):
    """Failing to add the watcher must stop the comment, not merely be logged.

    The comment is the irreversible half: a journal entry cannot be withdrawn. If the point
    of the comment was to notify someone and that someone is not on the list, posting
    anyway produces a permanent, customer-visible message that quietly did not do its job.
    """
    fake = _FakeWatchListSession([_WATCHER_A])
    sn_instance.session = fake

    with (
        patch.object(servicenow, "ALLOW_COMMENTS_ON_SN_TICKETS", True),
        pytest.raises(RuntimeError, match="nobody@example.com"),
    ):
        sn_instance.notify_with_comment(ticket, "Your request is in progress.", "t", notify="nobody@example.com")

    assert _comment_patches(fake) == []
    assert fake.value == _WATCHER_A


def test_notify_with_comment_posts_with_no_watcher_when_none_is_named(sn_instance, ticket):
    """`notify=None` is a plain comment: the requester is notified, nobody is added."""
    fake = _FakeWatchListSession([_WATCHER_A])
    sn_instance.session = fake

    with patch.object(servicenow, "ALLOW_COMMENTS_ON_SN_TICKETS", True):
        sn_instance.notify_with_comment(ticket, "Your request is in progress.", "t")

    assert _watch_list_patches(fake) == []
    assert len(_comment_patches(fake)) == 1
    assert fake.value == _WATCHER_A


def test_notify_with_comment_accepts_several_watchers(sn_instance, ticket):
    """All named watchers are on the list before the single comment goes out."""
    fake = _FakeWatchListSession([], resolves={_WATCHER_B_EMAIL: _WATCHER_B})
    sn_instance.session = fake

    with patch.object(servicenow, "ALLOW_COMMENTS_ON_SN_TICKETS", True):
        sn_instance.notify_with_comment(
            ticket, "Your request is in progress.", "t", notify=[_WATCHER_A, _WATCHER_B_EMAIL]
        )

    assert fake.value.split(",") == [_WATCHER_A, _WATCHER_B]
    assert len(_comment_patches(fake)) == 1
    ## The comment is last: both watchers were in place before anyone was mailed.
    assert "comments" in fake.patches[-1]


def test_notify_with_comment_proceeds_when_the_watcher_is_already_watching(sn_instance, ticket):
    """Someone already on the list is not an error — the comment still goes out.

    `add_watcher` short-circuits on a sys_id it can already see, writing nothing. The helper
    must read that as success, or a second notification to the same person would fail.
    """
    fake = _FakeWatchListSession([_WATCHER_B])
    sn_instance.session = fake

    with patch.object(servicenow, "ALLOW_COMMENTS_ON_SN_TICKETS", True):
        sn_instance.notify_with_comment(ticket, "Your request is in progress.", "t", notify=_WATCHER_B)

    assert _watch_list_patches(fake) == []
    assert len(_comment_patches(fake)) == 1


def test_notify_with_comment_carries_the_rcpond_prefix(sn_instance, ticket):
    """It routes through `post_comment`, so the comment is still recognisable as RCPond's.

    Guards against the helper growing its own PATCH and bypassing both the prefix and the
    gate that `post_comment` applies.
    """
    fake = _FakeWatchListSession([])
    sn_instance.session = fake

    with patch.object(servicenow, "ALLOW_COMMENTS_ON_SN_TICKETS", True):
        sn_instance.notify_with_comment(ticket, "Your request is in progress.", "github_onboarding")

    posted = _comment_patches(fake)[0]["comments"]
    assert "github_onboarding" in posted
    assert posted.endswith("Your request is in progress.")


## ── is_rcpond_processed / is_rcpond_most_recent_process ─────────────────────


def _make_ticket(work_notes: str = "", comments: str = "") -> ComputeAllocationRequestTicket:
    """Minimal ComputeAllocationRequestTicket with controllable note strings; all other fields are empty."""
    return ComputeAllocationRequestTicket(
        sys_id="abc",
        number="RES0001000",
        opened_at="",
        requested_for="",
        u_category="",
        u_sub_category="",
        short_description="",
        state="",
        assigned_to="",
        work_notes=work_notes,
        comments=comments,
        project_title="",
        research_area_programme="",
        if_other_please_specify="",
        pi_supervisor_name="",
        pi_supervisor_email="",
        which_service="",
        subscription_type="",
        which_finance_code="",
        pmu_contact_email="",
        credits_requested="",
        which_facility="",
        if_other_please_specify_facility="",
        cpu_hours_required="",
        gpu_hours_required="",
        new_or_existing_allocation="",
        azure_subscription_id_or_hpc_group_project_id="",
        start_date="",
        end_date="",
        data_sensitivity="",
        platform_justification="",
        research_justification="",
        computational_requirements="",
        users_who_require_access_names_and_emails="",
        cost_compute_time_breakdown="",
    )


def _note(ts: str, user: str, content: str, note_type: str = "Work notes") -> str:
    return f"{ts} - {user} ({note_type})\n{content}"


## Simulate a note posted by an old version (pre-tool-name format, old version string).
_RCPOND_OLD = _note(
    "01/01/2026 09:00:00", "RCPond", "[code]<b>RCPond v0.0.0 generated response:</b>[/code]\n----\nOld response"
)
_RCPOND_CURRENT = _note("01/01/2026 10:00:00", "RCPond", servicenow._note_prefix("post_freeform_note") + "Response")
_HUMAN_NOTE = _note("01/01/2026 11:00:00", "Alice", "A human work note")


def test_rcpond_note_detection_no_notes():
    ticket = _make_ticket()
    assert ticket.is_rcpond_processed() is False
    assert ticket.is_rcpond_most_recent_process() is False


def test_rcpond_note_detection_only_human_notes():
    ticket = _make_ticket(work_notes=_HUMAN_NOTE)
    assert ticket.is_rcpond_processed() is False
    assert ticket.is_rcpond_most_recent_process() is False


def test_rcpond_note_detection_current_version_only():
    ticket = _make_ticket(work_notes=_RCPOND_CURRENT)
    assert ticket.is_rcpond_processed() is True
    assert ticket.is_rcpond_most_recent_process() is True


def test_rcpond_note_detection_old_version_only():
    """Old-version note: processed=True, but current version was not the last poster."""
    ticket = _make_ticket(work_notes=_RCPOND_OLD)
    assert ticket.is_rcpond_processed() is True
    assert ticket.is_rcpond_most_recent_process() is False


def test_rcpond_note_detection_current_version_in_comments():
    """Current-version note posted as a comment is detected by both methods."""
    ticket = _make_ticket(comments=_RCPOND_CURRENT)
    assert ticket.is_rcpond_processed() is True
    assert ticket.is_rcpond_most_recent_process() is True


def test_rcpond_note_detection_human_note_is_most_recent():
    """Human note posted after RCPond: processed=True, but most-recent=False."""
    notes = "\n".join([_RCPOND_CURRENT, _HUMAN_NOTE])
    ticket = _make_ticket(work_notes=notes)
    assert ticket.is_rcpond_processed() is True
    assert ticket.is_rcpond_most_recent_process() is False


def test_rcpond_note_detection_current_version_after_old():
    """Current-version note posted after old-version note: both True."""
    notes = "\n".join([_RCPOND_OLD, _RCPOND_CURRENT])
    ticket = _make_ticket(work_notes=notes)
    assert ticket.is_rcpond_processed() is True
    assert ticket.is_rcpond_most_recent_process() is True


## ── _note_prefix / _RCPOND_NOTE_RE ──────────────────────────────────────────


def test_note_prefix_includes_tool_name():
    prefix = servicenow._note_prefix("post_freeform_note")
    assert "[post_freeform_note]" in prefix
    assert prefix.startswith("[code]<b>RCPond v")


def test_note_prefix_version_override():
    prefix = servicenow._note_prefix("post_freeform_note", version="1.2.3")
    assert "v1.2.3" in prefix
    assert "[post_freeform_note]" in prefix


def test_rcpond_note_re_matches_old_format_without_tool_name():
    """Legacy notes without [tool_name] still match _RCPOND_NOTE_RE."""
    old_prefix = "[code]<b>RCPond v0.0.0 generated response:</b>[/code]\n----\n"
    assert servicenow._RCPOND_NOTE_RE.match(old_prefix)


def test_rcpond_note_re_matches_new_format_with_tool_name():
    new_prefix = servicenow._note_prefix("post_freeform_note", version="0.0.0")
    assert servicenow._RCPOND_NOTE_RE.match(new_prefix)


## ── rcpond_most_recent_tool_name ─────────────────────────────────────────────


def test_rcpond_most_recent_tool_name_returns_none_for_no_notes():
    assert _make_ticket().rcpond_most_recent_tool_name() is None


def test_rcpond_most_recent_tool_name_returns_none_for_human_note():
    assert _make_ticket(work_notes=_HUMAN_NOTE).rcpond_most_recent_tool_name() is None


def test_rcpond_most_recent_tool_name_returns_none_for_legacy_format():
    """Old-format notes (no [tool_name]) return None."""
    assert _make_ticket(work_notes=_RCPOND_OLD).rcpond_most_recent_tool_name() is None


def test_rcpond_most_recent_tool_name_returns_tool_name():
    ## _RCPOND_CURRENT uses _note_prefix("post_freeform_note")
    assert _make_ticket(work_notes=_RCPOND_CURRENT).rcpond_most_recent_tool_name() == "post_freeform_note"


def test_rcpond_most_recent_tool_name_combine_audit():
    combine_note = _note("01/01/2026 10:00:00", "RCPond", servicenow._note_prefix("combine_ticket_history") + "Audit")
    assert _make_ticket(work_notes=combine_note).rcpond_most_recent_tool_name() == "combine_ticket_history"


## ── note-classification counts (analytics) ──────────────────────────────────
## A System-authored note (e.g. the auto-close comment) is automated, not manual.
_SYSTEM_NOTE = _note(
    "01/01/2026 12:00:00",
    "System",
    "This ticket was automatically closed by the system.",
    note_type="Additional comments",
)
_EARLY_HUMAN = _note("01/01/2026 08:00:00", "Alice", "Initial human note")


@pytest.mark.parametrize(
    ("work_notes", "comments", "expected_rcpond", "expected_manual"),
    [
        ("", "", 0, 0),
        ("\n".join([_RCPOND_OLD, _RCPOND_CURRENT]), "", 2, 0),
        ("\n".join([_RCPOND_CURRENT, _HUMAN_NOTE]), "", 1, 1),
        (_RCPOND_CURRENT, _SYSTEM_NOTE, 1, 0),
    ],
    ids=["empty", "two_rcpond_versions", "rcpond_and_human", "rcpond_and_system_comment"],
)
def test_note_counts(work_notes, comments, expected_rcpond, expected_manual):
    ticket = _make_ticket(work_notes=work_notes, comments=comments)
    assert ticket.rcpond_note_count() == expected_rcpond
    assert ticket.manual_note_count() == expected_manual


@pytest.mark.parametrize(
    ("work_notes", "comments", "expected"),
    [
        (_HUMAN_NOTE, "", False),
        (_RCPOND_CURRENT, "", False),
        ("\n".join([_RCPOND_CURRENT, _HUMAN_NOTE]), "", True),
        ("\n".join([_EARLY_HUMAN, _RCPOND_CURRENT]), "", False),
        (_RCPOND_CURRENT, _SYSTEM_NOTE, False),
    ],
    ids=["no_rcpond", "rcpond_only", "human_after_rcpond", "human_before_rcpond", "system_after_rcpond"],
)
def test_has_subsequent_manual_interaction(work_notes, comments, expected):
    ticket = _make_ticket(work_notes=work_notes, comments=comments)
    assert ticket.has_subsequent_manual_interaction() is expected


## ── note/resolution timestamps (analytics, Stage 2) ─────────────────────────


@pytest.mark.parametrize(
    ("opened_at", "expected"),
    [
        ("01/01/2026 09:00:00", datetime(2026, 1, 1, 9, 0, 0)),
        ("", None),
        ("not a date", None),
    ],
    ids=["valid", "empty", "malformed"],
)
def test_opened_datetime(opened_at, expected):
    ticket = dataclasses.replace(_make_ticket(), opened_at=opened_at)
    assert ticket.opened_datetime() == expected


def test_first_note_datetimes_pick_earliest_of_each_kind():
    ticket = _make_ticket(work_notes="\n".join([_EARLY_HUMAN, _RCPOND_OLD, _RCPOND_CURRENT, _HUMAN_NOTE]))
    ## earliest RCPond note is the old-version one at 09:00; earliest manual is 08:00
    assert ticket.first_rcpond_note_datetime() == datetime(2026, 1, 1, 9, 0, 0)
    assert ticket.first_manual_note_datetime() == datetime(2026, 1, 1, 8, 0, 0)


def test_first_note_datetimes_none_when_absent():
    assert _make_ticket(work_notes=_HUMAN_NOTE).first_rcpond_note_datetime() is None
    assert _make_ticket(work_notes=_RCPOND_CURRENT).first_manual_note_datetime() is None


@pytest.mark.parametrize("state", ["Closed", "Resolved", "Cancelled"])
def test_is_closed_true_for_terminal_states(state):
    assert dataclasses.replace(_make_ticket(), state=state).is_closed() is True


@pytest.mark.parametrize("state", ["New", "In Progress", "On Hold"])
def test_is_closed_false_for_active_states(state):
    assert dataclasses.replace(_make_ticket(), state=state).is_closed() is False


def test_resolution_datetime_none_when_open():
    ticket = dataclasses.replace(_make_ticket(work_notes=_RCPOND_CURRENT), state="New")
    assert ticket.resolution_datetime() is None


def test_resolution_datetime_uses_final_note_for_closed():
    ## Final note is the System auto-close comment at 12:00.
    ticket = dataclasses.replace(_make_ticket(work_notes=_RCPOND_CURRENT, comments=_SYSTEM_NOTE), state="Closed")
    assert ticket.resolution_datetime() == datetime(2026, 1, 1, 12, 0, 0)


def test_resolution_datetime_falls_back_to_opened_at_when_no_notes():
    ticket = dataclasses.replace(_make_ticket(), state="Cancelled", opened_at="01/01/2026 09:00:00")
    assert ticket.resolution_datetime() == datetime(2026, 1, 1, 9, 0, 0)


## ── get_tickets filtering ───────────────────────────────────────────────────


def _raw_ticket(
    sys_id: str = "abc",
    number: str = "RES0001000",
    state: str = "New",
    assigned_to: str = "",
    work_notes: str = "",
    comments: str = "",
) -> dict:
    """Ticket dict in the ServiceNow API response format (plain strings for display_value fields)."""
    return {
        "sys_id": sys_id,
        "number": number,
        "opened_at": "01/01/2026 09:00:00",
        "requested_for": "Test User",
        "u_category": "HPC",
        "u_sub_category": "New",
        "short_description": "Request access to HPC and cloud computing facilities",
        "state": state,
        "assigned_to": assigned_to,
        "work_notes": work_notes,
        "comments": comments,
    }


def _setup_session(sn_instance, raw_tickets: list[dict]) -> None:
    sn_instance.session.get.return_value.json.return_value = {"result": raw_tickets}
    sn_instance.session.get.return_value.raise_for_status = MagicMock()


## OAuth/bot behaviour across TicketStateFilter values.

_COMMON_RAW_TICKETS = [
    _raw_ticket(number="unassigned_new", state="New", assigned_to=""),
    _raw_ticket(number="current_user", assigned_to="Current OAuth User"),
    _raw_ticket(number="other_user", assigned_to="A.N.Other User"),
    _raw_ticket(number="rcpond_latest_comment", work_notes=_RCPOND_CURRENT),
    _raw_ticket(number="rcpond_early_comment", work_notes=_RCPOND_OLD),
    _raw_ticket(number="human_note", work_notes=_HUMAN_NOTE),
    _raw_ticket(number="unassigned_in_progress", state="In Progress", assigned_to=""),
    _raw_ticket(number="closed", state="Closed"),
    _raw_ticket(number="resolved", state="Resolved"),
    _raw_ticket(number="cancelled", state="Cancelled"),
]


## Filtering keys on whether a human is behind the session, NOT on whether OAuth is in
## use. Client Credentials is OAuth *and* a bot, so it must produce byte-for-byte the
## same sets as static token auth — these rows are the regression guard for that.
_INTERACTIVE_ALL_OPEN = {
    "unassigned_new",
    "current_user",
    "other_user",
    "rcpond_latest_comment",
    "rcpond_early_comment",
    "human_note",
    "unassigned_in_progress",
}
_INTERACTIVE_USER_FOCUS = {
    "unassigned_new",
    "current_user",
    "rcpond_latest_comment",
    "rcpond_early_comment",
    "human_note",
    "unassigned_in_progress",
}
_BOT_ALL_OPEN = {"unassigned_new", "current_user", "other_user", "human_note", "unassigned_in_progress"}
_BOT_USER_FOCUS = {"unassigned_new", "human_note", "unassigned_in_progress"}


@pytest.mark.parametrize(
    ("auth_mode", "state", "expected"),
    [
        (AuthMode.oauth_user, TicketStateFilter.all_open, _INTERACTIVE_ALL_OPEN),
        (AuthMode.oauth_user, TicketStateFilter.user_focus, _INTERACTIVE_USER_FOCUS),
        (AuthMode.token, TicketStateFilter.all_open, _BOT_ALL_OPEN),
        (AuthMode.token, TicketStateFilter.user_focus, _BOT_USER_FOCUS),
        ## Same expectations as static token, deliberately:
        (AuthMode.oauth_client_credentials, TicketStateFilter.all_open, _BOT_ALL_OPEN),
        (AuthMode.oauth_client_credentials, TicketStateFilter.user_focus, _BOT_USER_FOCUS),
    ],
    ids=[
        "interactive_all_open",
        "interactive_user_focus",
        "static_token_all_open",
        "static_token_user_focus",
        "client_credentials_all_open_matches_bot",
        "client_credentials_user_focus_matches_bot",
    ],
)
def test_get_tickets_state_combinations(auth_mode, state, expected):
    sn = _make_sn(auth_mode)
    _setup_session(sn, _COMMON_RAW_TICKETS)

    ## The interactive path resolves a display name to filter on; the bot paths must not.
    ## Making that call explode for bots turns "routed through the wrong branch" into a
    ## failure, rather than something the expected-set comparison might mask.
    if auth_mode is AuthMode.oauth_user:
        stub = patch.object(sn, "_current_user_display_name", return_value="Current OAuth User")
    else:
        stub = patch.object(sn, "_current_user_display_name", side_effect=AssertionError("bot took the user path"))

    with stub:
        tickets = sn.get_tickets(state=state)

    assert {t.number for t in tickets} == expected


## ── Queries derived from MATCH_CRITERIA ─────────────────────────────────────
##
## Two problems solved by one builder. The default query used to be a hand-written
## duplicate of the default type's MATCH_CRITERIA, free to drift from it; and a command
## that spans types (analytics) fell back to that single-type default, silently narrowing
## its report to one type.


def test_default_ticket_type_query_matches_the_default_types_criteria():
    """Derived, not duplicated: a reworded short_description cannot leave the two stale."""
    criteria = servicenow._TICKET_TYPES[servicenow.DEFAULT_TICKET_TYPE].MATCH_CRITERIA

    query = servicenow.default_ticket_type_query()

    for field, value in criteria.items():
        assert f"{field}={value}" in query


def test_all_registered_types_query_covers_every_registered_type():
    query = servicenow.all_registered_types_query()

    for cls in servicenow._TICKET_TYPES.values():
        for field, value in cls.MATCH_CRITERIA.items():
            assert f"{field}={value}" in query


def test_all_registered_types_query_joins_alternatives_with_or():
    query = servicenow.all_registered_types_query()

    assert query.count("^OR") == len(servicenow._TICKET_TYPES) - 1


def test_all_registered_types_query_rejects_multi_criteria_types():
    """ServiceNow's ^ and ^OR have no grouping, so ANDed criteria cannot be safely ORed.

    No registered type has more than one criterion today. Failing loudly beats emitting a
    query whose precedence quietly differs from what MATCH_CRITERIA means.
    """

    class _TwoCriteria(Ticket):
        MATCH_CRITERIA = MappingProxyType({"short_description": "A", "u_category": "B"})

    with (
        patch.dict(servicenow._TICKET_TYPES, {"two_criteria": _TwoCriteria}),
        pytest.raises(ValueError, match="two_criteria"),
    ):
        servicenow.all_registered_types_query()


def test_get_tickets_uses_an_explicit_query_when_given():
    """The override is what lets a cross-type command escape the single-type default."""
    sn = _make_sn()
    _setup_session(sn, [_raw_ticket(number="ok")])

    sn.get_tickets(state=TicketStateFilter.all_including_closed, query="short_description=A^ORshort_description=B")

    assert sn.session.get.call_args.kwargs["params"]["sysparm_query"] == "short_description=A^ORshort_description=B"


def test_get_tickets_uses_the_configured_query_by_default():
    sn = _make_sn()
    _setup_session(sn, [_raw_ticket(number="ok")])

    sn.get_tickets(state=TicketStateFilter.all_including_closed)

    assert sn.session.get.call_args.kwargs["params"]["sysparm_query"] == _TEST_QUERY


## ── MATCH_CRITERIA guard ────────────────────────────────────────────────────
##
## --ticket-type now defaults rather than being required, so a user working a different
## ticket type would otherwise get compute_allocation_request rules applied silently.
## Each fetched ticket is therefore checked against the resolved type's MATCH_CRITERIA.

_FOREIGN_TYPE_TICKET = {**_raw_ticket(number="foreign_type"), "short_description": "Request software installation"}
_UNCLASSIFIABLE_TICKET = {**_raw_ticket(number="unknown_type"), "short_description": "Something nobody registered"}


def test_get_tickets_rejects_a_ticket_of_another_type():
    """A ticket the query returned but the expected type does not match aborts the run."""
    sn = _make_sn(ticket_type="compute_allocation_request")
    _setup_session(sn, [_raw_ticket(number="ok"), _FOREIGN_TYPE_TICKET])

    with pytest.raises(ValueError, match="foreign_type"):
        sn.get_tickets(state=TicketStateFilter.all_open)


def test_get_tickets_rejects_an_unclassifiable_ticket():
    """A ticket matching no registered type is a config or query error, not something to skip.

    Skipping would silently under-process a batch — the failure mode hardest to notice.
    """
    sn = _make_sn(ticket_type="compute_allocation_request")
    _setup_session(sn, [_raw_ticket(number="ok"), _UNCLASSIFIABLE_TICKET])

    with pytest.raises(ValueError, match="unknown_type"):
        sn.get_tickets(state=TicketStateFilter.all_open)


def test_get_tickets_error_names_the_expected_type():
    """The message must say what was expected, or the user cannot tell which flag to fix."""
    sn = _make_sn(ticket_type="compute_allocation_request")
    _setup_session(sn, [_FOREIGN_TYPE_TICKET])

    with pytest.raises(ValueError, match="compute_allocation_request"):
        sn.get_tickets(state=TicketStateFilter.all_open)


def test_get_tickets_accepts_tickets_of_the_expected_type():
    sn = _make_sn(ticket_type="compute_allocation_request")
    _setup_session(sn, _COMMON_RAW_TICKETS)

    tickets = sn.get_tickets(state=TicketStateFilter.all_including_closed)

    assert len(tickets) == len(_COMMON_RAW_TICKETS)


def test_get_tickets_skips_the_check_without_an_expected_type():
    """Group C commands resolve type per ticket, so a mixed result set is legitimate there."""
    sn = _make_sn(ticket_type=None)
    _setup_session(sn, [_raw_ticket(number="ok"), _FOREIGN_TYPE_TICKET, _UNCLASSIFIABLE_TICKET])

    tickets = sn.get_tickets(state=TicketStateFilter.all_including_closed)

    assert {t.number for t in tickets} == {"ok", "foreign_type", "unknown_type"}


def test_get_tickets_all_including_closed_returns_everything(sn_instance):
    """TicketStateFilter.all_including_closed bypasses all filters: returns every ticket regardless of state or assignment."""

    assert sn_instance._auth_mode is AuthMode.token

    _setup_session(sn_instance, _COMMON_RAW_TICKETS)
    tickets = sn_instance.get_tickets(state=TicketStateFilter.all_including_closed)

    assert {t.number for t in tickets} == {
        "unassigned_new",
        "current_user",
        "other_user",
        "rcpond_latest_comment",
        "rcpond_early_comment",
        "human_note",
        "unassigned_in_progress",
        "closed",
        "resolved",
        "cancelled",
    }


## ── get_full_ticket dispatch ────────────────────────────────────────────────

_BASE_FIELD_NAMES = {f.name for f in dataclasses.fields(Ticket)}
_CART_EXTRA_FIELDS = {f.name for f in dataclasses.fields(ComputeAllocationRequestTicket)} - _BASE_FIELD_NAMES


def test_get_full_ticket_dispatches_to_correct_class(sn_instance, ticket):
    """A ticket matching ComputeAllocationRequestTicket.MATCH_CRITERIA is returned as that type,
    with base fields preserved and extra fields populated from the API response."""
    api_fields = {f"variables.{f}": "" for f in _CART_EXTRA_FIELDS}
    api_fields["variables.project_title"] = "My Research Project"
    sn_instance.session.get.return_value.json.return_value = {"result": api_fields}
    sn_instance.session.get.return_value.raise_for_status = MagicMock()

    result = sn_instance.get_full_ticket(ticket)

    assert isinstance(result, ComputeAllocationRequestTicket)
    assert result.number == ticket.number  # Assert the value was passed from the Base Ticket
    assert result.short_description == ticket.short_description  # Assert the value was passed from the Base Ticket
    assert result.project_title == "My Research Project"  # Assert the value was passed from the (mocked) API call


def test_get_full_ticket_raises_for_unknown_type(sn_instance, ticket):
    """A ticket matching no MATCH_CRITERIA raises ValueError naming the criteria values and known type keys."""
    unknown = dataclasses.replace(ticket, short_description="Unknown ticket type")

    with pytest.raises(ValueError) as excinfo:  # noqa: PT011 - the value is tested below
        sn_instance.get_full_ticket(unknown)

    assert "Unknown ticket type" in str(excinfo.value)  # Value is from the 'short_description' in the ticket
    assert "compute_allocation_request" in str(excinfo.value)  # Known type keys are listed in the message


## ── ticket_type_key resolver ─────────────────────────────────────────────────


def test_ticket_type_key_matches_registered_type(ticket):
    """A base ticket matching ComputeAllocationRequestTicket.MATCH_CRITERIA resolves to its registry key."""
    assert servicenow.ticket_type_key(ticket) == "compute_allocation_request"


def test_ticket_type_key_returns_none_for_unknown_type(ticket):
    """A ticket matching no registered MATCH_CRITERIA resolves to None (no exception, no message)."""
    unknown = dataclasses.replace(ticket, short_description="Unknown ticket type")
    assert servicenow.ticket_type_key(unknown) is None


## ── _current_user_sys_id / _current_user_display_name ──────────────────────


@pytest.mark.integration()
def test_client_credentials_identity_resolution(dev_instance_sn):
    """Diagnostic: what identity does a Client Credentials token resolve to on our instance?

    Answers open question §7 of planning/oauth-client-credentials.md.

    Result (dev instance, 2026-09-16)::

        Client Credentials identity claims: {
            'sub': 'b04b7606fbbd3e100b8cf46daeefdccb',
            'name': 'Research API User',
            'user_name': 'research_cmd_user',
        }

    So ``gs.getUserID()`` does resolve to the service account, as ServiceNow documents —
    and it is the same 'Research API User' that already authors RCPond's work notes.

    Identity resolution is therefore **not** the reason ``assign_to_me()`` is blocked for
    this mode. It is blocked because assigning tickets to the bot is not believed to be a
    useful ServiceNow workflow, a decision pending review with users. Do not unblock on
    the strength of this result alone.

    Re-run with a Client Credentials config against the dev instance::

        RCPOND_SERVICENOW_AUTH_MODE=oauth_client_credentials uv run pytest -m integration \\
            tests/test_servicenow.py::test_client_credentials_identity_resolution -s
    """
    if dev_instance_sn._auth_mode is not AuthMode.oauth_client_credentials:
        pytest.skip("Requires RCPOND_SERVICENOW_AUTH_MODE=oauth_client_credentials")

    ## This grant issues no id_token, so identity must come from the sys_user fallback
    assert dev_instance_sn._id_token is None, "Unexpected id_token under Client Credentials"

    try:
        claims = dev_instance_sn._fetch_current_user_claims()
    except RuntimeError as exc:
        pytest.fail(f"Client Credentials token did not resolve to any ServiceNow user: {exc}")

    print(f"\nClient Credentials identity claims: {claims}")
    print("  → Expected the service account ('Research API User'); see this test's docstring.")

    assert claims.get("sub"), "gs.getUserID() resolved no sys_id for this token"


@pytest.mark.integration()
def test_apim_userinfo_and_sys_user_me(dev_instance_sn):
    """Diagnostic: APIM userinfo (404), sys_user/me (404 — 'me' not a valid sys_id), plain sys_user (404 through APIM).
    Direct sys_user/me also 404; direct sys_user without filter returns ALL users (3 MB — not useful).
    None of these identify the current user."""
    if not dev_instance_sn._is_oauth:
        pytest.skip("Requires OAuth authentication")
    base = dev_instance_sn._base_api_url.removesuffix("/table")  # .../api/now

    for label, url in [
        ("APIM userinfo", f"{base}/v1/userinfo"),
        ("APIM sys_user/me", f"{dev_instance_sn._base_api_url}/sys_user/me"),
        ("APIM sys_user", f"{dev_instance_sn._base_api_url}/sys_user"),
        ("direct sys_user/me", f"{dev_instance_sn._web_base_url}/api/now/table/sys_user/me"),
        ("direct sys_user", f"{dev_instance_sn._web_base_url}/api/now/table/sys_user"),
    ]:
        resp = dev_instance_sn.session.get(url)
        print(f"\n{label}  →  HTTP {resp.status_code}")
        try:
            print(f"  body: {resp.json()}")
        except Exception:
            print(f"  body (raw): {resp.text[:200]}")


@pytest.mark.integration()
def test_apim_response_headers(dev_instance_sn):
    """Diagnostic: response headers contain X-Is-Logged-In: true but no user sys_id or name.
    APIM does not inject user-identity headers."""
    if not dev_instance_sn._is_oauth:
        pytest.skip("Requires OAuth authentication")
    resp = dev_instance_sn.session.get(
        f"{dev_instance_sn._base_api_url}/{dev_instance_sn._TABLE}",
        params={"sysparm_limit": "1"},
    )
    print("\nResponse headers:")
    for k, v in sorted(resp.headers.items()):
        print(f"  {k}: {v}")


@pytest.mark.integration()
def test_sys_user_lookup_via_apim(dev_instance_sn):
    """Diagnostic: sys_user/{sys_id} IS accessible through the gateway and returns full user info.
    The problem is obtaining the current user's own sys_id — not solved by this endpoint alone."""
    if not dev_instance_sn._is_oauth:
        pytest.skip("Requires OAuth authentication")

    ## Get a known sys_id from an assigned ticket's assignee field
    all_tickets = dev_instance_sn.get_tickets(TicketStateFilter.all_open)
    assigned = [t for t in all_tickets if t.assigned_to]
    if not assigned:
        pytest.skip("No assigned tickets available to extract a sys_id from")

    assignee = dev_instance_sn.get_assignee(assigned[0])
    sys_id = assignee["value"]
    print(f"\nUsing assignee sys_id: {sys_id!r}  (display_value: {assignee['display_value']!r})")

    resp = dev_instance_sn.session.get(
        f"{dev_instance_sn._base_api_url}/sys_user/{sys_id}",
        params={"sysparm_fields": "name,sys_id,user_name,email", "sysparm_display_value": "true"},
    )
    print(f"GET sys_user/{sys_id}  →  HTTP {resp.status_code}")
    try:
        print(f"  body: {resp.json()}")
    except Exception:
        print(f"  body (raw): {resp.text[:300]}")


@pytest.mark.integration()
def test_token_introspection(dev_instance_sn, dev_instance_config):
    """Diagnostic: POST /oauth_introspect.do returns HTTP 200 HTML login page for all auth variants.
    The endpoint is not configured as a REST API on this ServiceNow instance."""
    if not dev_instance_sn._is_oauth:
        pytest.skip("Requires OAuth authentication")
    token = dev_instance_sn.session.headers.get("Authorization", "").removeprefix("Bearer ")
    base_url = dev_instance_sn._web_base_url
    client_id = dev_instance_config.servicenow_client_id
    client_secret = dev_instance_config.servicenow_client_secret

    def _post(label: str, **kwargs) -> None:
        resp = _requests.post(f"{base_url}/oauth_introspect.do", **kwargs)
        print(f"\n{label}  →  HTTP {resp.status_code}")
        try:
            print(f"  body: {resp.json()}")
        except Exception:
            print(f"  body (raw): {resp.text[:300]}")

    ## Variation 1: Basic Auth + form body
    b64 = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    _post(
        "Basic Auth",
        headers={
            "Authorization": f"Basic {b64}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        data={"token": token},
    )
    ## Variation 2: client credentials in form body only
    _post(
        "Form body creds",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        data={"token": token, "client_id": client_id, "client_secret": client_secret},
    )
    ## Variation 3: Bearer token, no client creds
    _post(
        "Bearer only",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        data={"token": token},
    )


@pytest.mark.integration()
def test_current_user_sys_id(dev_instance_sn):
    """_current_user_sys_id returns a 32-char hex sys_id for the authenticated OAuth user."""
    if not dev_instance_sn._is_oauth:
        pytest.skip("Requires OAuth authentication")
    sys_id = dev_instance_sn._current_user_sys_id()
    assert sys_id, f"Got empty sys_id: {sys_id!r}"
    assert len(sys_id) == 32, f"Unexpected sys_id format (expected 32 hex chars): {sys_id!r}"
    assert sys_id.isalnum(), f"Unexpected sys_id format (expected 32 hex chars): {sys_id!r}"


@pytest.mark.integration()
def test_current_user_display_name(dev_instance_sn):
    """_current_user_display_name returns a non-empty display name for the authenticated OAuth user."""
    if not dev_instance_sn._is_oauth:
        pytest.skip("Requires OAuth authentication")
    name = dev_instance_sn._current_user_display_name()
    assert name is not None, "Got None — user identity could not be established (check OIDC scope and token cache)"
    assert name, f"Got empty display name: {name!r}"


@pytest.mark.integration()
def test_post_note(dev_instance_sn):
    tickets = dev_instance_sn.get_tickets()

    # get first alphanumeric ticket number
    first_num = min([t.number for t in tickets])
    my_tkt = [t for t in tickets if t.number == first_num].pop()
    print(my_tkt)
    print()

    before_work_note_count = len(dev_instance_sn.get_work_notes(my_tkt))

    dev_instance_sn.post_note(my_tkt, "Test Work note A", tool_name="post_freeform_note")
    dev_instance_sn.post_note(my_tkt, "Test Work note B", tool_name="post_freeform_note")

    after_work_note_count = len(dev_instance_sn.get_work_notes(my_tkt))

    assert after_work_note_count == before_work_note_count + 2


## Real identifiers for the watch-list integration test live outside the repo: they name a
## person who has agreed to be used for testing, which is personal data and does not belong
## in version control. Shape:
##     {"watcher_email": "someone@example.com",
##      "watcher_sys_id": "<their 32-character sys_user sys_id>"}
##
## Both are needed, and for different reasons. The *email* is what the test adds, so the run
## exercises ServiceNow's server-side resolution — the thing this feature depends on. The
## *sys_id* is what the test compares and cleans up with, because the stored list holds
## sys_ids and an email cannot be matched against them without a lookup the gateway does not
## expose (see planning/post-comments.md, Spike attempt 2).
_LOCAL_WATCHER_FIXTURE = Path(__file__).parent / "fixtures" / "local_watch_list.json"


@pytest.fixture()
def local_watcher() -> dict[str, str]:
    """A real watcher's email and sys_id from an uncommitted local fixture, or skip."""
    if not _LOCAL_WATCHER_FIXTURE.exists():
        pytest.skip(f"no local watcher fixture at {_LOCAL_WATCHER_FIXTURE}; see the comment above it")
    data = json.loads(_LOCAL_WATCHER_FIXTURE.read_text())
    missing = [k for k in ("watcher_email", "watcher_sys_id") if not data.get(k)]
    if missing:
        pytest.skip(f"local watcher fixture is missing: {', '.join(missing)}")
    return data


@pytest.mark.integration()
def test_add_watcher_appends_without_displacing_anyone(dev_instance_sn, local_watcher):
    """Against a real ticket: the watcher is genuinely added and nobody already there is lost.

    The mocked tests prove the method builds the right payload. Only this one proves that
    ServiceNow accepts it, that it resolves an email address to the right user, and that the
    read-modify-write survives a round trip.

    **The precondition is the point.** If the watcher were already on the list, nothing would
    be appended and every assertion here would hold vacuously — it would silently decay into
    a test of idempotency. That is not hypothetical: without the cleanup below, the first run
    would leave the watcher in place and every later run would be the degenerate one.

    Adding a watcher sends no mail by itself, and Dev has notifications disabled in any case.
    """
    tickets = dev_instance_sn.get_tickets()
    first_num = min([t.number for t in tickets])
    my_tkt = [t for t in tickets if t.number == first_num].pop()

    sys_id, email = local_watcher["watcher_sys_id"], local_watcher["watcher_email"]
    was_watching = sys_id in {w["value"] for w in dev_instance_sn.get_watchers(my_tkt)}

    ## Clear any leftover from an earlier run, so that the add below really is an addition.
    before = {w["value"] for w in dev_instance_sn.remove_watcher(my_tkt, sys_id)}
    assert sys_id not in before, "precondition failed: remove_watcher did not clear the watcher"

    try:
        after = {w["value"] for w in dev_instance_sn.add_watcher(my_tkt, email)}

        ## Added: the list strictly grew, by exactly this person.
        assert after - before == {sys_id}
        ## Resolved: the email became the sys_id we expected, not some other account.
        assert sys_id in after
        ## Displaced nobody: everyone present beforehand is still present.
        assert before <= after

        ## Idempotent against a real instance, not only against the fake. Deliberately by
        ## sys_id: a repeat add by *email* cannot be recognised as a no-op, because an
        ## already-watching user and an unrecognised address both leave the list unchanged
        ## and ServiceNow offers no way to tell them apart (see add_watcher's docstring).
        assert {w["value"] for w in dev_instance_sn.add_watcher(my_tkt, sys_id)} == after
    finally:
        ## Leave the ticket as found, so the next run starts from a clean precondition.
        dev_instance_sn.remove_watcher(my_tkt, sys_id)
        if was_watching:
            dev_instance_sn.add_watcher(my_tkt, sys_id)


@pytest.mark.integration()
@pytest.mark.usefixtures("_comments_enabled")
def test_post_comment(dev_instance_sn):
    """Comments append to `comments` and leave `work_notes` untouched.

    Journal fields cannot be reverted, so this appends permanently to a Dev ticket — the
    same precedent as ``test_post_note`` above. Comments are customer-visible, but email
    notifications are disabled on the Dev instance (see planning/post-comments.md).
    """
    tickets = dev_instance_sn.get_tickets()

    # get first alphanumeric ticket number
    first_num = min([t.number for t in tickets])
    my_tkt = [t for t in tickets if t.number == first_num].pop()

    before_comment_count = len(dev_instance_sn.get_comments(my_tkt))
    before_work_note_count = len(dev_instance_sn.get_work_notes(my_tkt))

    dev_instance_sn.post_comment(my_tkt, "Test comment A", tool_name="post_freeform_comment")
    dev_instance_sn.post_comment(my_tkt, "Test comment B", tool_name="post_freeform_comment")

    assert len(dev_instance_sn.get_comments(my_tkt)) == before_comment_count + 2
    ## The two journals are separate: writing one must not append to the other.
    assert len(dev_instance_sn.get_work_notes(my_tkt)) == before_work_note_count


@pytest.mark.integration()
def test_get_tickets(dev_instance_sn):
    unassigned_tickets = dev_instance_sn.get_tickets()
    all_tickets = dev_instance_sn.get_tickets(TicketStateFilter.all_open)

    assert len(all_tickets) >= len(unassigned_tickets)


@pytest.mark.integration()
def test_change_assignee(dev_instance_sn):
    # Attempt to select one assigned and on unassigned ticket
    unassigned_tickets = dev_instance_sn.get_tickets()
    all_tickets = dev_instance_sn.get_tickets(TicketStateFilter.all_open)

    unassigned_sys_ids = {t.sys_id for t in unassigned_tickets}
    assigned_tickets = [t for t in all_tickets if t.sys_id not in unassigned_sys_ids]

    # Check that this is at least one of each:
    assert unassigned_tickets, "No unassigned tickets available to test with"
    assert assigned_tickets, "No assigned tickets available to identify a valid user"

    unassigned_ticket = unassigned_tickets[0]
    # Get the assignee of the assigned ticket.
    ## We explicitly assume that this assignee is value, though it is not actually guaranteed by the ServiceNow API
    assignee_sys_id = dev_instance_sn.get_assignee(assigned_tickets[0])["value"]

    ## Assign the previously unassigned ticket
    dev_instance_sn.assign_to(unassigned_ticket, assignee_sys_id)

    ## Check that the number of assigned and unassigned tickets has changed as expected
    after_assignment = dev_instance_sn.get_tickets()
    assert len(after_assignment) == len(unassigned_tickets) - 1

    ## Reset: unassign the ticket
    dev_instance_sn.assign_to(unassigned_ticket, "")

    ## Check that the number of assigned and unassigned tickets has reverted as expected
    after_reset = dev_instance_sn.get_tickets()
    assert len(after_reset) == len(unassigned_tickets)


## ── find_related_tickets ─────────────────────────────────────────────────────

_EXTRA_FIELD_DEFAULTS = {f: "" for f in _CART_EXTRA_FIELDS}


def _make_full_ticket(**overrides) -> ComputeAllocationRequestTicket:
    """Build a ComputeAllocationRequestTicket with all fields defaulting to empty string."""
    defaults: dict = {
        "sys_id": "sys_default",
        "number": "RES9990000",
        "opened_at": "01/01/2026 09:00:00",
        "requested_for": "Test User",
        "u_category": "HPC",
        "u_sub_category": "New",
        "short_description": "Request access to HPC and cloud computing facilities",
        "state": "New",
        "assigned_to": "",
        "work_notes": "",
        "comments": "",
        **_EXTRA_FIELD_DEFAULTS,
    }
    defaults.update(overrides)
    return ComputeAllocationRequestTicket(**defaults)


def _base_ticket_for(full: ComputeAllocationRequestTicket) -> Ticket:
    """Strip a full ticket down to the base Ticket fields."""
    base_fields = {f.name for f in dataclasses.fields(Ticket)}
    return Ticket(**{f: getattr(full, f) for f in base_fields})


def _setup_find_related(sn_instance, candidates: list[ComputeAllocationRequestTicket]) -> None:
    """Mock get_tickets and get_full_ticket so find_related_tickets iterates over candidates."""
    sn_instance.get_tickets = MagicMock(return_value=[_base_ticket_for(c) for c in candidates])
    sn_instance.get_full_ticket = MagicMock(side_effect=candidates)


@pytest.mark.parametrize(
    ("field", "source_value", "match_value", "no_match_value", "heuristic_substr"),
    [
        ("which_finance_code", "TUR-2023-001", "TUR-2023-001", "TUR-9999-000", "finance_code:TUR-2023-001"),
        ("pi_supervisor_email", "pi@example.com", "pi@example.com", "other@example.com", "pi_email:pi@example.com"),
        (
            "project_title",
            "Deep Learning for Climate Modelling",
            "Deep Learning for Climate Modeling",
            "Completely Different Research",
            "project_title_similarity",
        ),
        (
            "azure_subscription_id_or_hpc_group_project_id",
            "12345678-1234-1234-1234-123456789abc",
            "12345678-1234-1234-1234-123456789abc",
            "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "12345678-1234-1234-1234-123456789abc",
        ),
    ],
    ids=["finance_code", "pi_email", "project_title", "azure_subscription_id"],
)
def test_find_related_by_heuristic(sn_instance, field, source_value, match_value, no_match_value, heuristic_substr):
    source = _make_full_ticket(number="RES0001000", **{field: source_value})
    match = _make_full_ticket(number="RES0002000", **{field: match_value})
    no_match = _make_full_ticket(number="RES0003000", **{field: no_match_value})
    _setup_find_related(sn_instance, [match, no_match])

    results = sn_instance.find_related_tickets(source)

    assert len(results) == 1
    assert results[0].ticket.number == "RES0002000"
    assert any(heuristic_substr in h for h in results[0].matched_heuristics)


def test_find_related_core_finance_code_does_not_match(sn_instance):
    """A shared finance code of "CORE" is not evidence that two tickets are related.

    "CORE" is core funding rather than a project-specific code, so a large share of
    tickets carry it. Matching on it would relate tickets that have nothing else in
    common, so it is excluded even though an ordinary shared code is a match.
    """
    source = _make_full_ticket(number="RES0001000", which_finance_code="CORE")
    same_core = _make_full_ticket(number="RES0002000", which_finance_code="CORE")
    _setup_find_related(sn_instance, [same_core])

    results = sn_instance.find_related_tickets(source)

    assert results == []


def test_find_related_core_finance_code_suppresses_only_that_heuristic(sn_instance):
    """A shared "CORE" code silences the finance heuristic, not the whole comparison.

    Tickets sharing "CORE" are still related if some *other* heuristic matches. Only
    the finance code is discounted, and it is absent from the reported heuristics.
    """
    source = _make_full_ticket(
        number="RES0001000",
        which_finance_code="CORE",
        pi_supervisor_email="pi@example.com",
    )
    match = _make_full_ticket(
        number="RES0002000",
        which_finance_code="CORE",
        pi_supervisor_email="pi@example.com",
    )
    _setup_find_related(sn_instance, [match])

    results = sn_instance.find_related_tickets(source)

    assert len(results) == 1
    assert results[0].ticket.number == "RES0002000"
    assert results[0].matched_heuristics == ("pi_email:pi@example.com",)


def test_find_related_shared_users_reports_all_source_users(sn_instance):
    """With the default 'all shared users' heuristic, any user overlap reports every source user.

    The source lists Alice and Bob; the candidate shares only Alice. The match is still
    related, and the reported heuristics include *both* source users (not just the overlap).
    A candidate with no shared users is not related.
    """
    source = _make_full_ticket(
        number="RES0001000",
        users_who_require_access_names_and_emails="Alice Smith alice@example.com, Bob Jones bob@example.com",
    )
    match = _make_full_ticket(
        number="RES0002000",
        users_who_require_access_names_and_emails="Alice Smith alice@example.com, Bob Jones bob@example.com",
    )
    no_match = _make_full_ticket(
        number="RES0003000",
        users_who_require_access_names_and_emails="Alice Smith alice@example.com, Carol carol@example.com",
    )
    _setup_find_related(sn_instance, [match, no_match])

    results = sn_instance.find_related_tickets(source)

    assert [r.ticket.number for r in results] == ["RES0002000"]
    assert set(results[0].matched_heuristics) == {
        "shared_user:alice@example.com",
        "shared_user:bob@example.com",
    }


def test_find_related_empty_fields_do_not_match(sn_instance):
    """Empty finance code, PI email, etc. must not be treated as a match."""
    source = _make_full_ticket(
        number="RES0001000",
        which_finance_code="",
        pi_supervisor_email="",
        pmu_contact_email="",
        project_title="",
        azure_subscription_id_or_hpc_group_project_id="",
    )
    candidate = _make_full_ticket(
        number="RES0002000",
        which_finance_code="",
        pi_supervisor_email="",
        pmu_contact_email="",
        project_title="",
        azure_subscription_id_or_hpc_group_project_id="",
    )
    _setup_find_related(sn_instance, [candidate])

    results = sn_instance.find_related_tickets(source)

    assert results == []


def test_find_related_excludes_source_ticket(sn_instance):
    """The source ticket itself must never appear in the related ticket results."""
    source = _make_full_ticket(number="RES0001000", which_finance_code="TUR-2023-001")
    source_base = _base_ticket_for(source)
    sn_instance.get_tickets = MagicMock(return_value=[source_base])
    sn_instance.get_full_ticket = MagicMock()

    results = sn_instance.find_related_tickets(source)

    assert results == []
    sn_instance.get_full_ticket.assert_not_called()


def test_find_related_multiple_heuristics_in_one_match(sn_instance):
    """A ticket matching via several heuristics lists each one."""
    source = _make_full_ticket(
        number="RES0001000",
        which_finance_code="TUR-2023-001",
        pi_supervisor_email="pi@example.com",
    )
    match = _make_full_ticket(
        number="RES0002000",
        which_finance_code="TUR-2023-001",
        pi_supervisor_email="pi@example.com",
    )
    _setup_find_related(sn_instance, [match])

    results = sn_instance.find_related_tickets(source)

    assert len(results) == 1
    heuristics = results[0].matched_heuristics
    assert any("finance_code" in h for h in heuristics)
    assert any("pi_email" in h for h in heuristics)


def test_find_related_returns_relatedticketmatch_instances(sn_instance):
    source = _make_full_ticket(number="RES0001000", which_finance_code="TUR-2023-001")
    match = _make_full_ticket(number="RES0002000", which_finance_code="TUR-2023-001")
    _setup_find_related(sn_instance, [match])

    results = sn_instance.find_related_tickets(source)

    assert len(results) == 1
    assert isinstance(results[0], RelatedTicketMatch)
    assert isinstance(results[0].ticket, ComputeAllocationRequestTicket)
    assert isinstance(results[0].matched_heuristics, tuple)
