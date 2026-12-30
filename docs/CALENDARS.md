# Calendar integration

Four tiers, all provider-agnostic at the data-model level.

## 1. iCalendar (works everywhere: Apple Calendar/iOS, Outlook, Thunderbird, Google "from URL")

| URL | what |
|---|---|
| `GET /boards/<slug>/tasks/<id>.ics` | one task |
| `GET /boards/<slug>/export.ics?include_done=0&start=YYYY-MM-DD&end=YYYY-MM-DD` | board (optionally a date range) |
| `GET /boards/<slug>/plan.ics?ids=…&window=…` | the planner's sequential schedule starting now |
| `GET /calendar/feed/<token>.ics` | subscription feed (unauthenticated; the 256-bit token is the credential) |

Mapping (`app/calendars/ics.py`): a task with a date-only due becomes an
all-day `VEVENT`; date+time due becomes a timed `VEVENT` ending at the due
time and lasting `estimate_min`; tasks without a due date are `VTODO`s. UIDs
are stable (`task-<uuid>@flowboard.fyi`) so re-imports update rather than
duplicate. `SEQUENCE` increases with `updated_at`.

Feeds: Settings → Calendars → *Create feed* per board. Only the SHA-256 of the
token is stored; rotate or revoke at any time. The feed URL contains no user or
board id. Refresh hint is 30 min (`REFRESH-INTERVAL`).

## 2. Google Calendar (OAuth 2.0 + PKCE)

Setup (operator, once):
1. Google Cloud console → APIs & Services → enable **Google Calendar API**.
2. OAuth consent screen (external, add yourself as test user until verified).
3. Credentials → OAuth client ID → *Web application* → authorised redirect URI
   `https://flowboard.fyi/calendar/connect/google/callback`.
4. Put `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` in `.env`, restart.

Scopes requested: `https://www.googleapis.com/auth/calendar.events` and
`https://www.googleapis.com/auth/calendar.readonly`. They are defined once in
`app.calendars.providers.GOOGLE_CALENDAR_SCOPES`; no Google OpenID/profile
scope is requested. The account label is derived from the Calendar API's
primary calendar where available. No password is ever asked for.

## 3. Microsoft 365 / Outlook (Microsoft Graph)

1. entra.microsoft.com → App registrations → New → *Web* redirect URI
   `https://flowboard.fyi/calendar/connect/microsoft/callback`.
2. API permissions (delegated): `Calendars.ReadWrite`, `User.Read`,
   `offline_access`. Grant consent as needed.
3. Certificates & secrets → client secret → `.env`
   (`MICROSOFT_CLIENT_ID`, `MICROSOFT_CLIENT_SECRET`, `MICROSOFT_TENANT_ID=common`
   for personal + work accounts, or your tenant id).

## 4. CalDAV (mailcow / SOGo)

CalDAV is a user-owned provider, not a hardcoded TG11/mailcow endpoint. Open
Settings → Calendars → **Connect CalDAV (mailcow / SOGo)** and enter the HTTPS
server URL, username, and a server-supported app-specific/delegated secret when
available. The optional calendar URL can be copied from SOGo's calendar details;
leave it blank to use CalDAV principal and calendar-home-set discovery.

Use **Test connection** before saving. Flowboard stores the CalDAV username and
secret only inside the existing AES-GCM encrypted `CalendarConnection.token_blob`;
the secret is never returned to the browser or written to logs. Disconnecting
deletes the local secret, calendar metadata, and busy cache. If the server does
not provide delegated/app-specific credentials, ask the mail administrator for
the least-privileged supported option rather than pasting a mailbox password
into chat or another service.

**Reading.** Flowboard lists calendars and reads bounded busy intervals for the
selected calendar. HTTPS certificate validation is mandatory, public-service
connections reject private/link-local/metadata addresses and unsafe ports, and
redirects are revalidated. The login is only ever sent to the server the user
entered (or the server in the optional calendar URL); a redirect or link to any
other server is refused. Availability works for the full planning range, and
expanding repeating events has a time limit. All-day events and times without a
zone are read in the user's own time zone. Not understood: a change made to "this and
all future" dates inside one repeating event (`RANGE=THISANDFUTURE`), and zone names
that are neither IANA names nor defined in the event; the second makes the whole
calendar's availability fail rather than guess.

**Writing (2.8).** Off until the user allows it, with the checkbox when connecting
or *Allow adding events* in Settings → Calendars. The choice is stored in
`CalendarConnection.scopes` (`caldav read-only` / `caldav read-write`), so
connections made before 2.8 stay read-only.

