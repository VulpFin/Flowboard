# Changelog

## Unreleased

* **Repeating tasks.** A task can repeat daily, Monday to Friday, weekly on chosen days, or monthly, and every 2, 3 or more of those. When you mark it done, the next one appears with its new date, and the finished one stays in your history. Missed days don't pile up, *Undo* takes the next one back, and *Skip this one* moves on without marking it done. Plan and Auto-schedule keep a repeating task for its own day, a task in your calendar gets a new event each time, and the assistant can set repeats too. `app.cli add-task` has a new `--repeat` option.
* **Due today is no longer overdue.** A task with a due date and no time now counts as overdue from the next day on, and a due time is compared with the clock in your own time zone. Before, a task turned overdue at the very start of its due day, in UTC.
* **Limits on failed sign-ins.** After 10 wrong passwords for one account from the same address, Flowboard refuses more for 15 minutes. Wider limits cover one address trying many accounts, and many addresses trying one account. Resetting your password lifts the limit on your account, and signing in with TG11 is not affected.
* **Visitor addresses can no longer be faked.** Address blocks, session records and the support form's hourly limit now use the address the server itself saw, not one the visitor can send.
* **More accurate CalDAV busy time.** A repeating all-day event with an end date, which is how SOGo saves one, now counts on every day instead of only the first. All-day events, and events with no time zone, now block the hours of your own day; before, they were read as UTC and could spill into the day before or after. Choosing another calendar takes effect at once instead of after up to 15 minutes.
* **Your changes survive a lost connection.** If the connection drops while a task is being added to a CalDAV calendar, Flowboard checks whether the event arrived before it reports a problem. Adding it again no longer replaces what you have added to the event in SOGo.
* **Search tasks across all your boards.** The 🔍 button at the top finds tasks by words in the title, description, instructions or tags, and can narrow them by board, due date, tag, open or done, and assigned to you. Choosing an open task opens its card on the board; a finished one can be reopened from the results. Search covers only boards you belong to.
* **Planning follows your own day.** Rollover, Auto-schedule, the Schedule page, *Plan .ics* and the assistant now use the date and time in your time zone. Before, they used UTC: in the Americas, opening a board in the evening moved that day's unfinished tasks to tomorrow, and in Asia and Australia a morning's planning could start on yesterday. Auto-schedule also no longer picks an hour of today that has already passed. On a shared board, a task keeps the day of the person it belongs to, whoever opens the board or completes it.
* **Mistyped due dates are refused.** A date that doesn't exist, such as 2027-02-31, or one written another way now gets a message, and what you typed stays in the form. Before, the task was saved without its due date, and a repeating task got a different one.

## 2.8.0 — 2026-12-30

* **Add tasks to CalDAV calendars.** *+ Calendar* now works with CalDAV calendars such as mailcow/SOGo, and the event follows the task when it changes. Existing CalDAV connections stay read-only until you press *Allow adding events* in Settings → Calendars. Flowboard changes only events it made, keeps reminders you add to them, and leaves an event alone once it repeats or has guests.
* **Remove from calendar.** A task that is in your calendar now has a button that deletes the event and keeps the task.
* **Calendar events follow the schedule.** Setting a day, auto-scheduling, rollover, assigning, AI re-evaluation and approved assistant changes now update events already added to Google or Microsoft calendars. Before, only editing a task did. Updates are sent after the page responds, so a slow calendar no longer holds it up.
* **No more leftover events.** Clearing a board, or letting the assistant delete a task, now removes the events those tasks had. If an event can't be removed, the board's activity log says so. Giving a task a date again after removing it creates a new event instead of failing, and an event you deleted in your calendar stays deleted until you press + Calendar.
* **Shared boards and calendars.** Deleting a task that another member had added to their calendar no longer fails, their events keep their own time zone whoever edits the task, and events stop updating for someone who leaves the board.

## 2.7.2 — 2026-12-26

