"""A read-only ServiceNow interface backed by pre-downloaded HTML files.

Provides ``HtmlServiceNow``, a subclass of ``ServiceNow`` that reads ticket
data from a directory of HTML export files (produced by the
``/x_tati_resmgt_research.do?...`` endpoint) instead of making live API calls.

Public API
----------
- ``HtmlServiceNow(html_dir)``: Construct from a directory of ``*.html`` files.
- All read methods from ``ServiceNow`` are supported:
  ``get_tickets()``, ``get_ticket()``, ``get_full_ticket()``, ``get_work_notes()``,
  ``get_comments()``.
- ``get_watchers()`` returns an empty list — ``watch_list`` is not in the HTML export.
- Write methods (``post_note()``, ``post_comment()``, ``notify_with_comment()``,
  ``assign_to()``, ``add_watcher()``, ``remove_watcher()``) are no-ops.
- ``get_assignee()`` returns an empty assignee dict — assignment state is not
  stored in the HTML export.

Return types
------------
Same as ``ServiceNow``: ``list[Ticket]``, ``Ticket``, ``ComputeAllocationRequestTicket``, ``list[str]``.

Configuration
-------------
No ``Config`` object is needed. Pass the directory path directly.
"""

from datetime import datetime
from pathlib import Path

from rcpond.parse_html import extract_key_facts, parse_ticket_html
from rcpond.servicenow import ComputeAllocationRequestTicket, NoteEntry, ServiceNow, Ticket, TicketStateFilter

## ---- Interface to this module ----


