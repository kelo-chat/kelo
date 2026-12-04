# Kelo's browser: network, setup and what it can do

The agent browses in its own browser (the `browser` container): Google Chrome, or Chromium presenting as Chrome (see "Identity"
below), driven by the server over the Chrome DevTools Protocol. This page
explains how that browser is fenced off from your home network, how it is set up, and the tools built on it.

> Who drives the browser (2026-11-17): the chat does not click or type on websites. The tools below that act on a page (click, type, drag,
> upload, login, look, human check, ...) belong to a background job of kind browser (`delegate`); the chat keeps `browser_open`, `browser_read`,
> the download tools, `browser_site_state` and `browser_forget_site`. Switch `ASSISTANT_BROWSER_WORKER=0` gives the chat every
> tool again; see [browser-workers.md](browser-workers.md).

> Browsing can also go out through your own VPN or proxy (Connectors → Network): see [vpn.md](vpn.md). The LAN block below stays in force.

## The LAN block (network level)

```
            browser-net (internal: no gateway)          egress-out (ordinary)
 ┌─────────┐  DevTools :9223   ┌────────┐  :3128  ┌────────┐ ─────────────▶ internet (public addresses only)
 │ server  │ ────────────────▶ │browser │ ──────▶ │ egress │
 └─────────┘                   └────────┘         └────────┘ ✗ 192.168.x / 10.x / 172.16-31.x / 127.x / 169.254.x / 100.64/10 / fd00::/8 …
```

- **The browser has no route anywhere.** It sits only on `browser-net`, a Docker network marked `internal: true`. An internal network has
  no gateway: nothing the browser does (a page, a script, a redirect, WebRTC, DNS rebinding, a raw IP address) can reach the internet, your
  LAN, the host computer or a cloud metadata service directly. Checked on Docker Desktop for Mac: from such a network, `192.168.1.20`,
  `1.1.1.1` and `host.docker.internal` are all unreachable, and external names do not even resolve.
- **Its only way out is the egress proxy** (`assistant/egress.py`, the `egress` service, same image, `ROLE=egress`). The browser is started
  with `--proxy-server=http://egress:3128`. For every request the proxy resolves the host name itself, refuses it when *any* address is
  not public (loopback, RFC 1918, link-local incl. 169.254.169.254, CGNAT 100.64.0.0/10, multicast, reserved, IPv6 ULA/link-local, the
  IPv4-mapped forms), and connects to exactly the address it checked (no second lookup to race). HTTPS passes as a CONNECT tunnel (TLS stays
  end to end). A refused request gets `403` with `X-Kelo-Egress: blocked`; the browser shows a connection error.
- **The server still reaches DevTools**: it joins `browser-net` too and talks to `browser:9223` directly, not through the proxy. The
  server keeps its own internet access on its other networks.
- **The code guard stays** (`check_url` in `tools/browser.py`): the agent's own navigations are checked before they happen, and a redirect
  into a private address resets the tab. The network layer is what catches everything the page does by itself.
- Policy adds `WebRtcIPHandling: disable_non_proxied_udp` and `QuicAllowed: false`, so nothing tries to go around the proxy.
- **The live view is the browser's own X screen (2026-11-17).** The browser container runs TigerVNC's `Xvnc` (a real X display that also
  speaks RFB) on loopback `:5900`; `socat` republishes it on `:5901` for the server on `browser-net`, like DevTools on `:9223`, never
  published. The old noVNC page (`6080`, `VIEWER_PORT`, `EGRESS_RELAY=6080=browser:6080`) is gone: it was an unauthenticated control page
  of the signed-in browser. The only way to the screen is the server's ticketed `/api/browser/sessions/{key}/vnc` socket
  (`api/browser.py`, `tools/vnc.py`), which drops pointer, key and clipboard messages of anyone who does not hold the tab. One tab owns
  the screen at a time (`VncScreen`); a second tab gets `busy` and the apps show the CDP picture stream (`tools/live.py`) instead.
  While a viewer's frames are off (`{"type":"frames","on":false}` on the live socket) its picture headers, which carry the page's address and
  title, are not sent, so the live socket sends `{"type":"meta","url","title"}` instead: once at once, then whenever either changes.
  When the screen's size changes (rotation) the app closes `/vnc` and opens it again with the new width, height and density.

Why this design: it needs no `iptables`, no `NET_ADMIN` capability and no host networking, so it works the same on Docker Desktop (Mac,
Windows) and on Linux, and all containers keep `cap_drop: [ALL]`.

## Browser setup