* **More accurate CalDAV busy time.** Extra dates added to a repeating event now count, custom time zones defined inside a calendar are understood, and very frequent events are no longer cut off after 500. A calendar Flowboard can't read correctly is refused instead of giving wrong times.
* **Safer CalDAV connections.** Flowboard connects only to the exact address it has checked, and stops reading a reply that is too large or too slow.
* **Undo restores the task's previous time.** Undoing a completion made with the focus timer now also puts back the earlier recorded time, and answers can no longer be saved for a completion that was undone.

## 2.7.1 — 2026-12-26

* **Safer CalDAV sign-in.** Flowboard now sends a CalDAV login only to the server you entered. If that server points to a different one, the connection stops with an explanation instead of passing the login along.
* **More accurate CalDAV busy time.** Moved or cancelled dates of a repeating event no longer keep the original time blocked, events with no end time no longer block a whole day, and planning ranges longer than 31 days now include the calendar. Repeating events that take too long to work out can no longer hang a request.
* **More reliable Undo.** Undo now confirms that the task is open again, removes any answers you saved about that completion, and can no longer take away an earlier completion if it is pressed twice.
* **`app.cli add-task` picks the right board.** Your own board always wins over a shared one with the same name, and boards you can only view are refused.

## 2.7.0 — 2026-11-01

* **Venice AI and Kyrune providers.** Members can now connect Venice AI and Kyrune through the encrypted AI credential store, discover their available models, and use them in the assistant and enrichment features.
* **TG11 AI vault sync.** The new providers are included when syncing credentials through the trusted tg11.ai vault integration.

## 2.6.9 — 2026-11-01

* **Read-only CalDAV calendars.** Added user-owned CalDAV/SOGo discovery, encrypted credentials, calendar selection, bounded busy-time availability, SSRF/TLS protections, and a test-connection flow. Remote event writes remain disabled for the Phase 1 provider.

## 2.6.8 — 2026-10-26

* **Undo an accidental completion.** The reflection panel that appears after Done now carries an Undo button, and every board has a "Recently completed" shelf at the foot listing the last few closed tasks, each with its own Undo. Reopening this way also gives back the completion that Done counted, so a mis-click no longer inflates the calibration profile. Previously a completed task was filtered out of every column with no route back.
* **`app.cli add-task`.** Agents and scripts on the host can add tasks through the same pipeline the web UI uses - validation, inferred contexts, dependency resolution and activity logging all apply. Agent-added tasks are owned by the board owner but flagged `ai_generated`, and the activity log records which agent added them.

## 2.6.7 — 2026-10-08

* **Optional ad-campaign attribution, off by default.** An operator can now enable a privacy-preserving way to see which advertising brought in new members. When it is enabled, arriving through a tracked link stores only the campaign number in a first-party cookie for 30 days, and creating an account then reports that number to the operator's own server as one signup. No user, device or IP identifier is stored or sent, no third-party tracking pixels are involved, and nothing happens unless both `FLOWBOARD_ADS_URL` and `FLOWBOARD_ADS_TOKEN` are configured, so self-hosted copies do nothing by default. The hosted flowboard.fyi has it enabled.

## 2.6.6 — 2026-09-28

* **Product tour on the home page.** A tabbed, auto-playing tour now sits between the integration sections and "Privacy and control": creating a board, adding tasks, planning a day, linking an AI provider, reviewing AI proposals, and adding a task to a calendar. It uses screenshots of a demo account with sample data only. Autoplay pauses on hover, focus, when off-screen, and never runs for visitors who prefer reduced motion; the tabs are keyboard-navigable, and without JavaScript the first frame of every topic is shown in order.

## 2.6.5 — 2026-09-27

* **Shareable public sections.** Every heading on Flowboard's prose pages now receives a stable URL fragment and works as a link. Hover or focus a heading to reveal its link marker; opening or sharing that URL scrolls directly to the section.

## 2.6.4 — 2026-09-27

* **Explicit Google data disclosure.** The privacy policy now separately identifies Google Calendar data accessed, the requested calendar features it provides, the limited user-directed derived busy-time disclosure to a selected AI provider, storage and deletion, and the prohibition on selling Google data or training generalized AI models.

## 2.6.3 — 2026-09-17