class HtmlServiceNow(ServiceNow):
    """Read-only ServiceNow interface backed by a directory of HTML export files.

    >>> sn = HtmlServiceNow(Path("downloads/"))
    >>> sn.get_tickets()
    """

    def __init__(self, html_dir: Path) -> None:
        ## Do NOT call super().__init__() — no Config or HTTP session is needed
        html_dir = Path(html_dir)
        if not html_dir.exists():
            msg = f"Input directory does not exist: {html_dir}"
            raise FileNotFoundError(msg)
        if not html_dir.is_dir():
            msg = f"Input path is not a directory: {html_dir}"
            raise NotADirectoryError(msg)
        if not any(html_dir.glob("*.html")):
            msg = f"No .html files found in: {html_dir}"
            raise ValueError(msg)
        self._html_dir = html_dir

    def _find_html_for_ticket(self, tkt: Ticket) -> Path:
        """Locate the HTML file for ``tkt``.

        Parameters
        ----------
        tkt : Ticket
            The ticket to look up.

        Returns
        -------
        Path
            Path to the matching HTML file.

        Raises
        ------
        FileNotFoundError
            If no HTML file for the ticket number is found in ``html_dir``.
        """
        ## Try the conventional filename produced by download_tickets.sh first
        candidate = self._html_dir / f"ticket_{tkt.number}.html"
        if candidate.exists():
            return candidate

        ## Fall back to scanning all HTML files by parsed ticket number
        for f in self._html_dir.glob("*.html"):
            facts = extract_key_facts(f)
            if facts.get("ticket_number") == tkt.number:
                return f

        err_msg = f"No HTML file found for ticket {tkt.number} in {self._html_dir}"
        raise FileNotFoundError(err_msg)

    ## ---- Read methods ----

    def get_tickets(
        self, state: TicketStateFilter = TicketStateFilter.user_focus, query: str | None = None
    ) -> list[Ticket]:
        """Return a ``ComputeAllocationRequestTicket`` for each HTML file in ``html_dir``.

        Parameters
        ----------
        state : TicketStateFilter
            ``user_focus``: only unassigned tickets are returned.
            ``all_open`` or ``all_including_closed``: all tickets regardless of assignment.
        query : str | None
            Accepted only to match ``ServiceNow.get_tickets``. These tickets come from
            local HTML files rather than a ServiceNow query, so there is nothing to apply
            it to; passing one raises rather than silently returning unfiltered results.

        Returns
        -------
        list[Ticket]
            Each element is actually a ``ComputeAllocationRequestTicket``.

        Raises
        ------
        NotImplementedError
            If ``query`` is given.
        """
        if query is not None:
            msg = "HtmlServiceNow reads local files; it cannot apply a ServiceNow query."
            raise NotImplementedError(msg)

        tickets: list[Ticket] = []
        for f in sorted(self._html_dir.glob("*.html")):
            facts = extract_key_facts(f)
            is_assigned = bool(facts["assigned_to"]["display_value"])
            if is_assigned and state is TicketStateFilter.user_focus:
                continue
            tickets.append(parse_ticket_html(f))
        return tickets

    def get_full_ticket(self, tkt: Ticket) -> ComputeAllocationRequestTicket:
        """Return a ``ComputeAllocationRequestTicket`` for ``tkt``.

        If ``tkt`` is already a ``ComputeAllocationRequestTicket`` (as returned by ``get_tickets``),
        it is returned directly. Otherwise the HTML file is parsed.

        Parameters
        ----------
        tkt : Ticket
            The ticket to look up.

        Returns
        -------
        ComputeAllocationRequestTicket
        """
        if isinstance(tkt, ComputeAllocationRequestTicket):
            return tkt
        html_file = self._find_html_for_ticket(tkt)
        return parse_ticket_html(html_file)

    def get_work_notes(self, tkt: Ticket) -> list[NoteEntry]:
        """Return the work notes for ``tkt`` extracted from the HTML activity log.

        Parameters
        ----------
        tkt : Ticket
            The ticket to look up.

        Returns
        -------
        list[NoteEntry]
            One entry per work note, sorted chronologically (oldest first).
        """
        return self._journal_entries(tkt, "work_notes", "Work notes")

    def get_comments(self, tkt: Ticket) -> list[NoteEntry]:
        """Return the additional comments for ``tkt`` extracted from the HTML activity log.

        The counterpart to `get_work_notes`: same source, different ``field_name``. Without
        this override the inherited implementation would reach for ``self.session``, which
        this class does not have.

        Parameters
        ----------
        tkt : Ticket
            The ticket to look up.

        Returns
        -------
        list[NoteEntry]
            One entry per comment, sorted chronologically (oldest first).
        """
        return self._journal_entries(tkt, "comments", "Additional comments")

    def _journal_entries(self, tkt: Ticket, field_name: str, default_label: str) -> list[NoteEntry]:
        """Extract one journal's entries from the HTML activity log.

        Parameters
        ----------
        tkt : Ticket
            The ticket to look up.
        field_name : str
            The activity-log ``field_name`` to select (``work_notes`` or ``comments``).
        default_label : str
            Note type to use when the export does not carry a field label.

        Returns
        -------
        list[NoteEntry]
            Matching entries, sorted chronologically (oldest first).
        """
        html_file = self._find_html_for_ticket(tkt)
        facts = extract_key_facts(html_file)
        activities = facts["activities"]
        rows = activities[activities["field_name"] == field_name].dropna(subset=["date", "text"])
        entries = [
            NoteEntry(
                datetime_stamp=datetime.strptime(row["date"], "%d/%m/%Y %H:%M:%S"),
                user=row["user"] or "",
                note_type=row["field_label"] or default_label,
                content=row["text"],
            )
            for _, row in rows.iterrows()
        ]
        return sorted(entries, key=lambda e: e.datetime_stamp)

    def get_watchers(self, _tkt: Ticket) -> list[dict[str, str]]:
        """Return an empty watch list — `watch_list` is not in the HTML export.

        Overridden rather than inherited because the inherited version reaches for
        ``self.session``, which this class does not have. Returning empty is honest: the
        export genuinely carries no watch-list data, so this is "not recorded here" rather
        than "nobody is watching".
        """
        return []

    def get_assignee(self, tkt: Ticket) -> dict[str, str]:
        """Return the assignee for ``tkt`` extracted from the HTML.

        Parameters
        ----------
        tkt : Ticket
            The ticket to look up.

        Returns
        -------
        dict[str, str]
            Dict with ``"value"`` (sys_id) and ``"display_value"`` (name).
            Both are empty strings if the ticket is unassigned.
        """
        html_file = self._find_html_for_ticket(tkt)
        facts = extract_key_facts(html_file)
        return facts["assigned_to"]

    ## ---- Write no-ops ----

    def post_note(self, _tkt: Ticket, note: str = "", tool_name: str = "") -> None:
        """No-op — HTML source is read-only."""

    def post_comment(self, _tkt: Ticket, comment: str = "", tool_name: str = "") -> None:
        """No-op — HTML source is read-only.

        Deliberately does *not* honour `ALLOW_COMMENTS_ON_SN_TICKETS`. That flag exists to
        stop text reaching a researcher; this backend writes to nothing at all, so there is
        nothing to gate and no reason to make a read-only run fail.
        """

    def notify_with_comment(
        self,
        _tkt: Ticket,
        comment: str = "",
        tool_name: str = "",
        notify: str | list[str] | None = None,
    ) -> None:
        """No-op — HTML source is read-only.

        Cannot be inherited. The base implementation checks
        `ALLOW_COMMENTS_ON_SN_TICKETS` *itself*, before delegating, so inheriting it would
        make a read-only run start raising as soon as comments were disabled — for a
        backend that writes to nothing at all. Same reasoning as `post_comment`, one level
        up.
        """

    def add_watcher(self, _tkt: Ticket, _identifier: str = "") -> list[dict[str, str]]:
        """No-op — HTML source is read-only. Returns an empty watch list."""
        return []

    def remove_watcher(self, _tkt: Ticket, _sys_id: str = "") -> list[dict[str, str]]:
        """No-op — HTML source is read-only. Returns an empty watch list."""
        return []

    def _attempt_assign_to(self, _ticket: Ticket, _assignee: str) -> None:
        """No-op — HTML source is read-only."""

    def assign_to(self, _ticket: Ticket, _assignee: str) -> dict[str, str]:
        """No-op — HTML source is read-only. Returns an empty assignee dict."""
        return {"value": "", "display_value": ""}
