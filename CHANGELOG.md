# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- `TicketState` is renamed to `TicketStateFilter`. It selects *which tickets `get_tickets()` returns* — its members are `user_focus`, `all_open` and `all_including_closed`, none of which is a ticket state — so the old name described something it was not, and collided with the actual `state` field on a ticket. `rcpond.servicenow.TicketState` still resolves, with a `DeprecationWarning`, and will be removed in a future release.

### Added

- `ServiceNow.get_comments()` lists the additional comments on a ticket, the counterpart to `get_work_notes()`.
- `ALLOW_COMMENTS_ON_SN_TICKETS` in `rcpond.servicenow` gates customer-visible comments. Set it to False to stop rcpond commenting at all: `post_comment()` and `notify_with_comment()` then refuse with a `RuntimeError` rather than doing nothing quietly, so a caller is never told a comment was sent when it was not. Callers that want to carry on regardless — posting a work note instead, say — should check the flag and decide before calling.
- `HtmlServiceNow.get_comments()` reads comments from a downloaded HTML export, and `post_comment()` is a no-op there as the other write methods already are. Without these, the HTML backend raised `AttributeError` for both.
- `ServiceNow.get_watchers()`, `add_watcher()` and `remove_watcher()` manage a ticket's watch list. Everyone on it is emailed when a comment is posted, so this is how rcpond notifies anyone other than the requester; tagging a person with `@name` in the comment text does not notify them. A `watch_list` write replaces the field rather than appending to it, so each of these reads the list, changes it, writes the whole list back and re-reads to confirm nobody was lost — ServiceNow returns HTTP 200 for a write that silently discards an unrecognised user or drops existing watchers. `add_watcher()` accepts an email address or a sys_id; `remove_watcher()` takes a sys_id only. Adding an address that belongs to someone already watching succeeds and changes nothing: ServiceNow stores nothing in that case, which is indistinguishable from an address it does not recognise, so the two are told apart by resolving each existing watcher's sys_id back to an address. Those lookups run only when a write stored nothing, so the ordinary case costs no extra requests; where the lookup is unavailable both causes still raise, and the error says the list could not be checked rather than claiming which it was. Nothing calls these yet, and they are deliberately not behind `ALLOW_COMMENTS_ON_SN_TICKETS`: adding a watcher sends no mail by itself.
- `ServiceNow.notify_with_comment()` adds watchers to a ticket and then posts a comment, which is what causes them to be emailed. It is the supported way to notify anyone other than the requester, because the two underlying calls are order-dependent in a way their names do not suggest: ServiceNow mails the watch list as it stands when the comment is written, so commenting first produces a ticket that looks correct — watcher present, comment present — while the watcher was never told, and nothing afterwards reveals it. Both the `ALLOW_COMMENTS_ON_SN_TICKETS` gate and the watcher additions are checked before the first write, so a refusal leaves the ticket untouched rather than adding a watcher who is then mailed by the next human comment. A comment is permanent and customer-visible, so it is not posted at all if a named watcher could not be added. Nothing calls it yet.
- `HtmlServiceNow.get_watchers()` returns an empty list, and `add_watcher()`/`remove_watcher()`/`notify_with_comment()` are no-ops there, as the other write methods already are.
- `ServiceNow.post_comment()` posts an additional comment to a ticket. Unlike a work note, a comment is visible to the requester and notifies them. Nothing in rcpond calls it yet; it is plumbing for a later change that will post comments from within existing tools. Comments carry the same rcpond prefix as work notes, so the existing "was this processed by rcpond" and "has a human replied since" checks work across both journals.

## [0.4.1] - 2026-11-17

### Added

- `rcpond dump-tickets` writes every ticket of every registered type to a jsonl file, with `--output-file` and `--limit`. The file carries a header recording the instance, query, registry and timestamp; it is written at `schema_version` 1. A reader accepts only the `schema_version` it was built for, so this entry is how to find the rcpond version that can read a given dump.
- `rcpond login --force` discards cached tokens and authenticates from scratch. Without it, `login` can succeed from a cached token without checking the configured credentials.

### Fixed

