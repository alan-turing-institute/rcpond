"""A limited interface to ServiceNow.

Provides a class, `ServiceNow`, which wraps the ServiceNow
API. The only methods are:

- `ServiceNow.get_tickets()`: Get a list of tickets filtered by ``TicketStateFilter``;
- `ServiceNow.get_ticket()`: Get a single ticket by its ticket number (e.g. ``”RES0001234”``);
- `ServiceNow.get_full_ticket()`: Get full details of a ticket;
- `ServiceNow.find_related_tickets()`: Find tickets related to a given ticket via field-matching heuristics;
- `assign_to()` Assigns a ticket to the named user;
- `get_work_notes()` List the work notes for a specific ticket;
- `post_note()` Post a “work note” to a ticket;
- `get_comments()` List the additional comments for a specific ticket;
- `post_comment()` Post an “additional comment” to a ticket;
- `get_watchers()` List the users on a ticket's watch list;
- `add_watcher()` Add a user to a ticket's watch list;
- `remove_watcher()` Remove a user from a ticket's watch list; and
- `notify_with_comment()` Add watchers and then comment, so that they are emailed.

Work notes are internal to the operators; comments are visible to the requester and
notify them. See `post_comment()` before using it.

Everyone on a ticket's watch list is emailed when a comment is posted, so the watch list
is how RCPond notifies anyone other than the requester. Tagging a person with ``@name``
in the comment text does *not* notify them. Prefer `notify_with_comment()` over calling
`add_watcher()` and `post_comment()` separately: ServiceNow mails the watch list as it
stands when the comment is written, so the order matters and getting it wrong fails
silently.

Tickets are returned as instances of a `Ticket` dataclass which
contains a few, high-level details. The subclass `ComputeAllocationRequestTicket` contains
,in addition, the fields submitted by the requestor on the request form.

The URL of the ServiceNow API is hardcoded, but you will need to
supply a user authentication token.

This version filters out all tickets that are not requests for HPC or
Azure resource.

Example use
-----------

>>> the_sn = ServiceNow("ab...def")
>>> the_sn.get_tickets()

"""

from __future__ import annotations

import base64
import dataclasses
import difflib
import json
import re
import warnings
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import ClassVar, Self

import requests

from rcpond import __version__ as rcpond_version
from rcpond.config import AuthMode, Config


@dataclass
class Ticket:
    """A ticket; contains only high-level details about the ticket."""

    sys_id: str
    """The internal ServiceNow identifier for the ticket."""
    number: str
    """The ticket number as recognised by agents."""
    opened_at: str
    """A timestamp, formatted as `DD/MM/YYYY HH:MM:SS` """
    requested_for: str
    u_category: str
    u_sub_category: str
    short_description: str
    state: str
    """Human-readable ticket state, e.g. 'New', 'In Progress', 'On Hold', 'Resolved', 'Closed'."""
    assigned_to: str
    """Display name of the assigned agent, or empty string if unassigned."""
    work_notes: str
    """Raw display_value string for work notes, as returned by the ServiceNow API."""
    comments: str
    """Raw display_value string for additional comments, as returned by the ServiceNow API."""

    _REFRESHABLE_FIELDS: ClassVar[frozenset[str]] = frozenset({"state", "assigned_to", "work_notes", "comments"})

    MATCH_CRITERIA: ClassVar[MappingProxyType[str, str]] = MappingProxyType({})
    """Field/value pairs that identify this ticket type. Subclasses must override with a non-empty mapping."""

    def assign_to_me(self, service_now: ServiceNow) -> None:
        """Assign this ticket to the currently authenticated OAuth user.

        Parameters
        ----------
        service_now : ServiceNow
            The ServiceNow client. Must be configured with OAuth credentials.

        Raises
        ------
        NotImplementedError
            If the ServiceNow client is using static token authentication.
        """
        service_now.assign_to_me(self)

    def get_combined_notes(self) -> list[NoteEntry]:
        """Return work notes and comments merged and sorted chronologically (oldest first).

        Returns
        -------
        list[NoteEntry]
            All entries from ``work_notes`` and ``comments``, sorted by timestamp.
            The most recent entry is ``result[-1]``; the list is empty when both
            fields are blank.
        """
        entries = _parse_comment_display_values(self.work_notes) + _parse_comment_display_values(self.comments)
        return sorted(entries, key=lambda e: e.datetime_stamp)

    def is_rcpond_processed(self) -> bool:
        """Returns `True` if RCPond (any version) has ever posted a Comment or Work Note on this ticket. `False` otherwise."""
        return any(_is_rcpond_note(e) for e in self.get_combined_notes())

    def is_rcpond_most_recent_process(self) -> bool:
        """Returns `True` if the current version of RCPond posted the most recent Comment or Work Note on this ticket. `False` otherwise."""
        notes = self.get_combined_notes()
        return bool(notes) and bool(_RCPOND_CURRENT_VERSION_RE.match(notes[-1].content))

    def rcpond_most_recent_tool_name(self) -> str | None:
        """Return the tool name from the most recent RCPond note prefix, or ``None`` if the last note is not from RCPond or uses the legacy format."""
        notes = self.get_combined_notes()
        if not notes:
            return None
        m = _RCPOND_TOOL_NAME_RE.match(notes[-1].content)
        return m.group(1) if m else None

    def rcpond_note_count(self) -> int:
        """Number of notes (work notes or comments) posted by RCPond, any version.

        Returns
        -------
        int
            Count of RCPond-authored notes across work notes and comments.
        """
        return sum(1 for e in self.get_combined_notes() if _is_rcpond_note(e))

    def manual_note_count(self) -> int:
        """Number of human (manual) notes on this ticket.

        Excludes RCPond-authored notes and automated notes from the ServiceNow
        ``System`` user (e.g. auto-close comments).

        Returns
        -------
        int
            Count of manual, human-authored notes.
        """
        return sum(1 for e in self.get_combined_notes() if _is_manual_note(e))

    def has_subsequent_manual_interaction(self) -> bool:
        """Return ``True`` if a human note follows RCPond's first note on this ticket.

        Detects tickets where a person interacted after RCPond first became
        involved. Automated ``System`` notes (e.g. auto-close comments) are not
        counted. Returns ``False`` when RCPond never posted, or when no manual note
        appears after its first note.

        Returns
        -------
        bool
        """
        notes = self.get_combined_notes()
        first_rcpond = next((i for i, e in enumerate(notes) if _is_rcpond_note(e)), None)
        if first_rcpond is None:
            return False
        return any(_is_manual_note(e) for e in notes[first_rcpond + 1 :])

    def opened_datetime(self) -> datetime | None:
        """Parse ``opened_at`` into a datetime, or ``None`` if it is blank or unparseable."""
        if not self.opened_at:
            return None
        try:
            return datetime.strptime(self.opened_at, _TIMESTAMP_FORMAT)
        except ValueError:
            return None

    def first_rcpond_note_datetime(self) -> datetime | None:
        """Timestamp of the earliest RCPond note, or ``None`` if RCPond never posted."""
        return next((e.datetime_stamp for e in self.get_combined_notes() if _is_rcpond_note(e)), None)

    def first_manual_note_datetime(self) -> datetime | None:
        """Timestamp of the earliest manual (human) note, or ``None`` if there is none."""
        return next((e.datetime_stamp for e in self.get_combined_notes() if _is_manual_note(e)), None)

    def is_closed(self) -> bool:
        """Return ``True`` if the ticket is in a terminal state (Closed, Resolved, or Cancelled)."""
        return self.state in _CLOSED_TICKET_STATES

    def resolution_datetime(self) -> datetime | None:
        """Best-effort time of final resolution.

        For closed/resolved/cancelled tickets this is the timestamp of the final note
        (work note or comment) as a proxy, falling back to ``opened_at`` when the ticket
        has no notes. Returns ``None`` for tickets that are not in a terminal state, since
        their resolution time cannot be determined from the ServiceNow API.

        Returns
        -------
        datetime | None
        """
        if not self.is_closed():
            return None
        notes = self.get_combined_notes()
        if notes:
            return notes[-1].datetime_stamp
        return self.opened_datetime()

    def refresh(self, service_now: ServiceNow) -> None:
        """Refresh mutable fields by re-querying the ServiceNow API.

        Parameters
        ----------
        service_now : ServiceNow
            The ServiceNow client used to fetch updated values.
        """
        values = service_now._fetch_fields(self.sys_id, set(self._REFRESHABLE_FIELDS))
        for field, value in values.items():
            setattr(self, field, value)

    @classmethod
    def from_Ticket(cls, t: Ticket, **extras) -> Self:
        """Create an instance of this class starting from a base ``Ticket``, passing only the additional fields.

        Parameters
        ----------
        t : Ticket
            The base ticket whose fields are copied.
        **extras
            Any additional fields required by the subclass.
        """
        base = dataclasses.asdict(t)
        base.update(extras)
        return cls(**base)