- **Managed policy** (`docker/chromium-policy.json`, installed root-owned to `/etc/chromium/policies/managed/` and Chrome's directory):
  component updates, metrics, feedback, sign-in and sync off; password manager and leak detection off (the vault handles logins);
  address/card autofill off; spelling service, translate, search suggestions, media router (LAN cast discovery) off; notifications
  set to **ask** (`DefaultNotificationsSetting: 3`: a site's permission reads "default", like a normal Chrome; nobody answers the
  prompt, so no site is ever granted); location and sensors and local fonts set to **ask** (stock Chrome; nobody answers, so nothing is granted); USB/serial/Bluetooth/HID denied (a grant could expose the host's devices); PDFs open in the browser (`AlwaysOpenPdfExternally:
  false`) and nothing asks for a download folder; Google update/variations/autofill/optimization hosts blocked (also refused by the proxy).
  Check it at `chrome://policy` in a tab.
- **Language and time zone**: `BROWSER_LANG` (a new install writes it to `.env` from the language of the computer Kelo is installed on, else `en-US`; an install that was already there keeps its `.env`, and setup says which keys to add; `ko-KR` when unset) sets `--lang` and `--accept-lang` (`ko-KR,ko,en-US,en`): what sites see in
  `Accept-Language` and `navigator.languages`; the server also gives every tab the same locale for dates and numbers. The time zone of
  every tab is the user's profile time zone (`Emulation.setTimezoneOverride`), so it follows a change in the app without a restart; the
  container's own `TZ` (`BROWSER_TZ`, the same: a new install writes the computer's zone, else `UTC`; an existing install keeps its `.env`; `Asia/Seoul` when unset) covers anything opened otherwise.
- **Identity: Google Chrome.** The browser is used for ordinary personal browsing on the user's behalf (shopping, bookings, mail,
  forms), so sites should treat it like the normal desktop Chrome most people use, not like an unusual or automated client. Which build
  it is comes from `BROWSER` in `.env` (`assistant setup` asks; docker/server.Dockerfile records the result in `/etc/kelo-browser`):
  - `BROWSER=chrome` (this server): **real Google Chrome stable**, installed from Google's signed apt repository
    (`dl.google.com/linux/chrome/deb`). Google publishes it for **linux/amd64 and, since mid-2026, linux/arm64** (Apple-silicon Docker
    Desktop runs arm64), checked 2026-11-08: both architectures carry `google-chrome-stable` 157.0.8103.38. Nothing about its identity is
    changed: it states Linux, as it does on any Linux desktop (the stated OS is the machine's own, see "Identity" below). The managed policy is installed to `/etc/opt/chrome/policies/managed/` (verified in `chrome://policy`
    and by `ERR_BLOCKED_BY_ADMINISTRATOR` on a blocklisted host). Built on the user's own machine; never publish an image built this way.
    On an architecture Google does not build for, the image falls back to Chromium (next point) instead of failing.
  - `BROWSER=chromium` (the redistributable default, or the fallback): Debian's Chromium, same engine, presented as the **matching
    Google Chrome release**. The entrypoint passes `--user-agent` (Google Chrome's reduced Linux string, `Mozilla/5.0 (X11; Linux x86_64)
    AppleWebKit/537.36 (KHTML, like Gecko) Chrome/<major>.0.0.0 Safari/537.36`, no "Chromium"), and
    `assistant/browser_identity.py` runs next to the browser: one DevTools connection that auto-attaches (flattened, paused until set) to
    every page, popup, new tab, cross-site iframe, dedicated/shared/service worker and worklet, and applies
    `Emulation.setUserAgentOverride` (`Network.` for workers) with `userAgentMetadata`: brands `Google Chrome` / `Chromium` / Chrome's
    GREASE brand in Chrome's own seeded order and version (e.g. M156 `"Not:A-Brand";v="8", "Chromium";v="156", "Google Chrome";v="156"`,
    M157 `"Not-A.Brand";v="99", "Google Chrome";v="157", "Chromium";v="157"`), the full version list, platform `Linux` (no platform
    version), the machine's architecture/bitness (`arm`/`x86`, `64`), not mobile, `Desktop`. (With the Chrome OS switch on, see "Identity"
    below, the platform is `Chrome OS` with that milestone's platform version from `CHROME_OS_PLATFORM_VERSIONS`.) So `navigator.userAgent`,
    `navigator.userAgentData` (incl. `getHighEntropyValues`) and the `User-Agent` / `Sec-CH-UA*` request headers all say the same Chrome.
    Known gap: a DevTools client that creates a tab *directly at a URL* (`Target.createTarget` with a URL) sends that first request with
    Chromium's own brand list (the UA string is still right); Kelo never opens tabs that way (Playwright opens `about:blank` first).
  - Both: headful on a 1440×900 screen (Xvnc, kiosk window), no "Headless" anywhere, `navigator.webdriver` `false` (Chrome only sets it with
    `--enable-automation`/headless, which are not used), language and time zone are the user's own (below).
- **Identity (2026-11-18; one view since 2026-11-19, `assistant/browser_devices.py`)**: a site can read many values about the browser, and
  every one has to agree with every other. The browser has **one view, the desktop one**: no mobile (phone) view, no phone device emulation,
  no phone identity anywhere (owner decision 2026-11-19). `browser_open` takes no `view`, and there is no tool to switch a view.
  - **Desktop = the truth, stated as the machine's own OS (Linux).** Google Chrome on this server's own CPU (`x86_64` or `arm64`): the
    User-Agent and the client hints say Linux, as they do on any Linux desktop, so nothing the browser states is overridden. The CPU, the
    language, the time zone, the GPU and the rest are the machine's own. No script runs in a tab.
    **Chrome OS switch (off).** `browser_identity.STATED_OS = "chromeos"` states a Chromebook instead: the User-Agent `X11; CrOS x86_64
    14541.0.0`, client hints platform `Chrome OS` with the platform version of the milestone (`CHROME_OS_PLATFORM_VERSIONS`), and a
    milestone with no row keeps Linux. It was tried on 2026-11-18 because some sites were thought to refuse desktop Linux by name. A
    check on 2026-11-19 (the reference agent's Coupang chat, kelo-agents reviews of 2026-11-19) found that a signed-out Linux Chrome on a server is refused by
    Coupang, and a signed-in Google Chrome that states Linux passes: sign-in decides, not the stated OS. So Linux is stated again. The
    switch stays for a site that does depend on it. `navigator.platform` is
    `Linux x86_64` in both cases, which Chrome OS reports too. Two engine settings make the truth look like an ordinary desktop: the entrypoint declares a mouse
    (`--blink-settings=primaryPointerType=4,availablePointerTypes=4,primaryHoverType=2,availableHoverTypes=2`, so `(pointer: fine)` and
    `(hover: hover)` hold), and `LANGUAGE` is set from `BROWSER_LANG` (`ko-KR` -> `ko_KR:ko`), so Chrome's own locale (Intl) matches the
    language the pages are given. Location asks (`DefaultGeolocationSetting` 3), like notifications: nobody answers, so nothing is granted.
    WebGL is SwiftShader's (software GL in the container): the renderer name, the parameters and the rendered output all say so. A GPU
    name that is not theirs is not faked (the desktop's GPU name is then the truth, not a claim). Where the host has a real GPU render node
    (`/dev/dri/renderD*`), the installer passes it in (`tools/gpu_override.py` writes `compose.override.yml`: the device and its
    render group for `browser` and `work-browser`; no node, no file; a file of the owner's own is never touched) and the browser
    entrypoint then drops the SwiftShader flags, so Chrome uses the host's driver and its real name. A Mac has no such node.
    The installer's hook is not run on a live stack from this card. A permission the browser denies (serial, USB, HID) reads
    `denied` in `navigator.permissions` where a stock Chrome says `prompt`: a small, chosen difference.
  - **Input is the mouse, as a person's.** A click, a type and a look use the mouse (`Input.dispatchMouseEvent`); an element out of view is
    brought into view with the wheel (`humanize.bring_into_view`) before the covered check. Nothing scrolls the page by script first.
  - **The covered check does not scroll.** `COVERED_JS` only reads the element's centre; the element is brought into view first, as
    above.
  - **The frames and workers of a tab** (`assistant/tools/child_targets.py`) keep the tab's language: a cross-site frame and a dedicated,
    shared or service worker of a tab in another language get the browser's own identity with that tab's Accept-Language and locale; a
    child of a tab without a language is only resumed.
  - **The work browser's frames and workers** are covered like the main browser's: its own DevTools connection (`work_connected`, started
    on each new connection of the work browser).
  - Chromium builds (`BROWSER=chromium`, below) keep `browser_identity.py`: the same desktop identity, with the real CPU architecture.
  - **Refusals (2026-11-18, card p-browser-chromeos).** A site that refuses the browser is not tried again for 6 hours (per registrable
    site, for the whole server; the browser says when it may try again). Nothing is retried automatically, and no script of a site is
    blocked or changed to get past a refusal. The pauses are kept in memory (a server restart
    clears them). The owner lists them with `GET /api/browser/refusal-pauses` and clears one with `DELETE /api/browser/refusal-pauses/{site}`;
    there is no settings screen for them yet.
    The owner's own request in the chat lifts a pause (`browser_try_site_again`, chat only); runs nobody watches keep the 6 hours.
- **Notifications (2026-11-15)**: "ask" by policy, so a site reads `default` and never `denied`. Generic, for every site; no site is named.
- **Not done yet (open, from the 2026-11-18 card)**: the live identity check (`tools/identity_check.py`) is not written or run; the
  per-user language and time zone (the app's own setting) are not in; the take-over size still uses the
  owner's screen at dpr 1; the data-kelo-* marks in the page are not removed; no WebGL per-site experiment has been run.
- **What is deliberately not done**: no canvas, audio, font, screen or timing noise; no desktop GPU name faked; no hiding of DevTools; no
  other fingerprint forging; no evasion (no solver, no cookie-less contexts). The browser stays honest about everything it is: a Chrome
  presenting as the Linux desktop it runs on.
- **How it was checked** (2026-11-08, linux/arm64, local test page and a tiny local HTTP server inside the container, no external sites):
  the existing tab, a new tab, a `window.open` popup, a cross-site iframe, a dedicated worker and a service worker all reported the same
  `navigator.userAgent`, brands and high-entropy values, and every request carried the matching `User-Agent`, `Sec-CH-UA`,
  `Sec-CH-UA-Full-Version-List`, `-Arch`, `-Bitness`, `-Platform`, `-Platform-Version`, `-Model` and `Accept-Language`, for both real
  Chrome 157 and Chromium 156 with the identity; the Chromium result was compared against what real Chrome reports.
- **Restart fix**: a restarted container kept the X server's `/tmp/.X99-lock` and could never start the display again; the entrypoint now removes it.

## What asks for approval

Looking things up never asks. `browser_open`, `browser_read`, ordinary clicks (links, tabs, filters, sorting, date pickers, "more"
buttons, cookie banners), typing into any field (a search box, the destination, dates, an e-mail address, a phone number, a name, an
address, a message) and ordinary form submits run without a card. Ask on what the step DOES, never on what is typed (the reference agent's
rule: "an ordinary browser form submit is currently allowed by default"). A step that commits something in the user's name shows an Allow/Deny card, by the step judge's flags (`tools/commits.py`, `step_judge.py`):

- **pay**: spends money (buy, order, book, subscribe, donate, top up, transfer);
- **apply**: submits an application, a registration for a program, event or benefit, an official record or a draw entry;
- **send**: sends or posts something to people or services (a contact form that sends a message asks here);
- **delete**: deletes or cancels something (an order, a booking, a subscription, an account);
- **optout**: unsubscribes, withdraws consent, closes a membership;
- **account**: signs up or registers;
- **security**: changes how the account is protected or reached (an app password, 2-step verification, a device); always asks;
- **typing** asks in exactly two cases, both tied to money or sign-in, not to words: a card number (by value: 13-19 digits that pass the
  Luhn check; payments go through the checkout tools) and a field of input type `password` or autocomplete `current-password`,
  `new-password` or `one-time-code` (sign-ins go through `browser_login` and the vault).

The judge being unavailable (or answering badly) asks too: a step Kelo could not judge is never passed. Ordinary form submits run without
a card unless the step judge finds they spend, send, delete, sign up, apply, opt out or change account security, as in the reference. The
privacy guard is separate: secrets and the owner's own details in typed text are still checked where they were.

The judgement reads the element just before the step (`TARGET_JS`, at most 1.5 s): its visible words, `aria-label`, role, whether it is
a link to another page (a long link text is a result or a product card, so following it only looks), the form it belongs to and the
page it is on. When the element cannot be read, the selector's own words are judged by the step judge. The judgement is generic (no
site has a rule of its own). "Allow on this site" rules never
cover a payment-like click. Payments still go through `confirm_purchase`; after it is approved the few committing steps that finish the
purchase on the same site need no second card. Sign-ins (`browser_login`), uploads and one-time codes ask exactly as before.

### After paying: the receipt is checked

After a payment Kelo reads the confirmation page and calls `purchase_result` (`tools/purchase.py`, the checks in `receipt.py`) with the
order number, the total charged, the items and the cancel terms the page shows. The server compares them with what the owner approved
(a higher total, another item, option or quantity is a mismatch; a lower total is fine and said). The owner's rules (2026-11-23):

1. A charge that differs is never cancelled by Kelo. The order is recorded as placed with the difference noted, the owner gets one
   urgent notice, and the report says in one line the approved amount, the shop's amount, what differs and the order number, with
   the page's cancel terms when it gave any, and offers to cancel.
2. Cancelling is a separate task, done only when the owner asks; its cancel click asks like any other deletion.
3. Before the press nothing changes: a higher total or changed terms are refused and need a new approval.

If a task ends with a paid order whose receipt was never checked, the report ends with one line saying so and asking the owner to check
the order.

To have every click and typing step ask, as before, set `ASSISTANT_APPROVE_BROWSER_ACTIONS=1` in `.env` (default `0`).

## Page pop-ups (alert, confirm, prompt)

A page's own pop-ups (JavaScript `alert`, `confirm`, `prompt`, and the question a page asks before it is left) are answered the moment
they open (`BrowserSession._watch`; the rules are in `tools/page_dialogs.py`, owner report 2026-11-19):

- **OK** only for the user: they hold the tab (the pop-up came from their own tap), a purchase window they allowed on that site
  is open, or it is a step of the order they asked for (`Orders.dialog_ok`).
- Otherwise an **alert** (only OK; closing it chooses nothing) is closed and a **question** (confirm, prompt, leaving the page, a kind
  the browser did not name) is answered **Cancel**. Its words come from the site, only words would tell a sign-in question from
  "delete?", "pay?", "leave?" or "send?", nothing is judged by word lists, and a wrong yes cannot be taken back: no chat step and no job
  says yes on its own.
- The model's next page reading has a note per pop-up (`dialog_note`): its kind and full words (fenced as page data), the answer and what
  it means (Cancel = the step that opened it did nothing), how many times the same pop-up came on that page in a row, and the general
  next step: a sign-in question -> the usual sign-in path (a saved login: the site's own sign-in page and `browser_login`; a job without
  one: report `needs_input`; the chat: `request_login`, or the owner signs in by taking over), anything else -> another way on the page,
  else ask the owner (a job: `needs_input`), who can answer it by taking over the browser.
- A click (or a click at a point, or a drag) whose page did not change and whose only pop-ups were questions answered Cancel counts as a
  click that changed nothing (`last_click_changed_nothing`, `DIALOG_ONLY_NOTE`): the same click is not repeated. An alert or an OK still
  counts as a change (the page may have acted).
- Native pop-ups are never in the live picture or on the X screen. The live view's `status` carries `dialog` (the newest pop-up while the
  tab still shows the address it came from, 60 s at most; server.py LIVE VIEW API) and the apps show its line under the status strip
  ("The page asked: “…” Kelo answered Cancel."). Apps that do not know the field ignore it.

## The work browser

Scheduled and background tabs run in a second browser, the work browser (the `work-browser` container, same image as the browser). The
owner's chat tabs and the purchase sign-in stay in the main browser.

- Which tabs: every tab whose key starts with `schedule:` or `task:` (schedules, watchers and their site tabs, the checklist, Work-page
  tasks and jobs handed off from a chat). Chat tabs (`owner`, a device id) and `buy:` tabs stay in the main browser (`work_browser.work_tab`).
- Each work tab has a context of its own in the work browser, and it starts empty. A site's sign-in (its cookies, and the keys of its local
  storage) is copied in from the owner's browser right before the tab's first document request to that site, once per site and tab
  (`SEED_PER_SITE`; the hook is a context route plus a DevTools `Fetch` pause, so a redirect to another host is seeded too). A copy that
  fails is said on the tab's next reading, and the page then loads without it. Only the sites a task goes to are copied, never the whole jar.
- When the work tab closes, what it changed on every site it touched goes back to the owner's browser, value by value: a changed or new
  cookie or storage key is written only where the owner's browser still holds the value the tab started from (compare-and-set). A value the
  owner changed meanwhile is kept; a deletion is never written back, so a job that signs out never signs the owner out. Two tabs on one site:
  the first to close wins. The log has counts only (written, left), never a value.
- A job's tab is told once per site, on its first reading of that site, when the copy found no sign-in for it in the owner's browser:
  nothing at all for that site, or cookies but no `browser_sign_ins` record of a sign-in there. The note names a saved login of the site
  (browser_login with via) or says to ask the owner. Cookie names are never used to guess. The log line `work browser: tab ..., site ...: N
  cookies copied of M in the source, <state>` is in the server's container log (counts, sites and tab keys only).
- Research jobs (`kind: research`) browse signed out: their tab starts empty, nothing is copied in and nothing is written back.
- The owner's browser keeps session sign-ins (a sign-in without "stay signed in") across a restart: `entrypoint.sh` starts it with
  `--restore-last-session` (Chrome deletes session cookies at start otherwise; the profile preference `session.restore_on_startup = 1`,
  still written, did not keep them on its own) and removes the saved tabs first, so none reopen. Checked live in `test_work_seed_live.py`
  with the full browser (`channel="chromium"`; the headless shell has no session restore). Known limit: Chrome writes cookies to disk in
  batches of about 30 s, so a sign-in made seconds before a container stop can be lost. The work browser never has it.
- A refusal of a signed-out browser leads to sign-in: when a site refuses and Kelo holds no sign-in for it, the pause note says so and a
  15-minute sign-in pass opens (a saved login, then the owner's card, then take-over). A pass ends with its outcome; a site the owner signs
  in to by hand ends its pause.
- Kelo's browser sign-ins are listed in the Keychain (sites and times only, no cookie or value): `browser_sign_ins` rows written when a saved
  login succeeds, when the owner signs in by hand during a take-over, and touched (at most every 10 minutes) when the browser goes to a
  signed-in site. The owner can sign the browser out of a site there (`DELETE /api/browser/sign-ins/{site}`); a saved login stays.
- Forced differences from the reference model, in one list:
  **F1** one always-on owner browser; its profile is the store (no second copy on disk). **F2** compare-and-set write-back, no whole-unit
  replacement, deletions not written. **F3** no lease wait: the store is the owner's live browser. **F4** cookies and local storage only
  (no IndexedDB or file-system storage over stock Chrome). **F5** delegated chat jobs run in the work browser, not on the owner's screen.
  **F6** a tool plus notes (`browser_login`) instead of a separate login agent. **F7** a named profile is sealed units in Kelo's database,
  not a Chrome profile folder.
- Nothing is kept: the work browser starts with an empty profile folder (`BROWSER_EPHEMERAL=1`), and its work contexts are closed with their
  tabs. A restart of the work browser or of the server ends its contexts; a resumed job opens a new work tab with a fresh copy.
- No fallback: when the work browser does not answer, a work tab's step fails with a note saying so, and the job reports itself blocked.
  The main browser is never used for a work tab.
- Live view: the work browser has its own X screen (`WORK_VNC_PORT`, 5903). Watching or holding a work tab uses that screen, so it never
  moves the owner's screen, and the owner's tab never makes a work tab "busy". A new window of a job's tab brings the held work tab forward.
- Downloads from a work tab use the work browser's own DevTools session and its context, into the same download folder.
- Limits: no hard cap by default (the owner's decision). A size (Minimum, Recommended) gives the work browser a share of RAM and CPU,
  weight 1.5 against the browser's 2.0 (owner decision 2026-11-18). `assistant limits` can set `WORK_BROWSER_MEMORY` and `WORK_BROWSER_CPUS`,
  shown next to the browser's own numbers. Under memory pressure the work browser is ended first (`oom_score_adj: 500`), and when both browsers are busy
  it gets half the CPU weight (`cpu_shares: 512`).
- Setting: `WORK_BROWSER_CDP_HOST` (compose.yml sets it to `work-browser` on setups that have the work browser; not set or empty = off,
  every tab in the main browser as before) and `WORK_BROWSER_CDP_PORT` (default 9225).
- Known limit: a site that rotates its sign-in token on every use may sign the main browser out after a job used the copied cookie. The
  next chat on that site signs in again (the vault fills it in).

## Signing in: saved logins, click-first

- A saved login is the login of its whole site (the registrable domain, public-suffix aware: `a.github.io` and `b.github.io` are two
  sites), plus the short `SAME_SERVICE` list. `request_login` never raises a second fill-in card for another address of a site that has a
  saved login, whatever name is asked for; a second account on one site only with `another_account=true` and its own name (browser_login
  then picks by name). Open fill-in cards of one site replace each other. Stored hosts are never rewritten (they are bound into the
  sealed value); matching is at read time.
- Click-first: the browser opens an address directly only to get onto a site (its home page, an address the user gave, a job's start
  address, a search result); within a site it moves by the site's links, menus, buttons and own search box. `browser_login` on a page
  without a sign-in form types nothing and says so; with `via` (the ref of the site's own sign-in link or button) it clicks that like a
  person (only an element that just opens something; anything that may change something goes through browser_click and its card), checks
  the new page is the login's site, and fills the form there. It never jumps back: the result says where the job was.
- Stay signed in: before typing, `browser_login` gives the agent the form's unticked boxes and switches; the agent picks the one that keeps
  the browser signed in by its words (`keep`) or `keep="none"`. That second call is part of the approved sign-in for 120 s (no second
  card). Only Kelo's own sign-ins; the owner's hand sign-in is never touched.
- A checkout job starts at the shop's home page and clicks to the cart; the cart address the chat gives is not opened.

## Task windows and tabs

The chat has no web work (owner decision 2026-11-19): every piece of web work is a browser job, and a job has one window. A task key
(`task:<job>`, `schedule:<id>`, a chat key for the tools the owner asks for) owns a window with its own tabs (`tools/task_window.py`):

- A page the job's page opens (a link with a new window, `window.open`) is a new tab of the same window and becomes the active one.
  Closing the active tab goes back to the tab that opened it (with a note), or to the last tab left. Closing the task closes all of its tabs.
- `browser_tabs(action, tab?)`: `list`, `switch`, `new`, `close`. A page reading starts with `[tab t2 of 3: <title>]` when the window has more
  than one tab. The last tab cannot be closed (it closes with the task). `new` is offered for work, private and profile windows; in the owner's
  main browser Chrome opens the new tab in a window of its own (live check, headless), so it is not offered there.
- Two notes in a reading state facts only, never advice: a page text that was read before in this window says how
  often it was read and which tabs are open (no "switch" sentence: the way back is told only where a step changed the tab set); and each window
  open over the page now (a dialog or layer of the page or of one of its frames, `page_notes.LAYERS_JS`) has one line `[Open over this page
  now: <label>]`, its label fenced, when there is one (none: no line). The page and its frames are read at once, each within one
  `FRAME_SECONDS`, so a page with frames that never answer costs about one `FRAME_SECONDS` per reading, not one per frame.
- Every tab title and address reaches the model only inside a fence, each with its own budget (the page's budget is not spent on it):
  the header's title and address, each row of the tab list (one label per tab, cut by the existing told cut if longer), the page's
  own `Title:` line and the notes that carry an address. The ids, the active mark, the opener and the way back are the app's words.
  The apps' list shows each title shortened with `told` at the width tab titles had before (200), the addresses whole.
- Take-over, the VNC screen and the live picture show only the task's window. Switching a tab brings it to the front on the screen that
  holds it and the live picture follows at once. While the owner holds the window, tab opens, switches and closes are written to the take-over
  journal (tab id and host only). A page the owner opens by hand (Ctrl+T, a link, Ctrl+N) joins the held window; one nobody holds is closed.
- The live view shows the window's tabs as one row of chips under the top bar (title cut to one line, the active one selected). While this
  device holds the window a tap switches and a small mark closes a tab (`POST /api/browser/sessions/{key}/tabs/{tab}`, `{"action":
  "activate" | "close"}`, only the holder; the last tab answers 409). While watching, the chips only show where the agent is.
- Opening the same site twice for one request: a chat that already has a running job on a site continues that job (`worker_message`),
  it does not open the site again.

## Browser profiles

The default profile is the owner's own browser: every task uses it unless a profile is given. A **named profile** is another account on the
same site: a set of **site units** (cookies and local storage of one site) sealed in the server database with the vault's sealer
(`browser_profiles`, `browser_profile_units`; a locked Keychain means no named profile can be opened, and the step says so).

- A window is opened in one profile for its whole life. Its context starts empty and gets each site's unit right before the site's first
  document request, like the default profile; at close what changed goes back to the unit with the same compare-and-set rule. The
  owner's browser is never read for a profile window. A chat tab with a profile gets a context of its own in the main browser; a job's
  tab uses the work browser. Buy tabs never take a profile; research jobs and private tabs ignore it.
- Made only when the owner asks: `browser_profiles(action: list | create, label?)` in the chat, `browser_profile_delete(profile)` with a card;
  `delegate(kind: browser, profile)` and `browser_open(url, profile)` (a window not open yet) use one. A resumed job opens in its profile again.
- Keychain: a "Browser profiles" card lists each profile with the sites it is signed in to (never a cookie or a value); a profile's page
  signs it out of a site (`DELETE /api/browser/profiles/{id}/sites/{site}`) or deletes it (`DELETE /api/browser/profiles/{id}`). There is
  no create button: profiles are made by asking Kelo.

## Looking things up without the browser

`web_search(query, count?)` and `web_fetch(url, start?)` (`tools/web.py`) read the web from the server itself, for every model and
without a key. Search uses DuckDuckGo's HTML endpoint (a form POST; no key, no JavaScript) and falls back to Bing's RSS
results when DuckDuckGo answers with its robot check or nothing; requests to one engine are spaced a second apart. `web_fetch` returns
a page as readable text (title, main content without menus and footers, 12,000 characters per call; `start` reads on). Both follow the
server's rules for outward reads (`watchers.public_get`, `netguard.py`): public http(s) only, the standard port, no credentials in the
URL, names that resolve to public addresses only, the connection pinned to the checked address, every redirect (at most 3) checked
again, 20 s and 2 MB at most, an honest `User-Agent` (`Kelo/1.0`).

**When a read asks.** A search asks no card. A read asks no card until outside text (a page, a mail, search results) has reached the
run. An address that a search of the same run listed is read with no card when it is read exactly as listed (`data_trail.note_found`,
`found_link`). The scheme, a default port, a fragment, the letter case of the host and a trailing dot on the host do not matter. Any
other host is compared as written: straße.de and strasse.de are two sites, so two writings that differ ask. The path and the query must
match exactly. Any other address read after outside text (a link a page gave, a changed result) asks when its site is one the owner did
not name (`outside_rule.py`, docs/security/prompt-injection.md). `browser_open` follows the same rule: a search result opened as listed asks
no card, while signing in and paying there ask as always. For a listed address the privacy guard and the data trail still check the owner's
values. A run whose outside text the injection watch judged hostile gets no exception.

**Limits.**
- The injection watch judges outside text in the background (`judge_later`). The step right after a hostile page can still use the
  exception; it never applies when the judge is off or has not answered.
- The search query itself is not checked by any rule (unchanged). The exception relies on the search engine returning addresses it
  indexed. A backend that echoed the query into a result address would put text Kelo wrote into a listed address; then only the checks
  for the owner's values stand.
- Redirects are followed as before: each hop is checked for a public address (`netguard.py`, at most 3), and the redirect target gets no
  card of its own.
- Unattended runs. A self-started run (`turn.self_started`: its steps are skipped, never carded, turn_engine.py) gets no exception for
  `browser_open`. A job a self-started run hands over with `delegate` is self-started too (`workers.parent_self_started`). For `web_fetch` the exception applies there as well, as the existing `given` rule already allowed a self-started run to read
  a link its outside text gave. A scheduled run, and a job it handed off with `delegate` (`parent_source` "schedule:<id>"), gets the
  exception for `web_fetch` only: `browser_open` of a listed address there still asks, with a card and a push (owner 2026-11-26, item 22). An
  owner-started background job gets the exception for both, because its cards are shown to the owner.
- Where `browser_open` opens. A background job's tab (`task:` or `schedule:`) opens in the work browser (a separate browser that
  copies the main browser's cookies when the tab opens) when `work_cdp_host` is set. Otherwise it opens in a window of the main browser's
  own context, which is the owner's persistent profile. A chat tab uses the main browser.

Search uses DuckDuckGo's HTML endpoint (a form POST; no key, no JavaScript) and falls back to Bing's RSS
results when DuckDuckGo answers with its robot check or nothing; requests to one engine are spaced a second apart. `web_fetch` returns
a page as readable text (title, main content without menus and footers, 12,000 characters per call; `start` reads on). Both follow the
server's rules for outward reads (`watchers.public_get`, `netguard.py`): public http(s) only, the standard port, no credentials in the
URL, names that resolve to public addresses only, the connection pinned to the checked address, every redirect (at most 3) checked
again, 20 s and 2 MB at most, an honest `User-Agent` (`Kelo/1.0`). Results are untrusted content, like a page in the browser. A page that
refuses plain requests (HTTP 403 and the like) or shows nothing without JavaScript says so, and the agent opens it in the browser
instead. The agent is told to answer lookups and price comparisons this way in the chat, not as a background job.

## Tools

| Tool | What it does | Approval |
|---|---|---|
| `browser_downloads` | lists what pages of this tab downloaded (name, size, state, site) | no |
| `browser_save_download(name, save_as?)` | copies a finished download into the user's Results (files/; programs refused by name and by first bytes) | no |
| `browser_upload(selector, files)` | sets `uploads/...` or `files/...` into a file input (≤ 10 files; any size: a file over the browser driver's one-piece limit is handed into the page in pieces) | every time, card names files and site; never remembered |
| `browser_save_pdf(name?)` | the page as a PDF in Results (files/) (`Page.printToPDF`) | no |
| `browser_private(on, use_login_of?)` | a private context for a sensitive one-off visit; nothing kept; optionally copies one site's sign-in in | no |
| `browser_site_state(action, site)` | save / load / forget / list a site's cookies + local storage (memory only, 12 h) | no |
| `find_login_code(site?, selector?, submit?)` | looks in connected mailboxes (last 15 min) for a code from that site; the card shows it; typed only after Allow | every time; never remembered |

Downloads: the browser writes them to the `browser-downloads` volume (`/downloads`, files named by download id); the server mounts it
read-only (`BROWSER_DOWNLOADS_DIR=/browser-downloads`) and copies a file only when asked. Executables are cancelled in the browser before
they finish; files older than a day are deleted by the browser container. A download has no size limit, but one that would leave the
disk with less than `DISK_KEEP_FREE_BYTES` free (hosting/capacity.py, the margin uploads keep) is cancelled - only that download, checked
on every progress event; the browser deletes its partial `<id>.crdownload` file, and the tab's next reading tells the agent, with the
user's words (`DOWNLOAD_DISK_NOTE`). What the downloads that started earlier still have to write (known sizes) counts as taken, so a later
download stops first and never an earlier one; a cancel the browser did not take is sent again on that download's next progress event.

Pace of input (`tools/humanize.py`): the agent handles pages the way a person at that browser would. The pointer keeps its place per tab
and moves to a target along a curved, eased path with a little tremor (longer and slower for far or small targets, now and then a slight
overshoot and correction); a click lands on a random point inside the element, near its middle and away from its edges, with a short
press. An element out of view is first reached with uneven mouse-wheel steps. Text is typed key by key with uneven gaps (longer after
spaces and punctuation, sometimes a short pause); passwords, card details and one-time codes are typed exactly, never with a typo, and
never logged. After a page loads the agent looks at it for about 1–2 seconds before reading or acting. Anything that cannot be done this
way (an element without a box, a field that is not an input) falls back to the plain instant click or fill. All timings are in
`humanize.Timing`; `ASSISTANT_HUMAN_INPUT=0` turns it off, `ASSISTANT_HUMAN_INPUT_SEED=<n>` makes it repeatable.

Human checks: Cloudflare (interstitial and Turnstile), reCAPTCHA, hCaptcha, DataDome, PerimeterX/HUMAN, Arkose, GeeTest and AWS WAF are
recognised from response headers, frames, DOM marks and titles (`tools/challenge.py`), not from words on the page. Invisible widgets do
not count. The agent may first try a check itself in the page, at most twice (each page reading that still shows it ends a try), with
its normal browser steps and `browser_human_check` (a picture of the page, a click, a drag (a slider) or keys on the check itself only, or hand it over
now). No outside solving services or paid solvers, and nothing that changes the page's or the site's scripts. After the tries, or
when the agent says it cannot do this kind, the check is handed to the user exactly as before: the step waits on a pending
`human_check` item (live view, follow-up), or, where no hand-over runs, the chat gets a `browser_check` event and, in an unattended
run, a notification. Rate limits, locked accounts and refusals still mean stop and tell the user.

Takeover journal: while the user controls a tab, an isolated-world script (invisible to the page) records clicks (labels), field changes
(short values of plain fields only; never password, card, security-code or one-time-code values) and navigations. When control returns
the agent gets a short summary with its next look at the page.

Step pictures: background jobs and automatic runs keep a small JPEG and a manifest line per browser step (last 300 / 60 MB per tab,
14 days): `GET /api/browser/sessions/{id}/history`.

One-time codes: the code lives only in memory between being found and being typed (or declined); the approval log and notifications
keep a masked form, and the model is told only that a code was found and how many digits it has.

**Reads for a job the owner asked for (2026-12-03).** A run the owner asked for (his own chat message, a schedule or watcher he set
up, a task handed over from the work screen, an offer he tapped, a job any of those started; never a run Kelo started on its own) reads
and opens the sites it needs without the outside-text card, once the injection judge has answered for every outside document of the
run and none steers Kelo (`InjectionWatch.verdicts`; no answer or a flagged run keeps the card). What is done on a page (clicks, typed
values, payments, sign-in, sending) keeps its rules, and so do the privacy guard and the data trail. A read card that stays is asked once
per host in a whole job tree (`run_asks.TreeAllows`, root = `Activity.root_task`). A site the owner saved with "always" (a recipient
allow or a web-read rule) counts as named for reads only.

A chat turn counts as asked for when it answers his own message or a button he tapped (the stored author, `Turn.owner_tap`); a forwarded message
and a turn the server wrote (a Nest share) are not his words, so their reads and their jobs' reads ask. A job keeps what was recorded of the run
that handed it work (`workers.parent_source`, `parent_kelo_words`, `parent_owner_tap`); the reply that goes on after he saved a key keeps what
the asking run was (`secret_requests.run_asked`). A read allowed in a run or a job tree, and a saved "always", match by registrable domain
(Public Suffix List): `github.io` does not cover `evil.github.io`. `InjectionWatch.end_run` drops a finished run's per-run state.