- `analytics` no longer triggers a pandas deprecation warning when building the cross-type aggregate row. The row is now constructed directly instead of by assigning a label into a numeric column, which pandas 3.1 warns about and pandas 4 will reject.
- The OAuth token is now refreshed for each request rather than just once when the ServiceNow client is created. Previously, if a token expired part way through a long-running job such as `process-all`, the expired token kept being sent and every remaining request failed.

### Changed

- `find-related` no longer treats a shared finance code of `CORE` as evidence that two tickets are related. `CORE` is core funding rather than a project-specific code, so a large share of tickets carry it and matching on it linked tickets that had nothing else in common.
- The `html` extra now requires `pandas>=3.0` (previously `>=2.0`). The `analytics` tables were already failing on pandas 2.x, so the old floor did not reflect what the code supports.
- A rejected token request now names the settings to check and warns that a shell may have altered the secret. The original error is preserved.
- Surrounding quotes are now stripped from environment variables as well as config files, so the same text means the same thing in both.

### Documentation

- Secrets set by `source`-ing a file must use **single** quotes: double quotes let the shell expand `$`, backticks and `\`, silently altering the value. `--env-file` is unaffected.

## [0.4.0] - 2026-09-28

### Summary of changes

This release lets RCPond run unattended as a ServiceNow service account, makes the kind of ticket it is working on explicit, and adds reporting on how it has been performing:

- **Machine-to-machine authentication.** RCPond can authenticate as a ServiceNow service account using OAuth Client Credentials, so a bot or CI job no longer needs a shared, indefinitely valid subscription key. Its actions are attributed to a named account, its tokens are short-lived, and access can be revoked centrally without redeploying anything.
- **Ticket types are explicit.** Commands that act on tickets take `--ticket-type` (defaulting to `compute_allocation_request`) and read that type's rules, email templates and ServiceNow query from the type's own config file. RCPond also checks that the tickets it fetched really are of that type, rather than quietly applying one type's rules to another's ticket.

### Added

- `servicenow.ticket_type_key()`: resolves a ticket to its `_TICKET_TYPES` registry key via `MATCH_CRITERIA` (now also used by `get_full_ticket`'s dispatch).
- Note-classification and timing helpers on `Ticket`: `rcpond_note_count()`, `manual_note_count()`, `has_subsequent_manual_interaction()`, `first_rcpond_note_datetime()`, `first_manual_note_datetime()`, `is_closed()`, `resolution_datetime()`, and `opened_datetime()`.
- OAuth 2.0 **Client Credentials** authentication, for non-interactive machine-to-machine use (bots, scripts, CI). RCPond authenticates as a ServiceNow service account, giving the bot a real identity in ServiceNow, short-lived access tokens and central revocation, instead of an indefinitely valid shared subscription key.
  - New `RCPOND_SERVICENOW_AUTH_MODE` / `--servicenow-auth-mode` selects between `auto` (default), `token`, `oauth_user` and `oauth_client_credentials`. `auto` resolves to `oauth_user` when client credentials are set and `token` otherwise, so existing configurations behave exactly as before. `oauth_client_credentials` is never selected automatically: it shares its config fields with the browser flow, so it must be requested explicitly.
  - Needs only the client credentials and `RCPOND_SERVICENOW_OAUTH_TOKEN_URL`. The redirect port and authorisation URL are unused, and the scope is optional — it need not include `openid`, as there is no end user to identify.
  - Tokens are held in memory for the life of the process, keyed by client ID, and never written to the on-disk token cache. That cache has no notion of which principal it belongs to, so sharing it would let a bot and an interactive user on one host act as each other. There is no refresh step: the grant issues no refresh token, and expiry is re-checked on every call so long-running bots do not fail part-way through.
  - `rcpond login` is not required in this mode; running it verifies the credentials. `rcpond whoami` now reports the auth mode alongside the identity, and says when that identity is a service account rather than your own user.
- `--servicenow-client-secret` help now warns that a secret given on the command line is visible in the process list, and points to the environment variable instead.
- `--ticket-type` is now accepted by every command that acts on tickets of a single type: `display-ticket`, `browse-ticket`, `find-related` and `process-ticket` alongside the existing `process-next` and `process-all`. Those four previously had no way to reach a per-ticket-type config, so they could not be used with rules and templates declared only in `ticket_types/*.config`.
- RCPond now verifies that every ticket it fetches really is of the ticket type it is applying rules and templates for, and aborts naming the offending tickets if not. Because `--ticket-type` defaults rather than being required, a mismatch would otherwise be silent: a ticket of another type would be reviewed against the wrong rules and answered from the wrong email templates. A ticket matching no registered type aborts too — that means the ServiceNow query and the ticket type registry disagree, and skipping it would quietly under-process a batch. Commands that legitimately span types are unaffected.
- `analytics` subcommand (**work in progress** — see Notes): generates a markdown report (written to stdout) summarising RCPond performance across all tickets, per ticket type. Notes authored by the automated `System` user (e.g. auto-close comments) are treated as automated, not manual.
  - Stage 1 (processing mix): total tickets, tickets processed by RCPond, tickets processed manually (without RCPond), and RCPond tickets that had a subsequent manual interaction.
  - Stage 2 (distributions and time intervals): distribution of RCPond and manual interactions per ticket; and time intervals (in days, summarised as n/median/mean/min/max) for creation→first RCPond, creation→first manual, creation→resolution, and first RCPond→resolution. Resolution time for closed/resolved/cancelled tickets is taken from the final note (falling back to the open date); open tickets have no resolution interval.
  - Stage 3 (trends over time): a `--period {month,quarter,year}` option (default quarter) adds per-period trend tables — the processing-mix counts plus median resolution time — bucketed by each ticket's creation date.
  - Analytics is computed on a pandas DataFrame (one row per ticket) and rendered with `tabulate`; both are part of the `html` optional dependency group, which now also gates the `analytics` subcommand.

### Changed

- The API gateway subscription key and the OAuth bearer token are now independent: `RCPOND_SERVICENOW_TOKEN` is sent whenever it is set, in any auth mode. Previously the two were mutually exclusive, so a deployment whose gateway required both could not be configured.
- Ticket filtering now keys on whether a human user is behind the session rather than on whether OAuth is in use. A Client Credentials session is OAuth-authenticated but is a bot, and sees exactly what static token auth sees; behaviour for existing token and interactive users is unchanged.
- `assign_to_me()` remains restricted to the interactive flow. The service account identity does resolve correctly under Client Credentials, so this is a product decision — assigning tickets to the bot is not believed to be a useful ServiceNow workflow — rather than a technical limitation. Under review.
- `Config.rules_path`, `Config.system_prompt_template_path` and `Config.email_templates_dir` are now typed `Path | None`. They are `None` only when the config was built with `require_rules_and_templates=False`; for every other caller they are set exactly as before. Code reading them directly must handle (or assert away) the `None` case.
- `--ticket-type` is no longer required on `process-next` and `process-all`: it defaults to `compute_allocation_request`. Passing it explicitly behaves exactly as before, but `rcpond process-next` now runs instead of erroring. The default is a fixed, named type rather than "whichever type happens to be registered", so it will not change meaning when further ticket types are added.
- `.env` files may now quote values, and a matched pair of surrounding single or double quotes is stripped. This lets one file serve both `--env-file` and `set -a; source .env; set +a`: the shell needs quotes around any value containing a space — `RCPOND_SERVICENOW_QUERY` and an `openid`-bearing `RCPOND_SERVICENOW_OAUTH_SCOPE` both do — while previously the quotes would have been read as part of the value. Unquoted and unbalanced values are unaffected.

### Fixed

- Blank `RCPOND_*` environment variables are treated as unset, so required values produce a clear missing-configuration error instead of propagating empty strings.
- A Client Credentials session no longer reads the interactive user's cached `id_token`. Only the browser-based flow ever writes the on-disk cache, so it holds the tokens of whoever last completed a browser login on that host — not necessarily the person or process running the current command. A bot sharing the host could therefore have adopted that person's identity.
- `docs/configuration.md` gave `RCPOND_SERVICENOW_OAUTH_SCOPE=workspace` in its examples, which fails validation: the interactive flow requires `openid` in the scope to obtain an `id_token`.
- `rcpond login` and `rcpond whoami` no longer require `RCPOND_RULES_PATH` and `RCPOND_EMAIL_TEMPLATES_DIR`. Both commands only authenticate and never read the rules or the email templates, but `Config` validated every field for every command — so once those values were declared solely in a per-ticket-type config, which neither command can reach (they take no `--ticket-type`), both failed with `Missing required configuration: rules_path, email_templates_dir`. `Config` gains a `require_rules_and_templates` flag, defaulting to strict, which only these two commands set. Other commands that read no rules or templates are unaffected by this change and are addressed by the per-ticket-type work.

### Notes

- **`analytics` is work in progress and was not brought into the ticket-type work.** It already groups its results per ticket type, derived from each ticket rather than from configuration, but it takes no `--ticket-type` and cannot reach a per-ticket-type config. Consequently it fails at startup with `Missing required configuration: rules_path, email_templates_dir` when those values are declared *only* in `ticket_types/*.config`. It can be run by setting these values globally, in `default.config` or the environment. A more ergonomic solution is deferred until a later date.
- The `analytics --refresh` flag is accepted but currently has no effect: a single bulk fetch is sufficient for the implemented metrics, so the ticket-history cache described in the design is deferred until a later stage needs per-ticket fetches.
- Outcome-classification metrics (a later stage) rely on the work-note tool-name prefix; tickets processed before that prefix was deployed will fall into an "unknown outcome" category.
- The ticket-type check compares each ticket's `short_description` against the registry's match criteria. `short_description` is free text that a ServiceNow administrator can reword at any time, so a reworded description will stop tickets matching and abort commands that previously worked. The fix is to update the match criteria; the alternative — carrying on with the wrong rules — is worse. Only one ticket type is registered so far, so a mismatch currently reports "matches no registered type" rather than naming the type it did match.

## [0.3.0] - 2026-06-24

### Summary of changes

This release enables RCPond to consider a project's full history when reviewing a ticket, and gives reviewers more control over when it acts:

- **Related ticket history.** When a ticket looks like part of a longer-running project, RCPond now finds the related tickets — matching on finance code, project title, the people involved, or Azure subscription — and takes their full history into account (including closed and resolved tickets) before drafting a response.
- **New `find-related` command.** Lists the tickets RCPond considers related to a given ticket and shows why each one matched, so the matching can be checked and tuned.
- **Control over re-commenting.** A new `--reply-mode` option (`cautious`, `default`, `always`) controls when RCPond skips a ticket it has already handled, so it doesn't repeat itself or talk over a colleague.

### Added

- `--reply-mode {cautious|default|always}` option for the `process-next`, `process-ticket`, and `process-all` subcommands, controlling when rcpond skips a ticket based on prior activity.
- Backward compatibility alias `rcpond.servicenow.FullTicket` for the renamed `ComputeAllocationRequestTicket` class.
- Per-ticket-type configuration: create `$XDG_CONFIG_HOME/rcpond/ticket_types/{key}.config` with `RCPOND_RULES_PATH`, `RCPOND_EMAIL_TEMPLATES_DIR`, and `RCPOND_SERVICENOW_QUERY` to configure a ticket type. The key must match an entry in the `_TICKET_TYPES` registry.
- `--ticket-type <key>` mandatory flag on `process-next` and `process-all` to specify which ticket type to process in batch commands.
- `RCPOND_SERVICENOW_QUERY` config value replaces the previously hardcoded ServiceNow query filter; falls back to the built-in default when not set.
- `find-related` subcommand: given a ticket number, lists all related tickets and which heuristic matched (finance code, PI email, PMU email, shared user email, similar project title, Azure subscription ID). Searches across all ticket states including closed and resolved.
- `TicketState` enum (`user_focus` / `all_open` / `all_including_closed`) replaces the `long_list: bool` parameter on `ServiceNow.get_tickets()`.
- `get_ticket()` now searches across all ticket states (including closed/resolved/cancelled), so that ticket numbers extracted from text fields are always resolvable.
- `combine_ticket_history` tool: a non-terminal tool the LLM can call to find related historical tickets, combine their key fields and full note history into a deterministic, audit-ready block, post it to the current ticket as an audit work note, and feed it back as context for the LLM's next turn.

### Changed

- Renamed ticket dataclass `FullTicket` to `ComputeAllocationRequestTicket` across code and docs.
- `--dry-run` now drives the full agentic loop: non-terminal tools (e.g. `combine_ticket_history`) execute read-only and feed their result back to the LLM, instead of the loop stopping at the first tool call. Each tool's `execute()` takes a `dry_run` flag and suppresses its own ServiceNow writes, so `_process_ticket` no longer special-cases dry runs.

### Deprecated

- `rcpond.servicenow.FullTicket` is deprecated and will be removed in a future release; use `ComputeAllocationRequestTicket` instead. Accessing `FullTicket` now emits a `DeprecationWarning`.

## [0.2.0] - 2026-05-27

### Added

- Ticket filtering: only unassigned tickets with a meaningful short description are returned by
  default; `--long-list` disables the filter.
- Email template files whose filenames begin with `_` (e.g. `_sign_off.j2`) are now treated as
  Jinja2 *partials*. They are excluded from the LLM's list of selectable templates but remain
  available to the Jinja renderer via `{% include %}`. Variables declared inside partials are
  still surfaced to the LLM as required parameters.

## [0.1.3] - 2026-05-18

### Added

- `browse-ticket` subcommand: opens a ticket in the default browser.
- `whoami` subcommand: shows the identity of the currently authenticated OAuth user.
- `--env-file` flag as a self-contained alternative to the default XDG config file (mutually
  exclusive with `~/.config/rcpond/default.config`).
- `comments` field on tickets (in addition to `work_notes`).
- Ticket idempotency: `process-next`, `process-ticket`, and `process-all` skip tickets that
  rcpond has already acted on (identified by a prefix on all rcpond-generated work notes).
- Race-condition guard: ticket state is re-checked after the LLM has finished to avoid acting
  on a ticket that was concurrently updated by another user.

## [0.1.2] - 2026-04-28

### Added

- `assigned_to` and `state` fields on tickets.
- Work note prefix on all rcpond-generated notes, used to identify prior rcpond activity.

## [0.1.1] - 2026-04-17

No functional changes — version bump only.

## [0.1.0] - 2026-04-17

### Added

- Core CLI built with [Typer](https://typer.tiangolo.com/), exposing the following subcommands:
  `login`, `display-all`, `display-ticket`, `process-next`, `process-ticket`, `process-all`,
  and `evaluate-all`.
- ServiceNow API client for fetching and updating HPC/cloud access request tickets.
- LLM integration via an OpenAI-compatible chat completions API (tool/function-calling support).
- OAuth 2.0 authentication (Authorization Code + PKCE flow) with browser-based login and local
  token caching under `$XDG_CACHE_HOME/rcpond/tokens.json`.
- Static subscription-key authentication as a simpler alternative to OAuth.
- Configuration loading from XDG config file (`~/.config/rcpond/default.config`), environment
  variables prefixed `RCPOND_`, and CLI flags — in increasing order of precedence.
- Rules file and system-prompt template support (`RCPOND_RULES_PATH`,
  `RCPOND_SYSTEM_PROMPT_TEMPLATE_PATH`).
- Email template system using Jinja2 (`.j2` files), with `ticket.*` fields resolved
  deterministically and all other variables generated by the LLM.
- `evaluate-all` subcommand: evaluates LLM performance against a directory of pre-downloaded
  HTML ticket files, with support for multiple runs per ticket for majority-vote analysis.
- `--dry-run` flag for `process-next`, `process-ticket`, and `process-all`: shows what rcpond
  would do without actually posting to ServiceNow.
- `--yes-i-am-sure` confirmation flag required for `process-all`.
- Read the Docs documentation site with MkDocs, including a configuration guide, API reference,
  and quick-start.

[Unreleased]: https://github.com/alan-turing-institute/rcpond/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/alan-turing-institute/rcpond/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/alan-turing-institute/rcpond/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/alan-turing-institute/rcpond/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/alan-turing-institute/rcpond/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/alan-turing-institute/rcpond/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/alan-turing-institute/rcpond/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/alan-turing-institute/rcpond/releases/tag/v0.1.0