* **Calendar time clarity.** “Show availability” now identifies the selected calendar and renders its busy windows in the member's configured timezone rather than raw UTC. A task placed by Flowboard's scheduler can also be added to a calendar: a scheduled time becomes a timed event for the task estimate, while a scheduled day without a time becomes an all-day event.
* **Search discovery basics.** Public product and policy pages now supply canonical URLs, descriptions, and crawler directives. `/robots.txt` advertises `/sitemap.xml`, which lists the stable public pages for Google Search Console and other search engines.

## 2.6.2 — 2026-09-17

* **Only text-chat models reach the planner.** Model pickers and saved defaults now exclude embeddings, audio/speech, image, video, and Computer Use-only models. The resolver independently rejects an incompatible saved or per-request model reference, so an obsolete setting cannot send a planning request to Gemini Computer Use. The assistant picker now identifies whether its effective default comes from a board override, account default, or provider default.

## 2.6.1 — 2026-09-17

* **Step-up protection for permanent deletion.** A recoverably deleted account can be permanently purged only after the staff operator completes a fresh TG11 `prompt=login` flow, including TG11 MFA where that account requires it. The approval is attached to that exact target account and expires after 15 minutes; the final form also requires the target email as a deliberate confirmation.

## 2.6.0 — 2026-09-17

* **Recovery and incident controls.** New staff tools can force an account to sign out on every device, place an account into recoverable deletion, restore accounts, boards, and post-release AI credentials, and maintain an operator audit trail without exposing secrets. Future board and AI credential removals are soft deletions; historic hard deletes still require restoration from a verified backup.
* **Application abuse blocks.** Staff can block an exact IPv4/IPv6 address or CIDR range before requests reach the app, retain a reason, and revoke the block when the incident closes. The current operator cannot accidentally block their own address or the whole Internet.

## 2.5.2 — 2026-09-16

* **Staff account administration.** Active staff can now use `/admin` to find accounts, inspect non-sensitive account and linked-identity metadata, activate or suspend accounts, mark an address verified, and grant or revoke staff access. The interface never displays password hashes, active sessions, API keys, calendar credentials, or OAuth tokens. It also protects an administrator from changing their own staff/sign-in status and protects the last active staff account from being removed.

## 2.5.1 — 2026-09-16

* **A public front door.** The root route now explains what Flowboard is to signed-out visitors instead of redirecting them to a board. Signed-in members see a practical home with their recent boards, calendar connections, and quick links.
* **OAuth verification information.** Privacy, Terms, Third-Party Services, and an OAuth reviewer guide are reachable without an account. The Google Calendar connection flow explains its purpose before sending anyone to Google.
* **Narrower Google access.** Google Calendar now requests only `calendar.readonly` and `calendar.events`. Flowboard uses calendar lists and free/busy intervals to plan around occupied time, and creates/updates/deletes events only when a user acts on a Flowboard task.
* **Clearer data handling.** The public policy now documents encrypted calendar credentials, 15-minute availability caching, disconnect behavior, Google Limited Use, and the fact that calendar event content is not sent to AI providers. An assistant scheduling request can include only derived daily busy-minute totals.
* **Disconnect and deployment reliability.** Disconnecting Google makes a best-effort token revocation request before removing local credentials. The deploy script waits for the app to become ready instead of treating worker startup as a failed health check.

## 2.5.0 — 2026-09-14

* **The pages a service owes its users.** `/about`, `/terms`, `/privacy`, `/guidelines`, `/faq`, `/status` and `/changelog` join the existing `/support`, all linked from the footer of every page. They render without touching the database (except the one live check on `/status`), so they answer even when the rest of the application is having a bad day.
* **`/status`** reports a summary — the app is serving, the database answers — and says plainly what it cannot tell you: an outage at your own AI or calendar provider shows up on the action you tried, not here.
* **`/changelog`** renders this file, so a release note reaches users without being copied into a template by hand.
* Policy pages carry an effective date and a version in one shared partial, so updating them is one edit rather than seven.

## 2.4.1 — 2026-09-14