@dataclass(frozen=True)
class NoteEntry:
    """A single parsed work note or comment from a ServiceNow ticket."""

    datetime_stamp: datetime
    """Parsed timestamp of the note."""
    user: str
    """Display name of the author."""
    note_type: str
    """Note category as returned by ServiceNow, e.g. ``"Work notes"`` or ``"Comments"``."""
    content: str
    """Body text of the note, with the header line stripped."""


@dataclass
class ComputeAllocationRequestTicket(Ticket):
    """A ticket; includes full details from the original submission."""

    MATCH_CRITERIA: ClassVar[MappingProxyType[str, str]] = MappingProxyType(
        {"short_description": "Request access to HPC and cloud computing facilities"}
    )
    """Field/value pairs that a base ``Ticket`` must satisfy to be classified as this type."""

    project_title: str
    research_area_programme: str
    if_other_please_specify: str
    pi_supervisor_name: str
    pi_supervisor_email: str
    which_service: str
    subscription_type: str
    which_finance_code: str
    pmu_contact_email: str
    credits_requested: str
    which_facility: str
    if_other_please_specify_facility: str
    cpu_hours_required: str
    gpu_hours_required: str
    new_or_existing_allocation: str
    azure_subscription_id_or_hpc_group_project_id: str
    start_date: str
    end_date: str
    data_sensitivity: str
    platform_justification: str
    research_justification: str
    computational_requirements: str
    users_who_require_access_names_and_emails: str
    cost_compute_time_breakdown: str


@dataclass
class GitHubOnboardingRequestTicket(Ticket):
    """A ticket; includes full details from the original submission."""

    MATCH_CRITERIA: ClassVar[MappingProxyType[str, str]] = MappingProxyType(
        {"short_description": "Requesting Membership of Turing GitHub organisation"}
    )
    """Field/value pairs that a base ``Ticket`` must satisfy to be classified as this type."""

    github_username: str
    """GitHub Username"""
    person_to_be_added_to_github_organisation: str
    """Person to be added to GitHub Organisation"""
    requested_by: str
    """Requested by"""
    turing_email_address_of_the_person_being_added_to_the_github_organisation: str
    """Turing email address of the person being added to the GitHub organisation"""
    turing_email_address_of_the_person_making_the_request: str
    """Turing email address of the person making the request"""


@dataclass
class ResearchLeaversGitHubTicket(Ticket):
    """A ticket; includes full details from the original submission."""

    MATCH_CRITERIA: ClassVar[MappingProxyType[str, str]] = MappingProxyType(
        {"short_description": "Research Record for GitHub Admins through Leaver Process"}
    )
    """Field/value pairs that a base ``Ticket`` must satisfy to be classified as this type."""

    leaver_department: str
    """Leaver Department"""
    leaver_email: str
    """Leaver Email"""
    leaver_github_username: str
    """Leaver Github Username"""
    leaver_leave_date: str
    """Leaver Leave Date, as supplied by ServiceNow. Kept as text: it reaches the LLM via
    ``json.dumps(dataclasses.asdict(...))``, which cannot serialise a ``date``."""
    leaver_title: str
    """Leaver Title"""
    research_leaver: str
    """Research Leaver"""


## Maps an arbitrary, developer-chosen key to the dataclass that represents that ticket type.
## The key is never derived from ticket data (e.g. not a slugified short_description) — it serves
## as a stable identifier and is reused as the per-type config filename stem.
## Dispatch uses each class's MATCH_CRITERIA, not the key. See planning/multiple-ticket-types.md.
_TICKET_TYPES: dict[str, type[Ticket]] = {
    "compute_allocation_request": ComputeAllocationRequestTicket,
    "github_onboarding_request": GitHubOnboardingRequestTicket,
    "github_leavers_request": ResearchLeaversGitHubTicket,
}

DEFAULT_TICKET_TYPE = "compute_allocation_request"
"""Ticket type assumed when ``--ticket-type`` is not given.

A fixed, named default rather than "whichever type happens to be registered": the latter
would silently change meaning the moment a second type is added. Must be a key of
``_TICKET_TYPES``."""

assert DEFAULT_TICKET_TYPE in _TICKET_TYPES


def ticket_type_key(ticket: Ticket) -> str | None:
    """Return the ``_TICKET_TYPES`` registry key whose ``MATCH_CRITERIA`` all match ``ticket``.

    Dispatch is by each registered class's ``MATCH_CRITERIA`` (evaluated against the
    base ``Ticket`` fields), not by the key — see planning/multiple-ticket-types.md.
    The returned key is used for per-type analytics grouping and for tagging cached
    tickets so they can be deserialised to the correct dataclass.

    Parameters
    ----------
    ticket : Ticket
        Any ticket (base or subclass) carrying the fields named in ``MATCH_CRITERIA``.

    Returns
    -------
    str | None
        The matching registry key, or ``None`` if no registered type matches.
    """
    return next(
        (
            key
            for key, cls in _TICKET_TYPES.items()
            ## Skip classes with empty criteria: an empty mapping would match everything.
            if cls.MATCH_CRITERIA
            and all(getattr(ticket, field, None) == value for field, value in cls.MATCH_CRITERIA.items())
        ),
        None,
    )


## Terminal ticket states. Such tickets are immutable and have a knowable resolution time.
_CLOSED_TICKET_STATES = frozenset({"Closed", "Resolved", "Cancelled"})


class TicketStateFilter(Enum):
    """Controls which tickets get_tickets() returns based on their state.

    >>> sn.get_tickets(state=TicketStateFilter.user_focus)
    """

    user_focus = "user_focus"
    """Curated shortlist: unassigned (or assigned to current OAuth user) and not already rcpond-last."""
    all_open = "all_open"
    """All non-closed/resolved/cancelled tickets."""
    all_including_closed = "all_including_closed"
    """Every ticket in the query result, including closed, resolved, and cancelled — no filters applied."""


@dataclass(frozen=True)
class RelatedTicketMatch:
    """A related ticket identified by find_related_tickets().

    >>> match.ticket.number, match.matched_heuristics
    """

    ticket: Ticket
    """The related ticket (as a full subclass instance)."""
    matched_heuristics: tuple[str, ...]
    """Human-readable descriptions of each matching heuristic, e.g. ``('finance_code:TUR-2023-001',)``."""


## Backward compatibility aliases for pre-rename imports.
_DEPRECATED_ALIASES: dict[str, str] = {
    "FullTicket": "ComputeAllocationRequestTicket",
    "TicketState": "TicketStateFilter",
}