* Create: `GET` first, then `PUT <calendar>/flowboard-<task id>-<connection>.ics` with
  `If-None-Match: *`. The name is fixed, so a retry after a lost reply updates the
  first event instead of adding a second. If no reply comes, the event is looked up
  once before the user is told that it failed.
* Update and delete: `GET` the event, then `PUT`/`DELETE` with `If-Match`, once more
  if it changed in between. Without a strong `ETag` (from the reply, else the
  `getetag` property) nothing is changed. Only the title, notes and time are replaced; reminders
  and other additions are kept.
* An event that now repeats or has guests is left alone, because a server may email
  guests about changes. The link stops updating and says why.
* Times are sent in UTC. Events are marked free (`TRANSP:TRANSPARENT`) so that the
  planner does not count a task and its event.
* `PUT`/`DELETE` follow only 307/308 redirects.
* SOGo (tested with 5.12.4) checks `If-Match` on `PUT`, but ignores `If-None-Match`, and
  `If-Match` on `DELETE`. The `GET` before each request covers this, except for a change
  made in the moment between the two.
* A 403 is reported as a calendar that cannot be changed, not as a bad login.

Not supported: showing or editing other events, turning events into tasks, and
repeating events.

## Data model (`app/models/calendar.py`)

* `CalendarConnection` — user, provider, account email/id, **encrypted token
  blob** (AES-GCM, AAD `calendar-token:<user>:<provider>`), scopes, target
  calendar, cached calendar list, status.
* `CalendarEventLink` — task ↔ (connection, external calendar id, external
  event id), `sync_status` (synced/pending/syncing/error/orphaned), `sync_direction`
  (`push`), `last_synced_at`, `last_error`, content `fingerprint`.
* `CalendarFeedToken` — board, user, token hash, prefix, revoked_at.

## Behaviour (deliberately one-way)

1. **Add to calendar**: on a dated task, choose a connection and click
   *+ Calendar* → event created, link stored. *Remove from …* deletes the event and
   the link, and keeps the task.
2. **Updates**: every route that changes tasks (edits, planned day, auto-schedule,
   rollover, assignment, assistant changes…) calls `links.queue_board_sync` once.
   It marks out-of-date links `pending`; `links.sync_links` updates the calendars
   after the response is sent. A link is out of date when the hash of the event it
   would send differs from its `fingerprint`, so unchanged events make no API calls.
   Errors are recorded on the link, shown as a red 📅 tag on the next refresh, and
   retried at the next change to the board; they never block the UI. A link left
   unfinished by a restart is picked up when an editor next opens the board.
3. Removing the due date and planned day deletes the external event and marks the
   link `orphaned`; giving the task a date again creates a new event. An event the
   user deleted in the calendar is not recreated until they press *+ Calendar*.
   Deleting tasks (one, all, or through the assistant) deletes their events; if that
   fails, the board's activity log says so. Disconnecting an account **keeps** events
   already in the calendar.
   On shared boards an event belongs to whoever added it: it uses their connection
   and time zone whoever edits the task, and stops updating if they leave the board.
4. Events themselves never flow back into Flowboard as tasks (no two-way sync),
   but since 2.2 their **busy time does** feed scheduling — read-only, below.

## Busy time → capacity (2.2)

`app/calendars/busy.py` asks each enabled connection for the intervals the
account is busy in across the scheduling horizon and subtracts the minutes that
fall inside each day's working window from that day's limit, so auto-scheduling
plans around meetings instead of on top of them.

* Google: `POST /freeBusy` for the target calendar (or `primary`).
* Microsoft: `GET /me/calendarView` with `Prefer: outlook.timezone="UTC"`,
  skipping all-day events and anything marked *free* / *working elsewhere*.
  Both use scopes the connection already holds — no re-consent.
* Cached per connection for 15 minutes (`busy_cache_json`, `busy_fetched_at`).
* Switchable per connection (Settings → Calendars) and account-wide
  (Settings → Schedule); switching it off also drops that connection's cache.
* Every failure is silent: no connection, expired token or provider outage all
  mean "no busy information", i.e. the full declared capacity.

Only free/busy windows are read — never titles, attendees or descriptions.

Adding a provider: subclass `CalendarProvider` in
`app/calendars/providers.py` (authorize_url / exchange_code / refresh /
account_info / list_calendars / create_event / update_event / delete_event,
optionally `free_busy`) and add it to `CALENDAR_PROVIDERS`. Nothing else
changes; a provider without `free_busy` simply contributes no busy time.