* **The assistant stays inside its panel.** The model picker used to size itself to its longest option, so a name like *Gemini 2.5 Computer Use Preview 10-2025 (fast, vision)* pushed the select past the edge of the 380px sidebar. It now takes the width it is given.
* **The model badge tells the truth.** The badge beside *Assistant* showed the raw `provider:model` ref and never changed, so it could disagree with the picker about what a request would actually use. It now shows the model's name (the ref moves to the tooltip), follows the picker, and the picker starts on the account default on every load instead of on whatever the browser restored.
* **An unplanned board no longer shows an empty panel the height of a real plan** — empty, it is one quiet line; once a plan arrives it becomes an ordinary panel.
* Column headers keep their task count beside the name instead of letting a long context name wrap it onto its own line.

## 2.4.0 — 2026-09-12

* **"Assigned to you" in the morning digest.** Tasks now remember when they were assigned and by whom (`assigned_at` / `assigned_by_id`, stamped in `tasks.update_task`, so the board UI and the assistant both feed it). The digest opens with what somebody else put on your plate since the last one — *"2 tasks were assigned to you on Launch by Priya"* — in the plain digest, in the AI briefing and in the subject line. Self-assignments are not reported; the window is the previous digest (24 h for a first one, never more than a week); and a new assignment on its own is enough to send an *only when something is due* digest.
* **Contact support.** Every page's footer links to `/support`: a category, your message, and an email address to reply to. It works signed out — the person who cannot sign in is the one who most needs it — and attaches the version, the page you came from and your browser automatically. The report is emailed to `FLOWBOARD_SUPPORT_EMAIL` (default: the `EMAIL_FROM` address) with your address in `Reply-To`. CSRF, a honeypot, CR/LF-stripped headers, length caps and an hourly limit per user or client IP (`FLOWBOARD_SUPPORT_MAX_PER_HOUR`, default 5) keep the open endpoint boring.
* **`python -m app.cli backup`** — a real backup. The database runs in WAL mode, so copying `flowboard.sqlite3` alone can miss everything still in `-wal`: on the server the main file was a whole migration behind the live database. The command uses SQLite's online-backup API (consistent, WAL included, service running), verifies the result, writes a SHA-256 beside it and can prune with `--keep N`. `docs/DEPLOYMENT.md` and `docs/ROLLBACK.md` now describe backup and restore properly — including deleting the stale `-wal`/`-shm` when restoring.
* Migration `0005` (`tasks.assigned_at`, `tasks.assigned_by_id`).

## 2.3.0 — 2026-09-12

* **Board invitations.** Board settings → Members: invite by email with a role, see and revoke pending invitations, change a member's role, remove a member, and (as a member) leave a board. The invited person does not need an account yet — they register with that address and the invitation is waiting at `/invites`, also shown as a ✉ badge in the top bar. The emailed link carries a 256-bit token stored only as a hash: 14-day expiry, single use, and it can only be redeemed by the address it was sent to. Re-inviting rotates the token; removing a member (or leaving) unassigns their tasks on that board so the work re-plans against the owner's capacity.
* **Unambiguous board URLs.** Slugs are unique per owner, so on a shared board two people could each have `/boards/personal/`. Your own boards keep the bare slug; a board someone else owns is addressed as `owner~slug` (`/boards/alice~personal/`), which every link, form and redirect now emits. A qualified reference never falls back to a board of your own with the same slug, and membership is still enforced, so it leaks nothing.
* A board you are only a *member* of can no longer become your default board.
* Migration `0004` (`board_invites`).

## 2.2.1 — 2026-09-12

* The focus timer and the reflection nudge now agree: when the timer measured the real duration, the one-click nudge records *those* minutes ("you focused for 52 min — record that?") instead of the estimate, and *No, tell me more* carries the measured value into the full form.
* Mobile: the nudge puts its question on its own line so the three buttons fit side by side.
* `.gitattributes` keeps `*.sh`, `*.service` and `*.timer` LF-only — CRLF endings on `deploy/deploy.sh` made the 2.2.0 deploy abort at `set -o pipefail`.

## 2.2.0 — 2026-09-12

