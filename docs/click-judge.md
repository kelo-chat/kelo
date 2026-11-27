# Click judgement without word lists (design, 2026-11-16; docs/no-word-lists.md phase B, first part)

Owner decision: no word, phrase, site or country lists decide anything in the server. This replaces the word lists of
`server/src/assistant/tools/commits.py` (hard-coding scan items H1-H9) and the places that import them.

Logic taken over from the studied reference agent (evidence in the private work notes, architecture section 2 and 3): ordinary browsing
and ordinary form steps go on without asking; what asks is decided by what the step DOES (spends money, sends to people, deletes,
changes account security, signs up), raised by the runtime, never by the words on a button; a task's own permission covers the steps
it named. Kelo adapts this with page structure first and its step judge (`step_judge.py`, merged with payments P1) where structure
cannot tell.

## Decision for a click (and for typing with Enter / submit)
1. Not pressable (plain text, no role, no click code) -> nothing to ask (as today, structure only).
2. Structure (`commits.structure`, without its word part `_NEW_WINDOW_WORDS`):
   - "goes": a real link (href to another page) with no click code and no form submit -> looking only.
   - "opens": opens a window or tab by its code or link target -> looking only (what is done in that window is judged there).
   - "changes": submits a form, runs code that sends a request or changes state (`_STATE_CODE` is code, not language: keep it) ->
     step 3.
   - "": not readable -> step 3.
   Exception that stays structural: a page whose structure is a sign-in or security form (password, new-password, one-time-code
   autocomplete tokens, WebAuthn) -> its submit is judged in step 3 even when it is a link.