def __getattr__(name: str):
    replacement = _DEPRECATED_ALIASES.get(name)
    if replacement is not None:
        warnings.warn(
            f"{name} is deprecated and will be removed in a future release; " f"use {replacement} instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return globals()[replacement]
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    return sorted(globals().keys() | _DEPRECATED_ALIASES.keys())


## --------------------------------------------------------------------------------
## Utilities


def _note_prefix(tool_name: str, version: str = rcpond_version) -> str:
    return f"[code]<b>RCPond v{version} [{tool_name}] generated response:</b>[/code]\n----\n"


## Matches the RCPond prefix for any version and any tool name.
## Also matches the legacy format (without [tool_name]) for backwards compatibility.
_RCPOND_NOTE_RE = re.compile(r"^\[code\]<b>RCPond v\S+ (\[[^\]]+\] )?generated response:</b>\[/code\]")

## Matches the RCPond prefix for the current version only (any tool name).
_RCPOND_CURRENT_VERSION_RE = re.compile(
    r"^\[code\]<b>RCPond v" + re.escape(rcpond_version) + r" \[[^\]]+\] generated response:</b>\[/code\]"
)

## Extracts the tool name from any new-format RCPond note prefix.
_RCPOND_TOOL_NAME_RE = re.compile(r"^\[code\]<b>RCPond v\S+ \[([^\]]+)\] generated response:</b>\[/code\]")

## Display name of the automated ServiceNow account. Its notes (e.g. the comment
## posted when a ticket is automatically closed) are treated as automated activity,
## not human/manual interaction.
_SYSTEM_NOTE_AUTHOR = "System"

## Timestamp format used by ServiceNow display values and the ``opened_at`` field.
_TIMESTAMP_FORMAT = "%d/%m/%Y %H:%M:%S"


def _is_rcpond_note(note: NoteEntry) -> bool:
    """Return ``True`` if ``note`` was posted by RCPond (any version), per its prefix."""
    return bool(_RCPOND_NOTE_RE.match(note.content))


def _is_manual_note(note: NoteEntry) -> bool:
    """Return ``True`` if ``note`` represents a human (manual) interaction.

    Excludes RCPond-authored notes and automated notes from the ``System`` user.
    """
    return not _is_rcpond_note(note) and note.user != _SYSTEM_NOTE_AUTHOR


## Extract, from the record returned from ServiceNow, the fields
## defined in Ticket. A value in the record is either a string,
## or a dictionary with keys "value", "display_value", and (sometimes)
## "link". We usually want "display_value".
def _extract_display_value(fld: dict | str) -> str:
    if isinstance(fld, dict):
        return fld.get("display_value", "")
    else:
        return fld


## tkt: The JSON from the API call (as a dictionary)
def _extract_ticket_fields(tkt: dict[str, dict | str], fields: set[str]) -> dict:
    return {field: _extract_display_value(tkt.get(field, "")) for field in fields}


## A ServiceNow sys_id is 32 lowercase hex characters. Used to tell which kind of
## identifier a caller passed, which decides whether it can be matched against the stored
## watch list directly or has to go through ServiceNow.
_SYS_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _looks_like_a_sys_id(identifier: str) -> bool:
    """True if `identifier` has the shape of a sys_id rather than an email address."""
    return bool(_SYS_ID_RE.match(identifier.strip().lower()))


def _parse_watch_list(cell: dict[str, str] | str) -> list[dict[str, str]]:
    """Parse a ``watch_list`` cell into one dict per watcher.

    Parameters
    ----------
    cell : dict[str, str] | str
        The ``watch_list`` value from a ``sysparm_display_value=all`` read, which is a dict
        of ``value`` and ``display_value``; a bare string is accepted for the simpler read
        modes and treated as both.

    Returns
    -------
    list[dict[str, str]]
        One ``{"value": sys_id, "display_value": name}`` per watcher, in stored order.

    Notes
    -----
    **The sys_ids are authoritative and the names are not.** Both sides arrive as
    comma-separated strings, but a sys_id is fixed-width hex and can never contain a comma,
    whereas a display name of the form ``Surname, Forename`` can — and that would split into
    two entries, shifting every later name onto the wrong sys_id. Silently attaching the
    wrong person's name to a watcher is worse than showing none, so when the two sides
    disagree in length the names are dropped rather than guessed at. `GET /sys_user/{sys_id}`
    can resolve them individually if they are ever needed.
    """
    if isinstance(cell, str):
        cell = {"value": cell, "display_value": cell}
    values = [v.strip() for v in cell.get("value", "").split(",") if v.strip()]
    names = [n.strip() for n in cell.get("display_value", "").split(",") if n.strip()]
    if len(names) != len(values):
        names = [""] * len(values)
    return [{"value": v, "display_value": n} for v, n in zip(values, names, strict=True)]


def _parse_comment_display_values(input: str) -> list[NoteEntry]:
    """Parse a ServiceNow ``display_value`` string for work_notes or comments.

    Parameters
    ----------
    input : str
        The raw display_value string from ServiceNow, containing zero or more
        blocks separated by blank lines. Each block starts with a header line
        of the form ``"DD/MM/YYYY HH:MM:SS - User Name (Note type)"`` followed
        by one or more content lines.

    Returns
    -------
    list[NoteEntry]
        One entry per parsed block, in the order they appear in ``input``.
    """
    _HEADER = re.compile(r"^(\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}) - (.+?) \(([^)]+)\)$")
    result: list[NoteEntry] = []
    current_key: tuple[datetime, str, str] | None = None
    content_lines: list[str] = []

    def _flush() -> None:
        if current_key is not None:
            content = "\n".join(content_lines).rstrip("\n")
            result.append(NoteEntry(*current_key, content))

    for line in input.splitlines():
        m = _HEADER.match(line)
        if m:
            _flush()
            current_key = (datetime.strptime(m.group(1), _TIMESTAMP_FORMAT), m.group(2), m.group(3))
            content_lines = []
        elif current_key is not None:
            content_lines.append(line)

    _flush()
    return result


def _criteria_query(ticket_type: str) -> str:
    """Return a ServiceNow query matching one registered type's ``MATCH_CRITERIA``.

    Criteria are ANDed with ``^``, which is what ``MATCH_CRITERIA`` means for a single
    type.
    """
    criteria = _TICKET_TYPES[ticket_type].MATCH_CRITERIA
    return "^".join(f"{field}={value}" for field, value in criteria.items())


def default_ticket_type_query() -> str:
    """Return the ServiceNow query used when no per-type config supplies one.

    Derived from ``DEFAULT_TICKET_TYPE``'s ``MATCH_CRITERIA`` rather than written out
    again: ``short_description`` is free text an administrator can reword, and a
    hand-copied query would keep the stale wording and quietly fetch nothing.
    """
    return _criteria_query(DEFAULT_TICKET_TYPE)


def all_registered_types_query() -> str:
    """Return a ServiceNow query matching tickets of *every* registered type.

    For commands that span ticket types. Without it they fall back to the default type's
    query and silently report on that one type alone.

    Built from the same ``MATCH_CRITERIA`` that ``ticket_type_key()`` classifies by, so
    every ticket fetched is one the registry can identify.

    Raises
    ------
    ValueError
        If any registered type declares more than one criterion. ServiceNow's ``^`` and
        ``^OR`` have no grouping, so ANDed criteria cannot be safely combined with OR —
        better to fail than to emit a query whose precedence differs from what
        ``MATCH_CRITERIA`` means.
    """
    multi = sorted(key for key, cls in _TICKET_TYPES.items() if len(cls.MATCH_CRITERIA) > 1)
    if multi:
        msg = (
            f"Cannot build a combined query: {', '.join(multi)} declare multiple MATCH_CRITERIA, "
            "and ServiceNow's '^'/'^OR' operators have no grouping to express that safely."
        )
        raise ValueError(msg)
    return "^OR".join(_criteria_query(key) for key in _TICKET_TYPES)


_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_AZURE_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_PROJECT_TITLE_SIMILARITY_THRESHOLD = 0.8


def _extract_emails(text: str) -> set[str]:
    return {m.lower() for m in _EMAIL_RE.findall(text)}


def _extract_azure_ids(text: str) -> set[str]:
    return {m.lower() for m in _AZURE_UUID_RE.findall(text)}


# Feature toggles for different match criteria
MATCH_ON_FINANCE_CODE = True
MATCH_ON_CORE_FUNDING_FINANCE = False
MATCH_ON_PI_EMAIL = True
MATCH_ON_PMU_EMAIL = False
MATCH_ON_ANY_SHARED_USERS = False
MATCH_ON_ALL_SHARED_USERS = True
MATCH_ON_SIMILAR_PROJECT_TITLE = True
MATCH_ON_AZURE_SUBSCRIPTION_ID = True


def _match_heuristics(source: Ticket, candidate: Ticket) -> list[str]:
    """Return a list of matched heuristic descriptions (non-empty means related).

    Parameters
    ----------
    source : Ticket
        The ticket being reviewed (must be a full subclass instance).
    candidate : Ticket
        A candidate ticket to compare against.

    Returns
    -------
    list[str]
        One entry per matched heuristic, e.g. ``['finance_code:TUR-2023-001', 'pi_email:j@example.com']``.
        Empty list means no match.
    """
    matched: list[str] = []

    ## Finance code
    if MATCH_ON_FINANCE_CODE:
        src_fc = getattr(source, "which_finance_code", "").strip().upper()
        cand_fc = getattr(candidate, "which_finance_code", "").strip().upper()
        ## "CORE" is core funding rather than a project-specific code, so a large share
        ## of tickets carry it and a shared "CORE" is not evidence that two tickets are
        ## related. MATCH_ON_CORE_FUNDING_FINANCE re-enables it.
        if MATCH_ON_CORE_FUNDING_FINANCE or src_fc != "CORE":  # noqa: SIM102: Keep feature-toggle and logic on separate lines
            if src_fc and cand_fc and src_fc == cand_fc:
                matched.append(f"finance_code:{src_fc}")

    ## PI supervisor email
    if MATCH_ON_PI_EMAIL:
        src_pi = getattr(source, "pi_supervisor_email", "").strip().lower()
        cand_pi = getattr(candidate, "pi_supervisor_email", "").strip().lower()
        if src_pi and cand_pi and src_pi == cand_pi:
            matched.append(f"pi_email:{src_pi}")

    ## PMU contact email
    if MATCH_ON_PMU_EMAIL:
        src_pmu = getattr(source, "pmu_contact_email", "").strip().lower()
        cand_pmu = getattr(candidate, "pmu_contact_email", "").strip().lower()
        if src_pmu and cand_pmu and src_pmu == cand_pmu:
            matched.append(f"pmu_email:{src_pmu}")

    ## Shared user emails
    src_users = _extract_emails(getattr(source, "users_who_require_access_names_and_emails", ""))
    cand_users = _extract_emails(getattr(candidate, "users_who_require_access_names_and_emails", ""))
    if MATCH_ON_ANY_SHARED_USERS:
        for email in sorted(src_users & cand_users):
            matched.append(f"shared_user:{email}")
    if MATCH_ON_ALL_SHARED_USERS:  # noqa: SIM102: Keep feature-toggle and logic on separate lines
        if src_users == cand_users:
            matched.extend([f"shared_user:{email}" for email in src_users])

    ## Similar project title (fuzzy match)
    if MATCH_ON_SIMILAR_PROJECT_TITLE:
        src_title = getattr(source, "project_title", "").strip()
        cand_title = getattr(candidate, "project_title", "").strip()
        if src_title and cand_title:
            ratio = difflib.SequenceMatcher(None, src_title.lower(), cand_title.lower()).ratio()
            if ratio >= _PROJECT_TITLE_SIMILARITY_THRESHOLD:
                matched.append(f"project_title_similarity:{ratio:.2f}")

    ## Azure subscription ID
    if MATCH_ON_AZURE_SUBSCRIPTION_ID:
        src_azure = _extract_azure_ids(getattr(source, "azure_subscription_id_or_hpc_group_project_id", ""))
        cand_azure = _extract_azure_ids(getattr(candidate, "azure_subscription_id_or_hpc_group_project_id", ""))
        for azure_id in sorted(src_azure & cand_azure):
            matched.append(f"azure_subscription_id:{azure_id}")

    return matched


## --------------------------------------------------------------------------------
## Interface to this module


## Feature toggle: may RCPond post a customer-visible comment to a ServiceNow ticket?
## Comments notify the requester, so this is the only thing RCPond writes that reaches
## someone outside the operator team. `post_comment` raises when this is False rather than
## doing nothing quietly — a silent no-op is the failure mode that made the unwritable
## `state` field so expensive to diagnose. Callers that want to degrade gracefully (posting
## a work note instead, say) should read this flag and decide before calling.
ALLOW_COMMENTS_ON_SN_TICKETS = True


def _assert_comments_allowed() -> None:
    """Raise unless RCPond is permitted to post customer-visible comments.

    Shared by `post_comment` and `notify_with_comment` so that the two cannot drift apart,
    and so that `notify_with_comment` can apply the check *before* its first write rather
    than inheriting it from the write it performs last.
    """
    if not ALLOW_COMMENTS_ON_SN_TICKETS:
        msg = (
            "Refusing to post a customer-visible comment: ALLOW_COMMENTS_ON_SN_TICKETS "
            "is False. Comments notify the requester. Set the flag in rcpond.servicenow "
            "to enable them, or post a work note instead."
        )
        raise RuntimeError(msg)


class ServiceNow:
    """Simple wrapper around limited parts of the ServiceNow API."""

    # ServiceNow configuration
    # _base_url = "https://turing-api.azure-api.net/dev-research/api/now/table"
    _TABLE = "x_tati_resmgt_research"

    def __init__(self, config: Config):
        self._base_api_url = config.servicenow_url
        self._web_base_url: str = config.servicenow_web_url
        self._query: str = config.servicenow_query or default_ticket_type_query()
        self._id_token: str | None = None
        self._auth_mode: AuthMode = config.servicenow_auth_mode
        self._ticket_type: str | None = config.ticket_type
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json", "Accept": "application/json"})

        if self._is_oauth:
            ## Imported here, not at module level: this pulls authlib and cryptography,
            ## ~400ms that static-token runs would otherwise pay on every invocation.
            from rcpond.auth import BearerAuth, get_bearer_token, get_id_token

            ## Auth token is refreshed per request, rather than at initialisation.
            ## One ServiceNow can outlive its access token
            ## during a batch run, and a header written now would keep being sent after
            ## expiry. BearerAuth re-checks expiry on every request; while the token is
            ## valid that is an in-memory cache hit.
            self.session.auth = BearerAuth(config)
            ## Fetch once eagerly so bad credentials fail here rather than mid-run.
            get_bearer_token(config)
            ## Only the interactive flow issues an id_token, and only it writes the token
            ## cache. Reading that cache in any other mode would adopt the identity of
            ## whoever last completed a browser login on this host — who need not be the
            ## person or process running now.
            if self._acts_as_user:
                self._id_token = get_id_token()

        ## Independent of the bearer: the subscription key authenticates the caller to the
        ## API gateway, not the principal to ServiceNow, so both may be needed at once.
        if config.servicenow_token:
            self.session.headers["Ocp-Apim-Subscription-Key"] = config.servicenow_token

    def _assert_expected_ticket_type(self, tickets: list[Ticket]) -> None:
        """Raise if any ticket is not of the configured ticket type.

        ``--ticket-type`` defaults rather than being required, so without this a user
        working on a different ticket type would silently have the default type's rules
        and email templates applied to it. The check runs whether the type came from the
        default or from an explicit flag: an explicit value can just as easily be a typo,
        and there is no use case for deliberately applying one type's rules to another.

        A ticket matching no registered type aborts too. It means the query and the
        registry disagree, and skipping it would silently under-process a batch.

        Does nothing when no ticket type is configured — commands that span types resolve
        the type per ticket instead.

        Raises
        ------
        ValueError
            If any ticket's ``MATCH_CRITERIA`` do not identify it as ``self._ticket_type``.
        """
        if self._ticket_type is None:
            return

        mismatched = [t for t in tickets if ticket_type_key(t) != self._ticket_type]
        if not mismatched:
            return

        detail = "\n".join(
            f"  {t.number}: {ticket_type_key(t) or 'matches no registered type'}"
            f" (short_description={t.short_description!r})"
            for t in mismatched
        )
        msg = (
            f"ServiceNow returned {len(mismatched)} ticket(s) that are not of the expected type "
            f"'{self._ticket_type}':\n{detail}\n"
            f"Either the query for '{self._ticket_type}' is too broad, or --ticket-type "
            f"(default: '{DEFAULT_TICKET_TYPE}') does not match the tickets you meant."
        )
        raise ValueError(msg)

    @property
    def _acts_as_user(self) -> bool:
        """True when the session carries a human user's identity.

        Distinct from ``_is_oauth``: a Client Credentials session is OAuth-authenticated
        but acts as a service account, so it takes the bot code paths throughout.
        """
        return self._auth_mode is AuthMode.oauth_user

    @property
    def _is_oauth(self) -> bool:
        """True when requests carry an OAuth bearer token rather than only a gateway key."""
        return self._auth_mode is not AuthMode.token

    def get_tickets(
        self, state: TicketStateFilter = TicketStateFilter.user_focus, query: str | None = None
    ) -> list[Ticket]:
        """Get tickets that are applications for HPC/Azure credits.

        Parameters
        ----------
        state : TicketStateFilter
            Controls which tickets are returned:
            - ``user_focus`` (default): curated shortlist relevant to the current user or bot.
            - ``all_open``: all non-closed/resolved/cancelled tickets.
            - ``all_including_closed``: every ticket in the query result; no filters applied.
        query : str | None
            ServiceNow query overriding the configured one, for this call only. A command
            spanning ticket types passes ``all_registered_types_query()``; without it the
            configured query is a single type's, which would silently narrow the result.

        Returns
        -------
        list[Ticket]
        """
        ticket_fields = {field.name for field in dataclasses.fields(Ticket)}
        resp = self.session.get(
            f"{self._base_api_url}/{self._TABLE}",
            params={"sysparm_query": query or self._query, "sysparm_display_value": "all"},
        )
        resp.raise_for_status()

        tickets = [Ticket(**_extract_ticket_fields(tkt, ticket_fields)) for tkt in resp.json()["result"]]
        self._assert_expected_ticket_type(tickets)

        if state is TicketStateFilter.all_including_closed:
            return tickets

        ## user_focus and all_open both exclude closed/resolved/cancelled
        tickets = [t for t in tickets if t.state not in _CLOSED_TICKET_STATES]

        ## Filtering keys on whether a human is behind the session, not on whether OAuth is
        ## in use: a Client Credentials session is OAuth-authenticated but is a bot, and
        ## must see exactly what static token auth sees.
        if state is TicketStateFilter.all_open:
            ## Bot: exclude tickets RCPond already handled; interactive: everything non-closed
            if not self._acts_as_user:
                tickets = [t for t in tickets if not t.is_rcpond_processed()]
        else:
            ## user_focus
            if self._acts_as_user:
                my_name = self._current_user_display_name()
                tickets = [t for t in tickets if t.assigned_to in ("", my_name)]
            else:
                tickets = [t for t in tickets if t.assigned_to == "" and not t.is_rcpond_processed()]

        return tickets

    def get_ticket(self, ticket_number: str) -> Ticket:
        """Returns the unique ticket matching ``ticket_number``, or raise ValueError if either no match,
        or multiple matches are found.

        The specified ticket may be assigned or unassigned

        Parameters
        ----------
        ticket_number : str
            The ticket number to look up (e.g. ``"RES0001234"``).

        Raises
        ------
        ValueError
            If no ticket matches, or if more than one matches (should not happen
            in practice — ServiceNow enforces uniqueness, but guarded defensively).
        """
        matched = [
            t for t in self.get_tickets(state=TicketStateFilter.all_including_closed) if t.number == ticket_number
        ]
        if len(matched) == 0:
            err_msg = f"Ticket '{ticket_number}' not found."
            raise ValueError(err_msg)
        if len(matched) > 1:
            ## ServiceNow should prevent duplicate ticket numbers, but guard defensively.
            detail = "\n\n".join(str(t) for t in matched)
            err_msg = f"Multiple tickets match '{ticket_number}':\n{detail}"
            raise ValueError(err_msg)
        return matched[0]

    def web_url(self, tkt: Ticket) -> str:
        """Return the ServiceNow Web UI URL for ``tkt``.

        Parameters
        ----------
        tkt : Ticket
            The ticket to generate a URL for.
        """
        return f"{self._web_base_url.rstrip('/')}/{self._TABLE}.do?sys_id={tkt.sys_id}"

    def get_full_ticket(self, tkt: Ticket) -> Ticket:
        """Get full ticket details, dispatching to the correct subclass via ``_TICKET_TYPES``.

        Parameters
        ----------
        tkt : Ticket
            A base ticket, as returned by ``get_ticket`` or ``get_tickets``.

        Returns
        -------
        Ticket
            An instance of the registered subclass whose ``MATCH_CRITERIA`` all match ``tkt``.

        Raises
        ------
        ValueError
            If no entry in ``_TICKET_TYPES`` has ``MATCH_CRITERIA`` that match ``tkt``.
        """
        type_key = ticket_type_key(tkt)
        if type_key is None:
            all_criteria_fields = {f for cls in _TICKET_TYPES.values() for f in cls.MATCH_CRITERIA}
            ticket_values = {f: getattr(tkt, f, "<missing>") for f in sorted(all_criteria_fields)}
            known = ", ".join(f"{k!r}" for k in _TICKET_TYPES)
            msg = f"No registered ticket type matches this ticket {ticket_values}. Known types: {known}"
            raise ValueError(msg)
        ticket_class = _TICKET_TYPES[type_key]

        base_fields = {field.name for field in dataclasses.fields(Ticket)}
        extra_fields = {field.name for field in dataclasses.fields(ticket_class)} - base_fields

        ## All extra fields are ServiceNow catalogue variables and must be requested
        ## with the "variables." prefix — they are not top-level record fields.
        requested_fields = {f"variables.{f}" for f in extra_fields}

        resp = self.session.get(
            f"{self._base_api_url}/{self._TABLE}/{tkt.sys_id}",
            params={"sysparm_fields": ",".join(requested_fields), "sysparm_display_value": "all"},
        )
        resp.raise_for_status()

        ## Strip the "variables." prefix so keys match the dataclass field names.
        result = {
            (k[len("variables.") :] if k.startswith("variables.") else k): v for k, v in resp.json()["result"].items()
        }

        return ticket_class.from_Ticket(tkt, **_extract_ticket_fields(result, extra_fields))

    def find_related_tickets(self, ticket: Ticket) -> list[RelatedTicketMatch]:
        """Find tickets related to ``ticket`` using field-matching heuristics.

        Fetches all tickets (including closed) and calls ``get_full_ticket()`` on each candidate
        to obtain the extra fields required for matching. This can be slow for large ticket volumes.

        Parameters
        ----------
        ticket : Ticket
            The source ticket (must be a full subclass instance, e.g. ``ComputeAllocationRequestTicket``).

        Returns
        -------
        list[RelatedTicketMatch]
            One entry per related ticket, each with the matched heuristic descriptions.
            The source ticket itself is never included.
        """
        all_tickets = self.get_tickets(state=TicketStateFilter.all_including_closed)
        candidates = [t for t in all_tickets if t.number != ticket.number]

        if len(candidates) > 50:
            import sys

            print(
                f"[rcpond] Fetching full details for {len(candidates)} tickets — this may take a while.",
                file=sys.stderr,
            )

        results: list[RelatedTicketMatch] = []
        for t in candidates:
            full = self.get_full_ticket(t)
            matched = _match_heuristics(ticket, full)
            if matched:
                results.append(RelatedTicketMatch(ticket=full, matched_heuristics=tuple(matched)))
        return results

    def _fetch_fields(self, sys_id: str, fields: set[str]) -> dict[str, str]:
        """Fetch display values for the specified fields from a single record.

        Parameters
        ----------
        sys_id : str
            The ``sys_id`` of the record to fetch.
        fields : set[str]
            Top-level field names to request.

        Returns
        -------
        dict[str, str]
            Mapping of field name to its display-value string.
        """
        resp = self.session.get(
            f"{self._base_api_url}/{self._TABLE}/{sys_id}",
            params={"sysparm_display_value": "true", "sysparm_fields": ",".join(fields)},
        )
        resp.raise_for_status()
        return _extract_ticket_fields(resp.json()["result"], fields)

    def get_work_notes(self, tkt: Ticket) -> list[NoteEntry]:
        result = self._fetch_fields(tkt.sys_id, {"work_notes"})
        return _parse_comment_display_values(result["work_notes"])

    def get_comments(self, tkt: Ticket) -> list[NoteEntry]:
        """List the additional comments on a ticket.

        The counterpart to `get_work_notes`. ServiceNow surfaces this journal as
        "Additional comments"; unlike work notes, its entries are visible to the requester.

        Parameters
        ----------
        tkt : Ticket
            The ticket whose comments are wanted.

        Returns
        -------
        list[NoteEntry]
            One entry per comment, newest first, as ServiceNow returns them.
        """
        result = self._fetch_fields(tkt.sys_id, {"comments"})
        return _parse_comment_display_values(result["comments"])

    def get_assignee(self, tkt: Ticket) -> dict[str, str]:
        """
        A convenience method to retrieve the current `assigned_to` field for a Ticket.

        returns:
            A dict with two keys `display_value` and `value`
        """
        resp = self.session.get(
            f"{self._base_api_url}/{self._TABLE}/{tkt.sys_id}",
            params={
                "sysparm_display_value": "all",
                "sysparm_exclude_reference_link": "true",
                "sysparm_fields": "assigned_to",
                "sysparm_query_no_domain": "false",
            },
        )
        resp.raise_for_status()
        return resp.json()["result"]["assigned_to"]

    ## ---- Watch list ----
    ##
    ## `watch_list` is how RCPond causes someone other than the requester to be notified.
    ## Tagging a person with `@name` in a comment does *not* notify them; adding them here
    ## and then commenting does. See planning/post-comments.md, "Spike attempt 2".
    ##
    ## Two ServiceNow behaviours shape every method below, both established by probing:
    ##   1. A PATCH *replaces* `watch_list`; it never appends. Adding one watcher naively
    ##      removes all the others, and returns HTTP 200 while doing it.
    ##   2. An identifier ServiceNow does not recognise is silently dropped — again HTTP 200,
    ##      no error, nothing stored.
    ## Both failures are invisible in the response, so every write here is verified by
    ## re-reading. The response is not evidence that anything happened.

    def get_watchers(self, tkt: Ticket) -> list[dict[str, str]]:
        """List the users on a ticket's watch list.

        Parameters
        ----------
        tkt : Ticket
            The ticket to read.

        Returns
        -------
        list[dict[str, str]]
            One dict per watcher, with ``value`` (sys_id) and ``display_value`` (name).
            ``display_value`` is an empty string when the names cannot be matched to the
            sys_ids with confidence — see `_parse_watch_list`.
        """
        resp = self.session.get(
            f"{self._base_api_url}/{self._TABLE}/{tkt.sys_id}",
            params={
                "sysparm_display_value": "all",
                "sysparm_exclude_reference_link": "true",
                "sysparm_fields": "watch_list",
            },
        )
        resp.raise_for_status()
        return _parse_watch_list(resp.json()["result"].get("watch_list", ""))

    def _write_watch_list(self, sys_id: str, values: list[str]) -> None:
        """Replace the whole watch list. Callers must have read it first."""
        resp = self.session.patch(
            f"{self._base_api_url}/{self._TABLE}/{sys_id}",
            json={"watch_list": ",".join(values)},
        )
        resp.raise_for_status()

    def add_watcher(self, tkt: Ticket, identifier: str) -> list[dict[str, str]]:
        """Add a user to a ticket's watch list, keeping everyone already on it.

        Watch-list members are emailed when a comment is posted, so this is the mechanism
        for notifying someone other than the requester. It is deliberately **not** behind
        `ALLOW_COMMENTS_ON_SN_TICKETS`: adding a watcher sends no mail by itself. Note
        that it is not inert either — the new watcher will be emailed the next time anyone,
        including a human operator, comments on the ticket.

        >>> sn.add_watcher(tkt, "someone@example.com")

        Parameters
        ----------
        tkt : Ticket
            The ticket to modify.
        identifier : str
            An email address or a sys_id, as `assign_to` accepts. ServiceNow resolves an
            address to a user server-side on write.

        Returns
        -------
        list[dict[str, str]]
            The watch list after the change, in the form `get_watchers` returns.

        Raises
        ------
        RuntimeError
            If ServiceNow does not recognise `identifier`, or if someone already on the
            list was lost.

            An address belonging to somebody *already* watching is **not** an error: it
            leaves the stored list unchanged, which looks identical to an unrecognised
            address, so the two are told apart by resolving each existing watcher's sys_id
            back to an address (see `_explain_empty_write`). Where that resolution is
            unavailable — the lookup is per-instance — the two causes cannot be separated
            and this raises for both, as it previously did in every case.
        """
        current = self.get_watchers(tkt)
        existing = [w["value"] for w in current]
        ## A sys_id already present can be recognised without writing at all, which is both
        ## cheaper and the only form of idempotence that is unambiguous.
        if identifier in existing:
            return current

        self._write_watch_list(tkt.sys_id, [*existing, identifier])

        updated = self.get_watchers(tkt)
        new_values = [w["value"] for w in updated]
        self._assert_nobody_lost(tkt, existing, new_values)
        if not set(new_values) - set(existing):
            self._explain_empty_write(tkt, identifier, existing, new_values)
        return updated

    def _explain_empty_write(
        self,
        tkt: Ticket,
        identifier: str,
        existing: list[str],
        new_values: list[str],
    ) -> None:
        """Raise, having first worked out *why* a watch-list write stored nothing.

        Reached when ServiceNow accepted the write and the list came back unchanged, which
        happens for two quite different reasons: the identifier is one it does not
        recognise, or it resolved to somebody already watching. The stored list cannot tell
        them apart, because it holds sys_ids while the caller supplied an address.

        So the sys_ids are resolved *back* to addresses and compared. That is the one
        direction the APIM gateway serves — ``GET /sys_user/{sys_id}`` returns 200 while the
        collection search is 404 — and it is enough, because the only candidates are the
        handful of people already on this ticket rather than every user in the instance.

        Deliberately called only from the failure branch. The lookups cost one request per
        existing watcher, and on the common path — adding somebody not yet watching — the
        question never arises, so nothing is spent answering it.

        Parameters
        ----------
        tkt : Ticket
            The ticket, for the message.
        identifier : str
            What the caller passed.
        existing : list[str]
            The sys_ids on the list before the write.
        new_values : list[str]
            The sys_ids on it after, for the message.

        Raises
        ------
        RuntimeError
            Always. Naming one cause where the list could be checked, and both where it
            could not.
        """
        ## A sys_id was already compared against the stored list before any write, so
        ## reaching here with one means it genuinely is not recognised. Resolving the list
        ## would buy nothing.
        matched: bool
        unresolved: list[str]
        if _looks_like_a_sys_id(identifier):
            matched, unresolved = False, []
        else:
            matched, unresolved = self._matches_an_existing_watcher(identifier, existing)

        if matched:
            ## Not a failure at all: the person is on the list and will be notified.
            return

        if unresolved:
            msg = (
                f"Watcher '{identifier}' was not added to ticket '{tkt.number}'. ServiceNow "
                f"accepted the write and stored nothing, which means either that it does not "
                f"recognise that identifier, or that the user is already watching. Which of "
                f"the two could not be checked, because {len(unresolved)} of the existing "
                f"watchers could not be resolved to an address: {unresolved}. The watch list "
                f"is unchanged: {new_values}"
            )
        else:
            msg = (
                f"Watcher '{identifier}' was not added to ticket '{tkt.number}'. ServiceNow "
                f"accepted the write and stored nothing, and does not recognise that "
                f"identifier — every existing watcher was resolved and none of them has that "
                f"address. The watch list is unchanged: {new_values}"
            )
        raise RuntimeError(msg)

    def _matches_an_existing_watcher(self, address: str, existing: list[str]) -> tuple[bool, list[str]]:
        """Is `address` the email address of somebody already on the watch list?

        Parameters
        ----------
        address : str
            An email address, compared case-insensitively — the two sides come from
            different systems (a human or a ticket field, versus `sys_user`), so their
            capitalisation cannot be assumed to agree.
        existing : list[str]
            sys_ids currently on the watch list.

        Returns
        -------
        tuple[bool, list[str]]
            Whether a match was found, and the sys_ids that could not be resolved at all.
            A non-empty second element means the answer is "no match found" rather than
            "no match exists", and the caller must not claim certainty.
        """
        wanted = address.strip().lower()
        unresolved: list[str] = []
        for sys_id in existing:
            email = self._resolve_user_email(sys_id)
            if email is None:
                unresolved.append(sys_id)
            elif email == wanted:
                return True, []
        return False, unresolved

    def _resolve_user_email(self, sys_id: str) -> str | None:
        """Return the email address recorded for a `sys_user` sys_id.

        Returns `None` when the record could not be read at all — the gateway withholding
        `sys_user`, a transport failure, a sys_id that no longer exists — as distinct from
        `""` for a user who simply has no address on file. The distinction matters: the
        first makes the caller's conclusion uncertain, the second does not.

        Never raises. This runs only while composing an error message, and a failure to
        look somebody up must not replace the real problem with a less informative one.

        Parameters
        ----------
        sys_id : str
            The `sys_user` record to read.

        Returns
        -------
        str | None
            The address in lower case, `""` if the user has none, or `None` if the record
            could not be read.
        """
        try:
            resp = self.session.get(
                f"{self._base_api_url}/sys_user/{sys_id}",
                params={"sysparm_fields": "sys_id,name,email"},
            )
        except requests.RequestException:
            return None
        if resp.status_code != 200:
            return None
        try:
            result = resp.json().get("result", {})
        except ValueError:
            return None
        if not isinstance(result, dict) or "email" not in result:
            return None
        return str(result["email"]).strip().lower()

    def remove_watcher(self, tkt: Ticket, sys_id: str) -> list[dict[str, str]]:
        """Remove a user from a ticket's watch list, keeping everyone else on it.

        Takes a **sys_id only**, unlike `add_watcher`, which also accepts an address
        because ServiceNow resolves it server-side on write. Removal has no equivalent.

        Accepting an address here is now *possible* — `_resolve_user_email` turns the
        stored sys_ids into addresses to compare against — but is deliberately not done.
        Mistaking one user for another matters more when removing than when adding: adding
        the wrong person sends them one stray email, while removing the wrong person stops
        somebody being notified, with nothing to show that it happened. Worth revisiting
        only if a caller actually needs it.

        Removing someone who is not on the list is a no-op, not an error.

        Parameters
        ----------
        tkt : Ticket
            The ticket to modify.
        sys_id : str
            The sys_id of the watcher to remove.

        Returns
        -------
        list[dict[str, str]]
            The watch list after the change.

        Raises
        ------
        RuntimeError
            If the re-read shows the watcher still present, or someone else lost.
        """
        current = self.get_watchers(tkt)
        existing = [w["value"] for w in current]
        if sys_id not in existing:
            return current

        remaining = [v for v in existing if v != sys_id]
        self._write_watch_list(tkt.sys_id, remaining)

        updated = self.get_watchers(tkt)
        new_values = [w["value"] for w in updated]
        if sys_id in new_values:
            msg = f"Watcher '{sys_id}' is still on ticket '{tkt.number}' after removal: {new_values}"
            raise RuntimeError(msg)
        self._assert_nobody_lost(tkt, remaining, new_values)
        return updated

    @staticmethod
    def _assert_nobody_lost(tkt: Ticket, expected: list[str], actual: list[str]) -> None:
        """Raise if any watcher that should have survived the write did not.

        The guard that makes a read-modify-write trustworthy. Because a PATCH replaces the
        field, a malformed payload removes people silently and successfully; without this
        the caller would be told the operation worked.
        """
        lost = [v for v in expected if v not in actual]
        if lost:
            msg = (
                f"Writing the watch list on ticket '{tkt.number}' lost existing watchers {lost}. "
                f"Expected at least {expected}, found {actual}."
            )
            raise RuntimeError(msg)

    def post_note(self, tkt: Ticket, note: str, tool_name: str) -> None:
        """Post a work note to a ticket.

        Params:
            tkt: The ticket
            note: The note to post
            tool_name: Identifies the tool that posted this note, included in the prefix.
        """
        prefix = _note_prefix(tool_name)

        ## This will append the `note` param to `work_notes` field
        resp = self.session.patch(
            f"{self._base_api_url}/{self._TABLE}/{tkt.sys_id}",
            json={"work_notes": prefix + note},
        )
        resp.raise_for_status()

    def post_comment(self, tkt: Ticket, comment: str, tool_name: str) -> None:
        """Post an additional comment to a ticket.

        **This is visible to the requester and notifies them.** It is the only thing RCPond
        writes that reaches someone outside the operator team, so the text should be one a
        researcher can read: template-rendered, not LLM-composed. See
        planning/post-comments.md.

        The comment carries the same RCPond prefix as a work note, so that
        `Ticket.is_rcpond_processed`, `Ticket.rcpond_note_count` and
        `Ticket.has_subsequent_manual_interaction` recognise it across both journals.

        Parameters
        ----------
        tkt : Ticket
            The ticket to comment on.
        comment : str
            The comment text, which the requester will see.
        tool_name : str
            Identifies the tool that posted this comment, included in the prefix.

        Returns
        -------
        None

        Raises
        ------
        RuntimeError
            If `ALLOW_COMMENTS_ON_SN_TICKETS` is False. The refusal is deliberately loud:
            a caller that wants to carry on without commenting should check the flag
            itself and choose, rather than have this method decide silently.
        """
        _assert_comments_allowed()

        prefix = _note_prefix(tool_name)

        ## Appends to `comments`, the journal ServiceNow shows as "Additional comments".
        ## Writing `comments` and `work_notes` in one PATCH would put the same text in
        ## both journals, so this deliberately sends only the one field.
        resp = self.session.patch(
            f"{self._base_api_url}/{self._TABLE}/{tkt.sys_id}",
            json={"comments": prefix + comment},
        )
        resp.raise_for_status()

    def notify_with_comment(
        self,
        tkt: Ticket,
        comment: str,
        tool_name: str,
        notify: str | list[str] | None = None,
    ) -> None:
        """Add watchers to a ticket and then post a comment, so that they are emailed.

        The only supported way to notify someone other than the requester. It exists
        because the two underlying calls are **order-dependent in a way neither of their
        names suggests**: ServiceNow mails the watch list as it stands at the moment the
        comment is written, so `post_comment` followed by `add_watcher` produces a ticket
        that looks entirely correct — watcher present, comment present — while the watcher
        was never told. Nothing about the result afterwards reveals the mistake, which is
        why the ordering lives here rather than in each caller.

        Everything that can be checked is checked before the first write, so a refusal
        leaves the ticket untouched:

        - the comment gate, which `add_watcher` deliberately does not honour, so that a
          shut gate cannot leave behind a watcher who is then mailed the next time a
          *human* comments on the ticket;
        - the watchers themselves, since `add_watcher` raises if ServiceNow does not
          recognise an identifier. A comment is a permanent, customer-visible journal
          entry that cannot be withdrawn, so it is not posted at all if the notification
          it was meant to carry would not reach anyone.

        >>> sn.notify_with_comment(tkt, "Your account is ready.", "github_onboarding", notify="colleague@example.com")

        Parameters
        ----------
        tkt : Ticket
            The ticket to comment on.
        comment : str
            The comment text, which the requester and every watcher will see. Should be
            template-rendered rather than LLM-composed — see `post_comment`.
        tool_name : str
            Identifies the tool, included in the RCPond prefix.
        notify : str | list[str] | None
            Email addresses or sys_ids to add to the watch list first. `None` posts a plain
            comment, which still notifies the requester.

        Returns
        -------
        None

        Raises
        ------
        RuntimeError
            If comments are disabled, or if a watcher could not be added. In both cases no
            comment is posted. Note that with several watchers the additions are not
            atomic: if a later one fails, the earlier ones remain on the ticket. They are
            not mailed by this call, but they will be by the next comment on that ticket,
            so a caller retrying after a failure should expect them to be there already —
            `add_watcher` is idempotent for a sys_id, which makes the retry safe.
        """
        ## Before anything is written. `add_watcher` is not gated, so leaving this to
        ## `post_comment` at the end would mutate the watch list and then refuse.
        _assert_comments_allowed()

        identifiers = [notify] if isinstance(notify, str) else (notify or [])
        for identifier in identifiers:
            ## Raises if ServiceNow does not recognise the identifier, which aborts before
            ## the comment is written.
            self.add_watcher(tkt, identifier)

        self.post_comment(tkt, comment=comment, tool_name=tool_name)

    def _fetch_current_user_claims(self) -> dict:
        """Return identity claims for the current OAuth user.

        Tries in order:
        1. Decode the cached ``_id_token`` JWT (no extra network round-trip).
        2. Query the ``sys_user`` table with ``sys_id=javascript:gs.getUserID()``, which
           ServiceNow evaluates server-side so it returns exactly the authenticated user's
           record regardless of their sys_id.

        Returns a dict with at least ``sub`` (sys_id) and ``name`` keys on success.

        Raises
        ------
        RuntimeError
            If user identity cannot be determined.
        """
        if self._id_token:
            try:
                payload_b64 = self._id_token.split(".")[1]
                ## base64url requires padding to a multiple of 4
                return json.loads(base64.urlsafe_b64decode(payload_b64 + "=="))
            except Exception:
                pass  ## Malformed id_token; fall through to sys_user lookup

        try:
            resp = self.session.get(
                f"{self._web_base_url}/api/now/table/sys_user",
                params={
                    "sysparm_query": "sys_id=javascript:gs.getUserID()",
                    "sysparm_fields": "sys_id,name,user_name",
                    "sysparm_display_value": "true",
                },
            )
        except Exception as exc:
            msg = "Network error fetching user identity from ServiceNow. Check your connection and re-authenticate with 'rcpond login'."
            raise RuntimeError(msg) from exc

        if not resp.ok:
            msg = f"ServiceNow returned HTTP {resp.status_code} when fetching user identity. Re-authenticate with 'rcpond login'."
            raise RuntimeError(msg)

        result = resp.json().get("result", [])
        if not result:
            msg = (
                "ServiceNow returned no user record for the authenticated session. Re-authenticate with 'rcpond login'."
            )
            raise RuntimeError(msg)

        record = result[0]
        return {"sub": record["sys_id"], "name": record["name"], "user_name": record.get("user_name", "")}

    def _current_user_sys_id(self) -> str:
        """Return the current user's sys_id from OIDC claims (``sub`` claim).

        Raises
        ------
        RuntimeError
            If claims are unavailable or contain no ``sub`` field.
        """
        claims = self._fetch_current_user_claims()
        if sub := claims.get("sub"):
            return sub
        msg = "User identity claims contain no 'sub' (sys_id). Re-authenticate with 'rcpond login'."
        raise RuntimeError(msg)

    def _current_user_display_name(self) -> str:
        """Return the display name of the currently authenticated OAuth user.

        Tries OIDC claims (``name`` field) first; falls back to a ``sys_user`` table
        lookup using the ``sub`` claim.

        Returns
        -------
        str
            The user's display name.

        Raises
        ------
        RuntimeError
            If identity cannot be established.
        """
        claims = self._fetch_current_user_claims()
        if name := claims.get("name"):
            return name
        ## id_token present but lacks 'name' claim — look up by sub
        if sub := claims.get("sub"):
            resp = self.session.get(
                f"{self._web_base_url}/api/now/table/sys_user/{sub}",
                params={"sysparm_fields": "name", "sysparm_display_value": "true"},
            )
            resp.raise_for_status()
            return resp.json()["result"]["name"]
        msg = "User identity claims contain neither 'name' nor 'sub'. Re-authenticate with 'rcpond login'."
        raise RuntimeError(msg)

    def assign_to_me(self, ticket: Ticket) -> dict[str, str]:
        """Assign ``ticket`` to the currently authenticated OAuth user.

        Parameters
        ----------
        ticket : Ticket
            The ticket to assign.

        Returns
        -------
        dict[str, str]
            The updated assignee dict (``display_value`` and ``value``).

        Raises
        ------
        NotImplementedError
            Unless the interactive OAuth flow is in use. Static token auth carries no
            per-user identity at all. Client Credentials *does* resolve to a service
            account on our instance (verified — see the integration test
            ``test_client_credentials_identity_resolution``), so blocking it is a
            deliberate product decision rather than a technical limitation: assigning
            tickets to the bot is not believed to be a useful ServiceNow workflow.
            Pending review with users; do not unblock merely because identity resolves.
        """
        if not self._acts_as_user:
            msg = (
                "assign_to_me() requires interactive OAuth authentication.\n"
                f"The current auth mode is '{self._auth_mode}', which has no human user to assign to.\n"
                "Static token auth carries no per-user identity. Client Credentials is bound to a\n"
                "service account, but assigning tickets to the bot is deliberately not supported."
            )
            raise NotImplementedError(msg)
        return self.assign_to(ticket, self._current_user_sys_id())

    def _attempt_assign_to(self, ticket: Ticket, assignee: str) -> None:
        resp = self.session.patch(
            f"{self._base_api_url}/{self._TABLE}/{ticket.sys_id}",
            json={"assigned_to": assignee},
        )
        resp.raise_for_status()

    def assign_to(self, ticket: Ticket, assignee: str) -> dict[str, str]:
        """Assign the current user to a ticket.

        **Post-hoc validation is performed that this assignee exists in the ServiceNow instance. If an invalid value for `assignee` is provided. The method will assign the ticket to the invalid user, detect that it is invalid, and then revert the assignment to the original assignee. This interaction will show in the Activity log for the ticket in the ServiceNow WebUI**

        Example:
        >>> sn.assign_to(my_tkt, "sam@example.com")

        To unassign a ticket, set assignee == "":
        >>> sn.assign_to(my_tkt, "")

        Params:
            ticket: The ticket to be assigned
            assignee: The email address or sys_id (as a str) of the user to assign the ticket to.

        Returns:
            A dict with two keys `display_value` and `value`
        """
        _original_assignee = self.get_assignee(ticket)

        # Attempt assignment
        self._attempt_assign_to(ticket, assignee)

        # Verify success
        new_assignee = self.get_assignee(ticket)

        # The required result is to unassign the ticket (eg assignee is "" or None)
        if not assignee:
            if new_assignee["display_value"] != "" or new_assignee["value"] != "":
                err_msg = f"Expected ticket '{ticket.number}' to be unassigned but got: {new_assignee}"
                raise RuntimeError(err_msg)
            ticket.assigned_to = ""
            return new_assignee

        ## If the assign_to value was not recognised by ServiceNow, then the
        ## display_value will be empty
        if not new_assignee["display_value"]:
            # Reset the assignee to the original value
            # Trust that this works correctly
            self._attempt_assign_to(ticket, _original_assignee["value"])
            err_msg = (
                f"Unable to assign ticket '{ticket.number}' to the user '{assignee}'"
                " The user was not recognised by ServiceNow."
                f" The ticket has been re-assigned back to the original assignee '{_original_assignee['display_value']}/{_original_assignee['value']}'"
            )
            raise ValueError(err_msg)

        ticket.assigned_to = new_assignee["display_value"]
        return new_assignee