* **Reflection nudges.** After 10 reflections the full questionnaire only opens when the answer is likely to matter — the context is off by more than 30%, the task carried AI instructions, or it was ≥ 90 minutes. Otherwise a one-line prompt asks *"took about as long as planned?"*; **Yes** records a reflection with `actual_min = estimate` in one click, **No, tell me more** opens the full form. Settings → Schedule & Calibration → *Always ask the full questions* restores the old behaviour.
* **Focus timer → reflection.** When the timer stops or finishes it asks *"mark done?"*; if you say yes the task is completed and the elapsed minutes pre-fill `actual_min` in the reflection. The old `prompt()` "how many minutes?" dialog is gone.
* **Calendar-aware capacity.** Busy time from connected Google/Microsoft calendars (Google `freeBusy`, Microsoft `calendarView`) is subtracted from each day's limit, cached 15 minutes per connection, and shown as *− 90 min meetings* on the week view and in the AI context. Auto-schedule never plans work on top of a meeting. Off per connection (Settings → Calendars) or account-wide (Settings → Schedule). Any calendar failure is silent: you keep the full day.
* **Energy curve.** Each weekday now has high / medium / low energy blocks (defaults: morning high, afternoon medium, evening low). Auto-schedule places tasks into blocks that match their energy and writes `scheduled_start` (HH:MM), which the board, week view and ICS/plan exports use. Reflections record the hour of day; after 15 of them a *learned* curve is shown next to the declared one with a *Use learned curve* toggle.
* **Shared boards.** Tasks can be assigned to a board member (`assigned_to_id`); auto-scheduling then uses *that* member's schedule, calendar and workload. Boards with more than one member get a *Who has room this week* panel — free minutes per member per day, never their other boards' task titles — and the assistant is told member names, ids and free minutes.
* **Morning digest.** Opt-in per user (Settings → Morning Digest): local hour, timezone, which boards, "only when something is due". `python -m app.cli send-digests` runs the *Daily briefing* prompt through your own AI provider (plain non-AI digest when no provider is configured) and emails it; a systemd timer (`flowboard-digest.timer`) runs every 15 minutes and `last_sent_on` keeps it to one a day. Delivery goes through a channel registry so web push can be added later.
* **Mobile layout.** Below 700px: single-column board with only the first list open, sticky top bar with the board switcher and a ☰ menu, add-task form folded behind a button, assistant below the board, 44px tap targets on card actions, full-width reflection modal and nudge.
* Migration `0003` (tasks.scheduled_start / assigned_to_id, task_reflections.hour_of_day, user_profiles.digest_json, calendar_connections.busy_enabled / busy_cache_json / busy_fetched_at) — plain `ADD COLUMN`, idempotent, no table rebuilds.

## 2.1.2 — 2026-09-12

* Fix: the task *Edit* button rendered an empty card — the board section's `hx-select="#board"` was inherited by child htmx requests and filtered the edit form away. Added `hx-disinherit`.

## 2.1.0 — 2026-09-12

* Board UI: every context column collapses, every task card expands (state remembered per board in the browser); *expand/collapse all*.
* Completion reflections: on Done, a short questionnaire (actual time, real energy, clarity, difficulty, notes) feeds a per-user calibration profile that is injected into every AI prompt and scales estimates (Settings → Schedule & Calibration).
* Work schedule & capacity-aware day planning: per-weekday limits, days off, auto-schedule, week view (`/boards/<slug>/schedule`), automatic rollover of unfinished work to the next free day.
* Per-task *How do I do this?* instructions written by the assistant and stored with the task.
* Tutorial board *Getting started* seeded for every new account; recreatable from Settings.
* More AI: Azure OpenAI, Hugging Face Inference Providers, Fireworks AI, DeepInfra, Ollama, LM Studio, vLLM/self-hosted presets; quick prompts *Daily briefing*, *Notes → tasks*, *Fit my schedule*; assistant can set `scheduled_date`.
* TG11: *Sync from TG11* imports AI keys from the accounts.tg11.org vault (`tg11.ai` scope); identity links are registered back with TG11.
* Migration `0002` (task_reflections, tasks.scheduled_date / rollover_count / instructions, profile schedule + calibration columns).