3. Step judge (main model, strict JSON, cached per page path + control role + name; `step_judge.StepJudge`), extended from five to
   seven flags: spends_money, sends, deletes, account_security, signs_up, applies (submits an application or registration for a job,
   program, event, benefit or official record), opts_out (unsubscribes, withdraws consent, closes a membership). Kinds:
   spends_money -> pay, account_security -> security, deletes -> delete, opts_out -> optout, applies -> apply, sends -> send,
   signs_up -> account; none -> "" (no ask). Judge unavailable or bad JSON -> ask (card), never pass; the reason is logged as a
   warning ("step judge: no verdict ..."), so how often the owner is asked for that reason can be counted.
   What the judge is shown for a web control (2026-11-26): its words, tag, role, state, a link's destination and target, its form,
   the structural facts of its code (`commits.judge_signals`: submits a form, sends a request, opens another page or window, listeners
   read), the controls around it (TARGET_JS `scene`), whether the page asks for card details, and last the code it runs as far as it
   can be read (the request's size limit cuts the code first). Principle in the judge's instructions: judge only what this one
   activation completes; a control that only takes the owner to another page or opens a view (a menu entry, a product or purchase
   page, a dialog, a new window) commits nothing, even when buying happens on what it opens; the committing step is the later one
   that submits or pays. "When unsure" answers spends_money true only for a click that would itself complete a payment or an order.
4. Personal details never ask by themselves (ask-less, 2026-11-17, as in the reference: "an ordinary browser form submit is currently
   allowed by default"). A form that carries an e-mail address, a phone number, a name or a message and whose submit the judge flagged
   nothing -> "" (no card); the kind "form" is no longer produced (a contact form that SENDS still asks: the judge says `sends`).
   Typing asks only where it touches money or sign-in -> kind "personal": a card number by VALUE (13-19 digits passing Luhn), or a
   field of input type password / autocomplete current-password, new-password, one-time-code. Typing an e-mail address, a phone
   number, a name or an address asks nothing; the privacy guard (owner copies, secrets) still checks typed text. The word lists
   PERSONAL and _MESSAGE_FIELD go.
4a. Enter in a field outside any form (2026-11-26, owner item 22 "a step that pays always asks", Kelo Bot option B;
   `BrowserSession.enter_kind`). No form is submitted, so only the page's own key code acts on it. That code (inline
   onkeydown / onkeypress / onkeyup of the field and its two parents and the page functions they call, TARGET_JS `key_src`, plus the
   key listeners added to the field, read by DevTools) is shown to the step judge where a click's code goes, once per field and page
   (the judge's cache). Only "pay" and "security" count: they always ask, with nothing to remember, exactly as for a click, and a
   schedule's ordered purchase by Enter gets the checkout refusal like the click (`submit_refusal`). Sending a message, a search and
   any other kind: no card (as before). **No verdict does NOT ask here** (no judge wired, the judge down, a bad answer): it is logged
   ("Enter in a field outside a form: no verdict ...") and the Enter goes on. This differs from a click, where no verdict asks: here it
   would put a card on every search box and chat box while the judge is down. A field with no key code of its own is not judged
   (outside a form Enter does nothing by itself). Not read: code the page attaches higher up (one listener at the page's root for
   every field, as some frameworks do); such an Enter is not judged.
4b. A real phone swipe (`AndroidSession.drag_tap`): a swipe that starts on a tappable control outside any node that scrolls ("slide to
   pay") is judged and asked as a tap of that control (pay, security and unknown always ask). A swipe that starts inside a node that
   scrolls (a list, pages, a carousel, pull to refresh), one that starts on nothing tappable (a map, a picture) and a swipe by
   direction only move the screen: no card, no judge request. Two risks stay open: a slide control the screen reading does not show
   (drawn with no readable control) passes as a swipe, and swipe-to-delete inside a list passes as scrolling.
5. Grants first (unchanged order in tools/browser.py): task permission / schedule grant / remembered rule for (site, kind) -> no card.
   Payments keep their own path (checkout tools, never a lasting allow from here). A step judged "unknown", "security" or "pay" (on
   a page or in a phone app: a tap, typing, a swipe that is a tap, Enter) is never covered: no task permission, order, "allow on this
   site" rule (one saved before 2026-11-26 included), earlier allow in the same run or "keep allowing in this scheduled job" rule; its
   card offers nothing to remember, and allowing it teaches the run nothing (`effects.ALWAYS_ASKS`, `turn_engine.settle`). A "pay"
   step still goes without a card inside the purchase window of a payment its own approval (checkout_review / confirm_purchase) opened.
   For a checkout_review payment that window covers only what follows checkout_submit's press of the recorded control: before the
   press a click that pays is refused (it is pressed by checkout_submit, once, through the press journal). After it
   (`checkout.after_press`, compared with what the page and its frames showed at the approval, read as TARGET_JS reads a control): a
   control the press brought up (not on the page at the approval, such as a confirmation) goes on; the same control with the same words
   is another purchase and is refused; anything that cannot be told (the page or a frame was not read, no path, changed words) asks
   the owner with a card. Left open on purpose: an old control the page re-renders at a new path with the same words (matching by
   words would ask on every confirmation whose words also appear on the page before it). The press record belongs to one approval:
   it ends with its window, and any new approval's window (`allow_purchase`) drops it.
   One exception, checked before all this (owner 2026-11-26, item 22): in a run of a schedule whose own purchase permission names the
   site and still has its purchase left (the run, or a job it handed its work to), a click that pays is the purchase the schedule
   ordered. It gets the checkout refusal instead of a card (`schedule_grants.ordered_purchase`, `BrowserSession.submit_refusal`), so it
   is paid through checkout_review / checkout_submit, where the permission covers it within its limits with no card; a finder job
   hands it to the payment specialist, which works under the same schedule. Another schedule, a chat or another site asks.

## Removed (each with its replacement)
- `_KO_NAV`/English nav words (H1): structure "goes"/"opens" + judge.
- delete / opt-out / apply / sign-in / sign-up / send / generic word lists (H2-H4): judge flags.
- `_SECURITY_PAGE`, `_SETTINGS_PAGE`, security verbs, `_DELEGATION` (H5): sign-in/security form structure + account_security flag.
- `_DOC_WORD`, `_DOC_ISSUE`, `_NOT_A_DOCUMENT`, `_GOV_PAGE` TLD list (H6): applies flag (official record) + grants.
- `PERSONAL`, `_MESSAGE_FIELD` (H7): structure of step 4.
- `continue_only`, keep-signed-in regexes, `_PLAIN_YES`, negative words (H8): a step whose judge flags are all false goes on; the
  "keep me signed in" choice is a checkbox state (structure), not a word.
- `_CANCEL_ORDER`, `_NOT_AN_ORDER` (H9): deletes flag.
- `_NEW_WINDOW_WORDS`, `_COUPON`, search-field words (M1, M2): structure (link target / window.open code; a search form = role
  search or input type search; a coupon box = an input + non-submit apply control inside the order form, judged by the model only if
  it changes state).
- `judge_words` callers: tools/task_permission.py (the kinds a task asks for become an enum argument, no word check on the action
  text), android/judge.py (already on the step judge since payments P1; remove the word fallback), tools/order.py imports
  (`_SIGN_UP`, `coupon_words`: use the structural helpers).

## Kept (not language)
`_STATE_CODE`/`_OPEN_CODE` (JavaScript patterns), TARGET_JS reading of tag/role/form/autocomplete, the Luhn check, `is_count` digits.

## Tests
A scoped hygiene test: commits.py, task_permission.py and android/judge.py contain no natural-language literals (same style as
tests/test_no_word_lists.py). Behaviour tests with a fake judge: a real link with a buy-looking label -> no ask; a form submit judged
applies on a site with a schedule's apply grant -> no card; the lotto weekly case (grant covers purchase on that site; an
"issue numbers automatically" button judged applies=false spends_money=false -> no card); a submit judged deletes -> card; judge down ->
card; Korean, Japanese and English pages behave the same with the same fake verdicts; typing with Enter in a search form -> no ask;
a form carrying the owner's phone number by autocomplete=tel, judge says nothing -> no card (judge says `sends` -> "send"); typing an
e-mail address, a phone number or a name -> no card; typing a card number or into a password field -> "personal" (tests/test_ask_less.py).

## Recorded cases (real answers, replayed without a model)
`server/tests/judge_cases/<id>.json`: a fake page, the control pressed, the kind it must get (`expect`), and, recorded by hand with the
model the main copy judges with (claude-subscription-directsdk-experimental / `sonnet`, pinned), the judge's request exactly as sent
(`system`, `user`; `context` is the same request parsed, for reading) and the model's 3 answer texts (`answers`), with `recorded` =
provider, model, the route the alias resolved to, date and commit. A case whose control structure decides alone (`expect.judged` false,
e.g. a plain link) has no recorded part: the check pins that no model is asked.
CI (`tests/test_judge_recorded_cases.py`, never a model) builds each request again from the page and compares it and
`step_judge.SYSTEM` with the recorded copy; any change fails with "re-record these cases". Then each answer goes through
ModelJson -> StepJudge -> the click card and must give the expected kind.
Re-recording (by hand, never in CI; after any change to SYSTEM, StepJudge.web or TARGET_JS that the check reports):
`PYTHONPATH=server/src <server venv>/bin/python tools/eval/record_judge_cases.py --model sonnet --yes [--claude-config-dir DIR] [--case ID]...`.
It runs only the judge's code path, through the provider code, on the `claude` CLI of the computer it runs on with that CLI's own
sign-in (`claude -p --tools '' --setting-sources '' --max-turns 1 --no-session-persistence`); no running Kelo copy is used. It refuses
without `--model`, any model but `sonnet`, an OpenAI model id, CI, and `ASSISTANT_CLI_CLAUDE_URL` (a sidecar). Each case is asked 3
times and written only when the 3 verdicts agree on the expected kind (otherwise UNSTABLE / NOT WRITTEN, nothing written). A case it
does not write is a finding about the judge's instructions, not a reason to change `expect`. The owner's OK (2026-11-26) covers these
recording runs only, not other requests on the Claude subscription.
