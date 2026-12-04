# Disk growth audit (2026-11-16)

Owner request: check every database table for a retention rule, check whether the browser profile cache grows without limit, and add limits
where one is missing. Rule for every limit: remove oldest first, by age or size, and never the owner's own files or memory.

Already in place before this audit (STATE.md 11-16): container logs (3 x 10 MB), update backups (newest 2), memory pass backups (newest 3),
older-layout backup folder (newest 1), rollback tags, old release images (removed by exact tag), storage warnings (80% / 95% of the cap,
host free under 1 GB), the cleanup screen, the 507 `disk_full` answer.

New in this change: `server/src/assistant/disk_limits.py` (class `DiskLimits`, run every 6 hours by the scheduler, job `disk_limits`), the
default browser cache cap, the browser profile cache sweep in `docker/entrypoint.sh`. Tests: `tests/test_disk_limits.py`.

## What is never limited (the owner's own things)

`messages` and the files sent with them (`message_attachments`, `chat_images` and the folder `chat_images/`), `memory_claims` (also the
superseded ones: they are the memory's history), notes, memory, people pages, `.history`, uploads, the library (`files/`, 30-day trash
by the owner's own delete), `journal`, `goals` and their rows, `wallet_payments` and `wallet_cards` (payment history, cards), `watchers` (what the owner asked to watch; their `watch_events` are capped), the vault (`credentials`, `entries`),
`profile`, `devices`, `schedules`, `schedule_grants`, `recipient_allows`, `learned_rules`, `shipping_profiles`, `payment_pins`,
`phone_*` data the phone sent. They grow only with what the owner did and the owner removes them (chat clear, cleanup screen, delete).
The storage warning and the cleanup screen cover their size.

## Tables

| Place | Grows by | Limit today | Fix in this change |
|---|---|---|---|
| `usage` | one row per day | none (a few bytes a day, the lifetime total is a feature) | none needed |
| `usage_events` | one row per model call | 400 days and newest 200 000 (`store.prune_usage_events`) | none |
| `tasks`, `approval_log`, `notifications` | per run / approval / notice | newest 5000 / 3000 / 1000 (`activity.py`) | none |
| `trail_labels` | per tool result; a tapped or resumed turn copies the outside, given and found rows of the run it goes on from (about the same number again), and an `outside_unknown` row (one) marks a run whose labels could not be made or whose earlier part is gone | 7 days from the READING time (a copy keeps the original time), and with the run | none |
| `tree_allows` | per allowed read card (one per host per job tree) | with the task log (the same cut as tasks) | none |
| `turn_log`, `turn_events` | per reply (its events, also the model's reasoning text of each step when the provider gives it: a private record, masked, never sent to a model) | 24 hours | none |

A model that hides its reasoning on the Anthropic wire is first called without the summary request (that first call is the observation), so its first reply of that address and model has no reasoning record; from the next request on the summary is asked for and recorded. Whether the summary changes the provider's bill is not measured here (OPEN).
| `actions` (done-once) | per action | 30 days | none |
| `injection_events`, `injection_notices` | per detected injection | 90 days / 3 days | none |
| `proactive_log` | per looked-at item | newest 4000; source `situation` rows older than 90 days (`SituationResearch.cleanup`) | yes (both rules) |
| `proactive_held` | per item kept for a later message | until its own deadline (`expire_held`), sent or dropped at once | none |
| `help_items` | per proposal of the hourly situation research (situation.py) | told, dropped and expired rows older than 90 days (`SituationResearch.cleanup`, daily 04:35); prepared and selected rows expire first (48 h) | yes |
| `help_events` | per status change of a help item (situation.py) | older than 90 days, and rows whose item is gone (`SituationResearch.cleanup`) | yes |
| `situation_passes` | one row per situation pass | older than 90 days, never a running row (`SituationResearch.cleanup`); the count rule `KEEP_PASSES` is gone | yes |
| `checklist_links` | one row per checklist item: how it is looked after (its own job, or the send times) | an item taken off the list loses its row (`Checklist.reconcile`); at most MAX_ITEMS (30) rows | yes |
| `event_reminders` | one row per reminder job for a checklist item (event_reminders.py) | deleted with its item: the owner taking it off, or no item linking it at the next tick; one per item in practice (MAX_ITEMS 30) | yes |
| `event_reminders_sent` | one row per reminder told (job, event, start, lead) | dropped a day after the event's start (`EventReminders.tick`) and with its job | yes |
| `meta` (`situation:source:<sid>` snapshots) | one hash per declared source (fingerprint, ids, times; no content) | removed when its `read_at` is older than 90 days (a connector removed long ago) | yes |
| `followups` | per follow-up | closed ones 30 days | none |
| `offers` | per card | closed ones 60 days | none |
| `briefings` | per day | 120 days | none |
| `schedule_runs` | per run | 100 per schedule | none |
| `deliveries` | one row per chat delivery (a scheduled result, a proactive message), until it is delivered (deliveries.py) | delivered rows are not purged yet (section 9 item 10 of the blocked-rearm brief: retention to be decided) | none |
| `watch_events` | per check | 50 per watcher | none |
| `goal_log` | per goal event | 300 per goal | none |
| `vault_log` | per vault use | newest `LOG_KEEP` | none |
| `workers`, `worker_messages`, `job_items`, `product_results` | per background job | purged with the job | none |
| `secret_requests` | per request | open 1 day, answered 7 days | none |
| `place_cache` | per looked-up place | newest `CACHE_MAX` | none |
| `kelo_claims`, `kelo_names` | per name claim | 1 day / idle 30 days | none |
| `tester_signups`, `beta_requests`, `operator_reports` | per request | 180 / 30-180 / 365 days | none |
| `operator_events` | per site event (sign-up, beta request, report, Kelo address pool notice) | 30 days (`operator_events.py`) | none |
| `phone_notes`, `phone_tasks` | per phone sync | 7 days (tasks), age and count (notes) | none |
| `follow_readings` | one per check run (every 10 minutes in a window) | NONE (the unbounded one) | older than 30 days, and readings of a check that is gone |
| `follow_checks` | per planned check | NONE | finished or stopped and window ended 30 days ago; checks of an item that is gone |
| `follow_items` | per trip / appointment | NONE | ended more than 60 days ago |
| `follow_usage` | one row per source and month | NONE | older than 24 months |
| `mail_plans` | one row per dated plan found in new mail (mail_plans.py) | plans that ended more than 90 days ago, a plan without an end time counts from its start (`MailPlans.cleanup`, called by `SituationResearch.cleanup` daily 04:35) | yes |
| `mail_waiting` | new mail still waiting to be read for bookings (triage, then facts; one row per mail) | a mail given up after three tries, the oldest beyond 800 rows, and rows older than 90 days by the mail date (`MailPlans.trim_waiting`, `MailPlans.cleanup_waiting`, from `SituationResearch.cleanup`) | yes |
| `follow_removed` | one per item the owner removed from the list | NONE | start more than 60 days ago (`disk_limits.py`) |
| `follow_series_off` | one short id per repeating calendar event the owner took off the list (`follow/store.py`) | NONE | kept: the owner's no holds for the whole series, so it is never pruned (a few bytes per series) |
| `calendar_marks` | one row per calendar event Kelo itself added, changed or deleted (`calendar_marks.py`; ids, a version, times; no content) | NONE | MAX(written, event end) older than FOLLOW_REMOVED_DAYS (60); a phone's rows go when its calendar sharing is turned off |
| `work_follow` | one per work item that is linked to a followed item | NONE | the work item is gone (its link goes with it) |
| `memory_runs` | one row per memory pass | NONE | newest 500 (claims untouched) |
| `forget_plans` | one row per forget request | removed at confirm; open plans after `PLAN_TTL` (forget.py) | none needed |
| `forget_tombstones` | one row per forgotten topic (owner action) | never: the owner removes one with "allow again" | none needed (tiny, owner-made) |
| `order_preapprovals` | one row per pre-approved order (owner card) | NONE | none needed: tiny, a payment record (kept like the other payment tables) |
| `schedule_pay_allows` | one row per schedule payment allow | removed with its schedule or by the owner | none needed |
| `browser_sign_ins` | one row per site Kelo's browser is signed in to (sites and times only) | removed by the owner's sign-out or the profile's delete | none needed: one row per site |
| `browser_profiles` | one row per named browser profile (made only when the owner asks) | removed by the owner (chat card or Keychain) | none needed: a few rows |
| `browser_profile_units` | one sealed row per profile and site (cookies and storage of that site) | removed with its profile or the owner's sign-out | none needed: one row per profile and site |
| `rechecks` | per recheck (no new rows since 2026-11-19; the service is retired) | NONE | closed / stopped / sent and older than 180 days; open ones stay |
| `kept_corrections` | per owner correction | NONE | resolved and older than 365 days; open ones stay |
| `review_days` | one row per night | NONE | older than 400 days |
| `order_terms`, `pay_approvals`, `pay_attempts` | per order | NONE | never pruned: the owner's payment record (a few hundred bytes per order) |
| `buy_plans` | per site and product | only failed plans | not used for 180 days |
| `buy_ready` | per watcher | removed with the watcher by hand | rows whose watcher is gone |
| `payment_paths` | per site and way of paying | NONE | not seen for 365 days |
| `message_replies`, `message_comparisons`, `message_trips` | per chat card | chat clear | rows whose message is gone |
| `messages_fts` | per chat message (index only, no second copy of the text) | follows `messages`: a deleted or edited message leaves the index in the same write (triggers); chat clear | none (grows with `messages`) |
| `resume_offers` | per resumable task | chat clear | rows whose task is gone |
| `notices_read`, `push_installs`, `push_tokens`, `access_codes`, `pairings` | per notice / install / phone | tiny and one row per device; `pairings` expire | none (a deleted `notices_read` row would show a notice as new again) |
| `push_queue` | one row per wake-up of this copy's phones that no phone has accepted yet (push.py) | a row goes when every phone accepted it or its token was removed; a long outage keeps them, merged to one per phone (owner 2026-11-20) | none (ids only, never a token) |
| Owner settings and small config tables: `agent_avatar`, `api_keys`, `approval_rules`, `beta_installs`, `conversation_summary`, `ha_watches`, `meta`, `report_installs`, `schedule_rules`, `goal_docs`, `goal_facts`, `goal_steps`, `goal_metrics`, `goal_metric_values`, `goal_suggestions`, `journal_days`, `wallet_limits`, `wallet_sites`, `phone_calendar`, `phone_data` | one row per thing the owner set up | the owner's own records, one row per setting, goal or day | none |
| `memory_claims_fts` | with `memory_claims` | follows its table | none |
| the SQLite file (`assistant.db`) | never shrinks by itself: deleted rows leave empty pages | NONE | `reclaim()`: VACUUM when 64 MB and 30% of the file is empty, at most once a week (foreign keys are off in this database, so every parent/child delete is explicit) |

## Files and containers

| Place | Grows by | Limit today | Fix in this change |
|---|---|---|---|
| Browser profile, page cache (`browser-data:/data/profile`, Docker) | every page the browser opens | `BROWSER_CACHE_MB`, and 0 / unset meant "Chrome's own default", which grows with the free disk | 0 / unset now means 1024 MB (media cache a quarter of it); the same default for the native host (`hosting/browser_arguments.py`); the limits screen says "browser default (1 GB)" |
| Browser profile, other caches (`Code Cache`, `GPUCache`, `DawnCache`, shader caches, `component_crx_cache`; service-worker storage is left alone) | every site that runs scripts | NONE (the page cache flag does not cover them) | emptied at every browser start; cookies, logins and site storage stay |
| Browser profile, crash reports (`Crashpad`) and `/tmp` leftovers of the browser | per crash / start | NONE | removed after one day, checked every 30 minutes; reports also at start |
| Browser downloads (`/downloads`) | per download | 1 day (loop in entrypoint.sh) | none |
| `<state>/browser-history/` (step pictures of unattended runs) | per browser step of a task or schedule | per tab 300 frames / 60 MB, 14 days, purged only when a run wrote | purge also runs on its own now; and the whole folder is capped at 1 GB, whole tabs oldest first, never one written in the last hour |
| Work room scratch (`workroom-scratch:/work`) | per job | emptied before and after every job; no cap unless the owner sets `WORKROOM_DISK`; a run is stopped when the disk has less than `DISK_KEEP_FREE_BYTES` (hosting/capacity.py, the upload margin) free | none |
| Work room tools (`workroom-tools:/tools`) | packages the owner approved | the owner's choice; counted in the job cap; an install is stopped when the disk has less than `DISK_KEEP_FREE_BYTES` free, and what it half installed is removed | none (not removed on its own: the owner installed them) |
| Tool output store (`tool-output/` next to the home folder: `tool_output.py`) | one file per long MCP answer and per work room run output longer than the result shows (whole, read on by read_file) | NONE yet: no existing rule removes finished runs' leftovers, and the store is not the owner's files, so the removal rule is OPEN (owner decision; not invented) | open |
| Update backups `/state/.backups` | per update | newest 3, plus the backups of the kept rollback points; downloads/, browser-history/ and .thumbs/ are not in them (2026-11-20) | none |
| Memory pass backups `.memory-passes` | per pass | newest 3 | none |
| `.backup` (older layouts) | once | newest 1 | none |
| Container logs | per line | 3 x 10 MB | none |
| Released images, rollback tags | per update | the newest KELO_ROLLBACK_SETS rollback sets per copy (default 2; `assistant backups [copy] --rollback-sets N`) (rollback.json + earlier); older ones removed by exact tag after every update, good or failed, after a rollback, and before a build when the disk is short; a tag whose image a container uses stays | none |
| App installers `/state/downloads` (operator copy) | per publish-app | per platform only the file the manifest names (owner: only the published one); older ones removed after every publish and every good update, never a file the manifest names (2026-11-20) | none |
| Generated images (`.tryon/`) and chat pictures | per image the agent made | owner removes (cleanup screen, chat clear) | none: they are the owner's results |
| Uploads, library, trash | the owner's files | uploads: owner only (old ones offered on the cleanup screen); library trash 30 days | none |
| Recall index | rebuilt in memory (`:memory:`) | not on disk | none |

## Updates and the Docker disk (2026-11-20)

The incident: during an `assistant update` the Docker disk (79 GB) filled up while the images were built. The deploy failed safely, but
the failed run left its new rollback set and a half-built server image behind, and older rollback sets had piled up (about 10 GB each for
the main copy).

Two rollback sets per copy. Each copy keeps its newest rollback point (rollback.json) and one earlier point (`earlier` in the same file).
`assistant rollback` and the in-app rollback go to the previous version: the newest point, with its images and the setup file
(compose.yml) they ran with. A point made by the setup catch-up under the images that already run is not a previous version: the
catch-up keeps the release before as the point instead (none when there is no release before). `assistant rollback --to <id>` goes
to an earlier point; `assistant backups` lists them with the exact command for each. While a copy is held at a rollback point,
that point (the one in use) stays the offer, and the kept points newer than it are listed as newer points with their `--to` command. The backups of the kept points are kept,
whatever the newest-3 rule says.
The number is a setting per copy since the same day: `KELO_ROLLBACK_SETS` in the copy's env file (`.env` for the main copy, `instances/<name>/env` for an
extra one), set with `assistant backups [copy] --rollback-sets N` (1 or more; it removes the sets beyond it at once). With 1 there is
no earlier point: `assistant rollback --to` refuses and `assistant backups` says so. A missing or bad value means 2.

What a cleanup removes, and what it never removes: only a copy's own rollback tags, named exactly
`<repo>:rollback-<copy>-<YYYYmmdd-HHMMSS>` (another copy whose name starts the same way is never touched), and only the tags that are in
none of its kept points and are not its hold. They go by exact tag, never forced: Docker itself refuses to remove an image that a container
(running or stopped) still uses, and such a tag simply stays. Kelo's dangling images go only when labelled `chat.kelo.image`. The cleanup
never runs `image prune -a`, never removes the owner's other images, and never touches the shared `:local` tags.

When it runs: after a good update (every copy), after an update that stopped before changing anything, after a failed build, after a
failed health check, after `assistant rollback`, and in the disk check before a build. A run that fails before the restart puts every
copy's rollback.json back as it was and removes the tags it made, so it leaves nothing behind. A failed health check keeps the point the
copy is held at.

The disk check. One Docker disk holds every copy's data volume and all the images, so before anything is tagged or backed up the update
needs the SUM of the copies' states plus what the build writes, or plus 0.5 GiB for release images that are pulled. What the build
writes is the larger of: the current size of each image this run rebuilds (the worst case: a changed base image or Dockerfile line
makes Docker rebuild every later layer; an image not built yet counts as big as the largest), and the most the last 5 builds of the same
images were measured to use (`instances/build-peak.json`; during a build the free space is read every 15 seconds from the running
server, and a failed build is measured too). 2 GiB more on top for build contexts and downloads inside a step. A CLI-only update counts
only that CLI image. On 2026-11-20 a fixed 8 GiB let a build start with 13 GB free; the build then used ~16 GB. When the free space is
short, old rollback sets and Kelo's dangling images go first, and the owner is told how much was freed. When it is still short, the update
stops before changing anything; the message names the images to build, their size, the last measured use, and what Docker reports
(`docker system df`: images and build cache, with what is reclaimable).

Claude and agy images. A normal update builds them with Docker's cache: their layers are rebuilt when cli.Dockerfile, the Python
dependencies, the server sources or the pinned agy installer change. The CLI itself stays current from the app (the in-app update
installs a newer one into the sidecar's volume, and the owner is told when a newer CLI has been out for 3 days), as on copies that run
release images. `assistant update --cli claude` (or `--cli agy`) rebuilds that image from scratch with `--pull --no-cache`. Until
2026-11-20 every update did that for both, which was ~11 GB of the build's peak, and `--pull` also moved the base images the server and
work room start from, so they missed the cache too.

A failed build's containers. Without the buildx plugin, Compose falls back to Docker's classic builder, which runs each Dockerfile step
in a container and leaves them all when a step fails (8 containers, ~3 GB on 2026-11-20). After a failed build the update removes the
containers that appeared during that build, are stopped (created or exited), carry the `chat.kelo.image` label and belong to no
Compose project; by id, never forced, and before the dangling-image cleanup (those containers hold the half-built layers). Nothing else:
never a running container, never one that existed before the build, never one of a copy. With buildx installed, Docker builds with
BuildKit, which makes no such containers; superseded layers then sit in the build cache instead (see Build cache below).

Build context. The build context leaves out `apps/` (.dockerignore): no image uses the app sources, and the classic builder unpacks the
whole context on the Docker disk for each build (1.6 GB each, two at the same moment for the CLI images, before this change).

The cleanup never fails an update. An error in it prints one line and the update keeps the result it had. Each cleanup logs which rollback
sets went (by their time stamps) and the Docker disk's free space before and after.

Build cache: never pruned automatically. The reasons: the build cache is shared with every other build on the same Docker, and Kelo cannot
limit its own part of it (cache records carry no project label); the owner's standing rule is no builder or system prune on the Linux host;
it only costs rebuild time, so it is the owner's choice; most self-hosted copies install from release images and never build, so they grow
no cache; and Docker's builder has its own garbage collection setting. Instead, the "not enough free disk" message shows the build cache
size and names `docker builder prune`.

## Slimmer backups and installers (2026-11-20)

Measured on the owner's Mac: the update backups were mostly copies of the published installers (2 GB on the main copy, 2.8 GB on
the operator copy, in each of the three kept backups). The pre-update backup now leaves out three top-level folders of /state, and
a restore leaves the live ones exactly where they are (it neither deletes nor replaces them, also when an older backup still holds
them; a folder that is missing stays missing):
- downloads/: the app installers offered at /download and their manifest and notices. They come from the release builds (GitHub
  Actions, the signed local builds) and `assistant publish-app` puts them back. A migration never changes them.
- browser-history/: the step pictures of unattended browser runs (capped at 1 GB, offered on the cleanup screen).
- .thumbs/: previews of uploads, made again when they are shown.
The disk check before an update no longer counts them either. Voice models and the browser profile live in their own volumes and
were never in the backup. The backups sit in the same volume as the data, so they only protect against a migration, never against
losing the volume.

Installers: after every `assistant publish-app` and every good `assistant update`, the downloads folder keeps, per platform, the
file manifest.json names (owner 2026-11-20: only the published one); every other installer is removed. Only names Kelo gives
installers (kelo-<version>.<ext>, kelo-server-<version>.<ext>) are considered; manifest.json, notices.json and any other file are
never touched; nothing goes when the manifest cannot be read or names no file of that platform, and the removal reads the manifest
again just before it. The site only ever serves the named file.
`docker cp` writes the files as root, so the removal runs in the server container as root first, then as the server's user.

## Whole results (2026-11-30, p-caps-owner-texts)

A result, a message or a report is kept whole now (no silent cut), so one long answer takes its full size in each place that keeps it.
The same text can sit in several places at once. Nothing here adds a byte limit: the row counts below are the limits.

| Place | What is kept whole | Limit today |
|---|---|---|
| `notifications.body` (activity.notify) | a notice's whole body; the app's list reads it with the rows | newest 1000 rows (`KEEP_NOTIFICATIONS`); no byte cap |
| `tasks.answer` | a reply's whole answer; the task row's `result` is one line | newest 5000 tasks (`KEEP_TASKS`) |
| `messages` | a chat message, a scheduled run's text, a job's report line | the chat's own history (cleared by `chat_clear.py`) |
| `deliveries.payload` | the chat text, the task answer and the notice body of a delivery | a delivered record is deleted one year after delivery (`KEEP_DELIVERED_SECONDS`) |
| `schedule_runs.result` | a scheduled run's whole text | newest 100 runs per schedule (`KEEP_RUNS`), archived schedules 30 days |
| `workers` (a job's report, its brief and its transcript) | the report summary and details, the brief, the last words | newest 200 finished jobs (`KEEP_WORKERS`) |

What that means in practice: a 3 MB answer is about 3 MB in `messages`, `tasks.answer`, `notifications.body`, the `deliveries` payload for
a year, and the run row, so up to five copies. A 1000-row notification list of such answers could reach gigabytes; the row counts are
the only bounds today. A byte limit would be a new number (owner question, not added here).

The closing request of a scheduled run (its report is sent to the model) and a job's request (its brief and its chat text, carried whole in
every request of that job) are bounded by the model's window, not by this table: `workers._fit` keeps the brief and every text note, so a
brief over the window is refused by the provider and the job is told in plain words that its instructions are too long (`BRIEF_TOO_LONG` only when the brief itself is at least
`CONTEXT_REJECT_SHARE` of the window; otherwise `JOB_TOO_LONG`: the job's own history grew past the window, and the instructions are not blamed).
A closing request the model refuses for its size gives one line that the report is in the task (`scheduled_runs.TOO_BIG_LINE`).

## Decisions

- Time-based rules only count dates, states and links between tables. No rule looks at the words of a record.
- Finished payment records are kept for two years because they are the owner's evidence; an unsettled one is never removed.
- The follow-through readings are only the evidence for a message the owner already got; 30 days is far longer than any use of them.
- A job that fails does not stop the others and never stops the server (`DiskLimits.run` reports each part).
- The limits screen and the apps need no change: the browser cache line already reads the setting, only its default text changed.

The work browser (`work-browser` container) keeps no profile between starts: its profile folder is emptied at every start
(`BROWSER_EPHEMERAL=1`), so its volume only holds what a running job wrote. Its downloads share the browser downloads folder, as before.

## Tests (`tests/test_disk_limits.py`)

Rules on an empty database and with a missing table; follow-through age and parent/child removal; memory pass log keeps the newest and the
claims are untouched; open rechecks stay; unknown and pressed payment attempts never go and referenced terms stay; rows hanging on removed
messages go while chat stays; no rule names an owner table or lacks a WHERE; the database file shrinks (forced) and is not shrunk twice;
browser history cap removes oldest whole tabs and spares a busy one; one failing part does not stop the run. Also
`test_disk_limits.py::test_dockers_browser_caps_its_cache_by_default`, `test_limits.py`, `test_profiles.py`.
