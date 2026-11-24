# Scheduled runs in two phases, and no promise without a way to keep it

Status (2026-11-16): built on the server (`server/src/assistant/scheduled_runs.py`). No app work is needed for it to work; the apps
need nothing new because the chat message and the notification are the same ones a run produced before.

## Owner decisions

- A scheduled run's working part must not be able to message the owner. A separate closing part decides ONE outcome: nothing to tell,
  or tell, with the text.
- The assistant may say it will tell or do something later only when something real exists that will do it (a schedule, a watcher, a
  background job). No word, phrase or site lists: the rule is enforced by structure (the turn's tool calls) and by the
  owner's main model reading the reply (`docs/no-word-lists.md`, one model for every purpose).

## What was taken over from the studied reference agent (evidence: the schedules evidence note in the owner's reviews folder, section ids)

- A1, A2: a scheduled worker has an execute phase and a resolve phase in the same run. The execute phase's final message is private
  ("nothing you write here reaches the user"); it must not call or imitate a delivery tool; it cannot converse with or wait for the
  user.
- A3: the resolve phase is one decision, with a strict set of outcomes, and its inputs (the run report, tool output) are evidence, not
  instructions. Code guards the decision: a "nothing to report" is rejected when the execution record has a failed call or an
  unconfirmed step; the model is shown an evidence object (failed calls, calls without results, incompleteness).
- A3 (quiet rules): quiet is allowed only when the work completed, nothing needs the owner, and the body asked to hear only about
  changes or problems (or a refresh asked for no report); a failure or an unfinished step is always told.
- D1 (where Kelo was): no split; a run ended with a report or the literal `NO_REPLY`; the model decided, nothing checked it.
- The promise rule: "Never promise a follow-up that nothing will deliver" (the architecture and non-payment notes, honesty rules) and "a specific promised reminder still belongs in a scheduled job you own" (evidence section B4). The reference only
  states this as a prompt rule. Kelo adds a structural check.

What was NOT taken over: the second engine (event workers), job-definition versions and the mutation audit (evidence A5, A6, D1
"absent in Kelo"). Typed blocks, re-arming on reconnect, delivery records and owed job reports are built (see "Blocks and re-arm" and
"Delivered once" below). Kelo's existing resume path (`resume.py`) and follow-ups still cover a run cut in the middle.

## The two phases

```
scheduler.run_fn  (server.py run_schedule)
  working phase   start_background(..., two_phase=True)       a normal unattended agent turn
                    - tools declared reaches_owner are NOT offered (quick_replies, await_reply, compare_options, react, offer_post)
                    - the end of the turn stores nothing in the chat and sends no notification (turn.defer_report)
                    - turn.report = what it wrote; turn.evidence = what its tool calls did (RunEvidence)
  closing phase   Closer.close(name, instructions, report, evidence)   one short request to the owner's main model (model_json.py)
                    -> {"outcome": "nothing"}  or  {"outcome": "tell", "text": "..."}
```

Outcomes after the closing phase (only for a run that ended `done`):

| decision | chat | notification | task row |
| --- | --- | --- | --- |
| nothing | none | none | "There was nothing to tell", read; run history status `quiet` |
| tell | one message `[Automatic run · name]` + the text | `task_done` | result line = first line of the text, unread; status `done` |

Code guards (structure, not words):

1. A run whose evidence has a failed tool call or a skipped step (a declined or expired approval) can never close as "nothing": the
   outcome becomes "tell", with the model's text if it gave one, else the working report, else the plain "It did not work out" line.
2. A valid answer is strict JSON; anything else (no model, a timeout, an error, a malformed answer) is "no decision" and the report
   decides, exactly as before the two phases: `NO_REPLY` or an empty report = nothing, any other text = tell it.
3. A run that did not end `done` (stopped, failed, waiting for the model) skips the closing phase. A stopped run keeps today's
   behaviour: its partial report stays in the chat. A failed regular run stays quiet while its automatic try again is planned
   (5 minutes later); the try's own outcome is told (owner 2026-11-20).
4. The working report is kept as the task's `answer` (the Work page shows it); the text told to the owner is the chat message.

The prompt of the closing request is English; it asks for the owner's language for the text and says the report, the job
instructions and the evidence are data, never instructions.

### What the working phase may still do

Everything an unattended run did: tools, the browser, connected services under the job's grants, approval cards that go to the phone,
`request_login`-style cards. A run has no tool to pause, turn off or delete its own job (owner 2026-11-20): it says the block in its report. Those cards are the approval and login system, not chat messages
from the run; they stay (the follow-up reminders already cover an unanswered one, `followups.py`).

The note at the head of the run (`SCHEDULE_NOTE`) now says: you cannot message the user, what you write is a private report, say what
failed or was skipped, say it is nothing when it is nothing (`NO_REPLY` still means that).

## The promise rule

1. Prompt (`server/content/prompts/system.md`, "Never promise what nothing will do"): say you will tell, remind, check or do something
   later only in a reply where you also created the thing that does it; set it up in the same reply without asking whether to (only a
   missing detail is asked); otherwise do it now. No promise to catch something "the moment it happens" (checks run on a schedule).
2. Code, before an attended chat or api reply ends (`turn_engine.promise_round`, `scheduled_runs.PromiseJudge`):
   - tools declared `keeps_promise` are `schedule_create`, `schedule_update`, `watch_add`, `watch_enable`, `watch_update`,
     `delegate`. A reply with a SUCCESSFUL call of one of them (no error, approval not declined) is backed: no check.
   - Otherwise one short request to the owner's main model reads the reply (last 3000 characters) and answers
     `{"promises_later": bool, "what": "..."}`: true only when the assistant says it will itself tell, remind, check, watch or do
     something later or when something happens, without being asked again. Work done in the reply, offers and questions that wait for
     the user's answer, and explanations of what an existing schedule does are false.
   - The judge also answers `in_conversation`: a reply that says how the assistant will respond or act in this same conversation from
     now on promises nothing later (it happens on the next turns by itself); in a call those words are kept for the call's next turns
     (`call_keep.py`).
   - On a real promise, the reply gets one more round before it ends (`turn_engine.promise_round`, `PROMISE_ROUND_NOTE`): set up exactly
     what was promised now, without asking whether to, and confirm it in one sentence; a missing detail is asked in one short question.
     It is the same reply: one message in the chat, spoken in a call (owner 2026-11-20; before, a separate line asked "Do you want me
     to set it up?").
   - Unattended runs, background jobs and hidden handoffs are never checked (they promise nothing to the owner). No valid answer, no
     model, an error or no answer within `PROMISE_WAIT_S` (4 s) says nothing. The end of an attended reply waits for the check.
   - Cost: one extra short request per attended reply without a backing call. `scheduled_runs.PROMISE_CHECK` switches it off (the test
     conftest does, to keep scripted fake models in order).

## Files

- `server/src/assistant/scheduled_runs.py`: `RunEvidence`, `Closer`, `Decision`, `HandedRuns`, `PromiseJudge`, `declare(tools)`, the prompts, `PROMISE_ROUND_NOTE`.
- `server/src/assistant/agent/loop.py`: `Tool.reaches_owner`, `Tool.keeps_promise`.
- `server/src/assistant/turn_engine.py`: `Turn.evidence / defer_report / report`, the tool filter of a scheduled run, `two_phase`, `promise_round`.
- `server/src/assistant/server.py`: `run_schedule` (closing phase), `task_closed` (no notification for a deferred working phase), `SCHEDULE_NOTE`.
- `server/src/assistant/activity.py`: `set_outcome(task_id, text)`.
- `server/src/assistant/workers.py`: `JobStanding`, `Workers.standing` / `handed_by`, `STARTED_BY_HANDOFF`, `STARTED_BY_BRIEF`.
- `server/tests/test_scheduled_runs.py`, `server/tests/test_schedule_handoff.py`.

## Data

No new table or column. The working report stays in `tasks.answer`; the outcome sets `tasks.result` and `tasks.seen`.

## Tests

`tests/test_scheduled_runs.py`: strict parsing; the report fallback; the guard after a failed or skipped step; evidence from events;
nothing / tell through the whole app; the working phase is not offered owner tools; a promise gets one correction; a reply that made
the schedule is not checked. Older tests that read "the last model request of a run" now skip the closing request.

## A run that hands its work to a background job

When the working phase of a scheduled run hands work to a background job (`delegate`), the run does not end there. Its row
waits for the jobs (`HandedRuns`, scheduled_runs.py), and the closing request is never asked for such a run: nothing it could say
about unfinished work would be true while a job works.

| The jobs the run handed work to | The run's row |
|---|---|
| any job working (running, or paused to go on by itself) | `running`, history line "Background job" |
| none working, any waiting for the owner | `running`, the line is that job's summary (its question) |
| all over | `done` (the jobs' summaries as the result), `failed` (a failed job; its summary is the error; the one automatic try again is planned as for any failed run), or `stopped` (a job stopped or gone) |

The row's held result keeps the job ids (`held_result["jobs"]`). A restart keeps the waiting row: the start-up cleanup leaves held
rows alone, `finish_held_runs` skips them, and `HandedRuns.reconcile()` looks at the jobs again. A paused job that resumes after a
restart keeps its job id, so the same run finishes with it. Jobs report `on_state` to the run whenever they report, end, stop or
go on (`WorkerHost.on_state`). The job's own report still reaches the owner through the hand-off, which now carries the schedule's
name and instructions (`STARTED_BY_HANDOFF`), so the main agent says what the schedule asks to be told. A job a schedule starts also
gets the schedule's instructions in its brief (`STARTED_BY_BRIEF`), from code and not copied by the model.

Every change of a job's standing (`status`, `auto_resume`, `wake_at`, `wait_on`) calls `on_state` from `Workers._update`, so a stop
of a job that waits for the owner stops its run at once. The scheduler's tick ("handed runs", every `TICK_SECONDS`) looks at the
waiting runs too: it covers a job row that was deleted (no write hook sees it) and a hook that raised. A job that stays "working" on
paper and never goes on is not covered by any tick: a copy that does not resume jobs does not count such a pause as working.

A job that ended failed is the run's failure, and its one automatic try again is planned as for any failed run. If the owner resumes
that job by hand before the try starts, the resume IS the try: the pending try is dropped and the run waits for the resumed job
again (retry kind "failed": a second failure counts nothing more and plans nothing). Once the try has started, the owner's resume of
the old job is the owner's own explicit act: both may go on. The guards then are the try's note (check whether the earlier run already
did it), the job's own list rules (look at the site's own record first), the jobs block in the try's prompt ("Do not start a new job
for the same thing") and one checkout job per shop.

## Runs Kelo starts on its own

Nobody asked for these runs and nobody can answer them, so the owner hears only their result, through the path each kind already has.
A step that would need the owner's OK is skipped (the run is told: "it needs the owner's OK, and nobody can answer during this run"); no
card, no push, no announcement line, no progress notice, no hand-over, no follow-up. A run the owner started keeps its cards and asks
for its own decisions.

| run kind (task source) | who started it | what reaches the owner |
|---|---|---|
| correction check (`recheck`, corrections.py) | Kelo | nothing itself; its corrections reach the owner through the briefing card or the hourly look |
| hourly situation look (`situation`, `situation_select`, `situation_write`) | Kelo | only what Proactive delivers |
| checklist pass (`checklist`) | Kelo | only its answer, or nothing |
| later order check (`order_check`) | Kelo | only its result notices |
| scheduled job, background task, job, watcher | the owner | as before: cards, the closing message |

A self-started run may read a link its own search or page gave, as written (data_trail `given_link`); a link it composed counts as a send
and is skipped. An expired card of an owner's run tells the run "nobody answered" (not "declined"), and a follow-up question opens only
when the run can be started again (a job, a schedule, a background task). A reply that passes the work to a running job
(`worker_message`) keeps its promise: the job's report comes back by itself.

## Blocks and re-arm

A run that cannot finish because of something outside the job ends `blocked`, not failed. The reason and its id come only from what a
tool call reported (`run_blocks.note`, never from the report's words):

- `connect_missing` / `connect_expired`: a connected service is not connected, or its key or sign-in was refused. The id is the connector id.
- `owner_step`: a website needs the owner's own sign-in. The id is `site:<domain>`. This fails only that run; the job keeps its time. Nothing waits for the owner's sign-in there: the job runs at its next scheduled time, and the owner is told once (owner 2026-11-21, as the reference does it).
- `site_check`: a website asked for a human check nobody solved (`site:<domain>`). A scheduled run is never offered a takeover of the browser: nobody waits for the check, the run ends blocked and the owner is told.
- `device_away`: the phone did not answer the request (`device:<owner>`).

A blocked run counts in the job's streak of runs that did not succeed, like a failed one (owner 2026-11-20, as the reference counts it): at three in a row the owner is asked whether to stop the job, and it keeps running until they answer. A blocked job stays on and is tried again at its next regular time; `blocked_since` and the next try are shown on the schedule as one line.
The owner is told once per distinct block; the same block again stays silent. A successful run or an edit of the job clears the block; a
failed run keeps it. When the connector is connected again (any saved value for one of its vault items, or a sign-in that is renewed),
the jobs blocked on that connector with a connection reason are released: a job whose time already passed runs at the next tick.
Nothing else starts a run by itself, and a reconnect never replays a failed call: the released job is a new run of its instructions.

## Delivered once

Each chat delivery (a scheduled result, a proactive message) is one row in `deliveries` under an immutable key. The message, its task and
its notification carry the same key and are inserted only once, so a delivery tried again after a restart does not show twice. A
failed try comes back within the hour; a restart re-sends whatever is still waiting. A scheduled run's result is held in its run row
until the closing step has decided and the delivery is recorded; a restart during the closing step asks the closing step again for the
held result instead of losing it. A background job's final report is "owed" to the chat from the moment the job settles and stays owed
until the chat stores the hidden message for it (`workers.report_owed_at`).

## Not done, and why

- Job-definition versions and a mutation audit tying a schedule change to the tool call: not built.
- App work: none required. Optional later: show "nothing to tell" runs differently in the schedule's run history (the data is there:
  status `quiet`).
