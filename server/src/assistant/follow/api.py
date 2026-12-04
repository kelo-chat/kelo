"""Follow API routes and agent tools."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from ..agent.fence import data
from ..agent.loop import Tool
from ..mail_plans import SAID_MAX, address_of, item_label, norm_ref, sender_view, shown_address, when_text
from ..i18n import N_, t
from ..tools.connect_tools import asked_in_chat
from .items import item_when  # noqa: F401 - the item's day and time, as the reminder says them too
from .plan import plan_leads
from .runner import FollowRunner
from .store import FollowStore
from ..tool_error import ToolError


def follow_day(it: dict[str, Any]) -> str:
    """The all-day item's own first day (YYYY-MM-DD), else "": the day to show, whatever zone the viewer is in."""
    from .items import _own_day
    return _own_day(it.get("refs") or {})


def item_view(store: Any, it: dict[str, Any]) -> dict[str, Any]:
    """One follow item as the apps show it (GET /api/follow items; GET /api/carried uses the same shape for the items inside a work item)."""
    checks_out = []
    for ch in store.list_checks(item_key=it["key"]):
        last = store.last_reading(ch["id"], ok_only=True)
        checks_out.append({
            "kind": ch["kind"],
            "fields": ch["fields"],
            "from": ch["from_offset"],
            "until": ch["until_offset"],
            "state": ch["state"],
            "last": last["fields"] if last else None,
            "next_at": ch.get("next_at"),
            # a check waiting for the month (an allowance used up) keeps its reason in "note" and counts no errors
            "paused": ch["state"] == "active" and bool(ch.get("last_error")) and not ch.get("consecutive_errors"),
            "note": ch.get("last_error") or "",
        })
    preps_out = [{"what": p.get("what", ""), "when": p.get("when", ""), "state": p.get("state", "later")} for p in it.get("prep", [])]
    return {
        "key": it["key"],
        "kind": it["kind"],
        "title": it["title"],
        "event_title": it.get("outside_title") or "",   # the item's own name as its writer gave it (an app may show it quoted); "title" is the label
        "starts_at": it["starts_at"],
        "all_day": bool((it.get("refs") or {}).get("all_day")),   # no time was given: the apps show the day only
        "day": follow_day(it),   # an all-day event's own day (apps that do not know the key ignore it)
        "checks": checks_out,
        "prep": preps_out,
        "plan": it.get("plan", {}),
        "state": it.get("state", "planned"),
    }


def follow_routes(app: Any, runner: FollowRunner, auth: Callable[..., Any]) -> None:
    """The FOLLOW-THROUGH API: GET /api/follow, POST /api/follow/{key}/stop, POST /api/follow/{key}/replan, DELETE /api/follow/{key}."""

    @app.get("/api/follow", dependencies=[Depends(auth)])
    async def get_follow_items() -> dict[str, Any]:
        return {"items": [item_view(runner.store, it) for it in runner.store.list_items()], "usage": runner.usage()}

    @app.post("/api/follow/{key}/stop", dependencies=[Depends(auth)])
    async def stop_follow_item(key: str) -> dict[str, Any]:
        it = runner.store.get_item(key)
        if it is None:
            raise HTTPException(404, f"no such follow item: {key}")
        runner.store.stop_item(key)
        return {"ok": True, "key": key, "state": "stopped"}

    @app.delete("/api/follow/{key}", dependencies=[Depends(auth)])
    async def remove_follow_item(key: str) -> dict[str, Any]:
        done = runner.remove(key, tell=True)
        if done is None:
            raise HTTPException(404, f"no such follow item: {key}")
        return {"ok": True, "key": key, "state": "removed", "series_off": done["series"]}

    @app.post("/api/follow/{key}/replan", dependencies=[Depends(auth)])
    async def replan_follow_item(key: str) -> dict[str, Any]:
        state = await runner.replan(key)
        if state is None:
            raise HTTPException(404, f"no such follow item: {key}")
        return {"ok": True, "key": key, "state": state}


STATE_WORDS = {"later": "waiting until its window", "planned": "planned", "watching": "being watched", "done": "done",
               "stopped": "stopped"}
LIST_MAX = 40   # items the list tool prints in one page (the soonest ones); a page size: the list says how to get the next one


def _offset(args: dict) -> int:
    try:
        return max(0, int(args.get("offset") or 0))
    except (TypeError, ValueError):
        return 0
SOURCE_WORDS = {"calendar": "calendar", "mail": "mail", "order": "order", "goal": "goal", "chat": "chat"}
CARD_SOURCE_WORDS = {"calendar": N_("calendar"), "mail": N_("mail"), "order": N_("order"), "goal": N_("goal"), "chat": N_("chat")}   # the card says it in the owner's language


def item_does(it: dict[str, Any], checks: list[dict[str, Any]]) -> str:
    """What Kelo does for the item, in a few words: its reminders, what it watches, what it prepares."""
    plan = it.get("plan") or {}
    parts = []
    lead = [sp for sp, _ in plan_leads((plan.get("tell") or {}).get("lead"))]
    if lead:
        parts.append("reminds before it (" + ", ".join(str(x) for x in lead) + ")")
    for ch in checks:
        parts.append(f"watches {ch['kind']} ({ch['state']})")
    preps = it.get("prep") or plan.get("prep") or []
    if preps:
        parts.append(f"prepares {len(preps)} thing(s)")
    if (plan.get("tell") or {}).get("on_change") and checks:
        parts.append("tells the owner about changes")
    return "; ".join(parts) or "keeps it on the list only"


def claim_line(c: dict[str, Any], local: Callable[[float], str], told_only: bool = False) -> str:
    """One open claim of an item, said as what the mail says: its sender, its date, what it says and the words it quotes."""
    what = "says it is cancelled" if c["says"] == "cancels" else f"says it now starts {c['start_local'] or 'at another time'}" + (
        "" if c["start_zone"] or not c["start_local"] else f" ({t('time zone not known')})")
    quote = f' "{c["said"][:SAID_MAX]}"' if c.get("said") else ""
    return f"a mail from {sender_view(c['sender'])} (sent {local(c['mail_at'])}) {what}{quote} " + (
        "(only told: this is the owner's calendar event, a mail cannot change it)" if told_only
        else f"(not taken; mail {c['id'].rsplit(':', 1)[-1]})")


def follow_tools(runner: FollowRunner, mail_plans: Any = None) -> list[Tool]:
    """Agent on-demand tools: follow_list, follow_stop, follow_remove, and (with `mail_plans`) follow_confirm_change."""

    async def follow_list(_args: dict[str, Any]) -> str:
        items = runner.store.list_items()
        if not items:
            return "Kelo keeps nothing for the owner right now."
        tz = runner.tz
        lines = [f"Kelo keeps {len(items)} item(s) for the owner (the owner's local time), soonest first:"]
        offset = _offset(_args)
        for it in items[offset:offset + LIST_MAX]:
            checks = runner.store.list_checks(item_key=it["key"])
            state = STATE_WORDS.get(it.get("state", "planned"), it.get("state", "planned"))
            source = SOURCE_WORDS.get(str(it.get("source") or ""), str(it.get("source") or "unknown"))
            from_mail = str(it.get("source") or "") == "mail"
            from_calendar = str(it.get("source") or "") == "calendar"
            where = f", {it['place']}" if it.get("place") and not from_mail else ""
            links = getattr(runner, "links", None)   # the work item it is linked to (carried.py), named in the line
            work = links.work_of(it["key"]) if links is not None else None
            tie = f"; work item #{work}" if work is not None else ""
            title = item_label(it)   # a mail item's title is the mail's wording: here it is built by code (mail_plans.item_label)
            lines.append(f"- {item_when(it, tz)} {title} (from {source}{where}; {state}{tie}; key {it['key']})")
            if it.get("outside_title"):   # the words someone else wrote: marked, so the loop fences them
                lines.append("    its own name, as written by the sender: " + data(it["outside_title"]))
            refs = it.get("refs") or {}
            if refs.get("what") and not from_mail:
                lines.append(f"    what: {refs['what']}")
            if refs.get("quote") and not from_mail:
                lines.append(f"    the owner's words: {refs['quote']}")
            lines.append(f"    Kelo: {item_does(it, checks)}")
            if mail_plans is not None:   # what a later mail said of this booking: told, not taken (mail_plans.py)
                plan_key = mail_plans.plan_key_of([it["key"], *(it.get("aliases") or [])])
                claims = mail_plans.open_claims_of(plan_key) if plan_key else []
                for c in claims[:LIST_MAX]:   # the first claims stay; a flood is counted, not printed
                    lines.append("    " + data(claim_line(c, lambda ts: datetime.fromtimestamp(ts, tz).strftime('%Y-%m-%d'), told_only=from_calendar)))   # the mail's words: outside text
                if len(claims) > LIST_MAX:
                    lines.append(f"    (+{len(claims) - LIST_MAX} more reports of this item not shown)")
        if len(items) > offset + LIST_MAX:
            lines.append(f"(+{len(items) - offset - LIST_MAX} more; call follow_list again with offset={offset + LIST_MAX} for them)")
        return "\n".join(lines)

    async def follow_stop(args: dict[str, Any]) -> str:
        key = str(args.get("key") or "").strip()
        if not key:
            return ToolError("Error: key is required to stop following.")
        it = runner.store.get_item(key)
        if it is None:
            return f"No follow item found with key {key}."
        runner.store.stop_item(key)
        return f"Stopped watching {it['title']} ({key})."

    async def follow_remove(args: dict[str, Any]) -> str:
        key = str(args.get("key") or "").strip()
        if not key:
            return ToolError("Error: key is required to remove a follow item.")
        it = runner.store.get_item(key)
        done = runner.remove(key, tell=False) if it is not None else None   # the agent tells the owner by itself
        if done is None:
            return f"No follow item found with key {key}."
        line = f"Removed {it['title']} ({key}) from the list; Kelo will not add it again."
        if done["series"]:
            line += (" It repeats: its other dates are off the list too and Kelo will not follow this repeating event again. "
                     "Tell the owner this once.")
        return line

    def _stop_card(text: str):
        async def describe(args: dict[str, Any]) -> str:
            key = str(args.get("key") or "").strip()
            it = runner.store.get_item(key) or {}
            source = t(CARD_SOURCE_WORDS.get(str(it.get("source") or ""), N_("unknown")))
            # the label (the stored title) and when it is; never the words someone else wrote on the event or in the mail
            return t(text, label=it.get("title") or key, when=item_when(it, runner.tz) if it else "", source=source)
        return describe

    async def _known_key(args: dict[str, Any]) -> str | None:
        key = str(args.get("key") or "").strip()
        return None if key and runner.store.get_item(key) is not None else (
            "Error: key is required." if not key else f"No follow item found with key {key}.")

    def claim_of(args: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """The open claim a call names: (claim, "") or (None, why not)."""
        key = str(args.get("key") or "").strip()
        mail = str(args.get("mail") or "").strip()
        if not key or not mail:
            return None, "key (the item) and mail (the id of the mail that reported the change) are required."
        it = runner.store.get_item(key)
        if it is None:
            return None, f"No follow item found with key {key}."
        if str(it.get("source") or "") == "calendar":   # the calendar owns the item: a mail's report of it is told, never taken (even with Allow)
            return None, ("That event is the owner's calendar event: changes to it are made in his calendar, and a mail cannot change it. "
                          "Kelo only tells what the mail says.")
        plan_key = mail_plans.plan_key_of([it["key"], *(it.get("aliases") or [])])
        if not plan_key:
            return None, "That item does not come from a booking mail: no mail reported a change of it."
        claim = mail_plans.claim_for(plan_key, mail)
        if claim is None:
            return None, f"No change reported by mail {mail} is waiting for this item (follow_list shows them)."
        return claim, ""

    async def confirm_validate(args: dict[str, Any]) -> str | None:
        claim, why = claim_of(args)
        return None if claim is not None else why

    def card_of(args: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
        """(claim, the plan as kept now, the card text) for the call. The text is built here from validated fields and fixed words: the
        mail's own wording is not in it, and the same-sender and same-reference answers come first (the apps cut a card's detail)."""
        claim, _ = claim_of(args)
        if claim is None:
            return None, None, ""
        it = runner.store.get_item(str(args.get("key") or "").strip()) or {}
        plan_key = mail_plans.plan_key_of([it.get("key", ""), *(it.get("aliases") or [])])
        now_plan = mail_plans.plan_now(plan_key) if plan_key else None
        local = lambda ts: datetime.fromtimestamp(ts, runner.tz).strftime("%Y-%m-%d %H:%M")  # noqa: E731
        kept = t("no booking") if now_plan is None else t("cancelled") if now_plan["changes"] == "cancels" else when_text(now_plan, local)
        says = t("it is cancelled") if claim["changes"] == "cancels" else t("it starts {when}", when=when_text(claim, local))
        mine, theirs = shown_address(claim["sender"]), shown_address(now_plan["sender"]) if now_plan else ""
        same_sender = bool(address_of(claim["sender"])) and now_plan is not None and address_of(claim["sender"]) == address_of(now_plan["sender"])
        ref_a, ref_b = norm_ref((now_plan or {}).get("refs", {}).get("booking")), norm_ref(claim["refs"].get("booking"))
        ref = t("not given in one of the two mails") if not ref_a or not ref_b else t("yes") if ref_a == ref_b else t("no")
        lines = [
            t("Same sender address as the booking mail: {answer}", answer=t("yes") if same_sender else t("no")),
            (t("Same booking reference: {answer}", answer=ref)),
            t("Take a mail's report into the booking: {label}", label=item_label(it)),
            t("Kept now: {kept}", kept=kept),
            t("The mail says: {says}", says=says),
        ]
        differs = _differs(now_plan, claim)
        if differs:
            lines.append(t("The mail also differs in: {what}", what=", ".join(differs)))
        none = t("an address that cannot be shown")
        lines.append(t("Mail sender address: {mine}; booking mail address: {theirs}", mine=mine or none, theirs=theirs or none))
        lines.append(t("Mail {id}", id=re.sub(r"[^\w.@<>+-]", "", claim["id"].rsplit(":", 1)[-1])[:60]))
        return claim, now_plan, "\n".join(lines)

    def _differs(now_plan: dict[str, Any] | None, claim: dict[str, Any]) -> list[str]:
        """What a claim states besides its start, named in words (the values are the mail's and are not shown)."""
        if now_plan is None:
            return []
        old, new = now_plan.get("refs") or {}, claim.get("refs") or {}
        out: list[str] = []
        if claim.get("end_local") and now_plan.get("end_local") and claim["end_local"] != now_plan["end_local"]:
            out.append(t("the end time"))
        if norm_ref(old.get("flight")) and norm_ref(new.get("flight")) and norm_ref(old.get("flight")) != norm_ref(new.get("flight")):
            out.append(t("the flight"))
        if any(norm_ref(old.get(k)) and norm_ref(new.get(k)) and norm_ref(old.get(k)) != norm_ref(new.get(k)) for k in ("from", "to")):
            out.append(t("the route"))
        if now_plan.get("place") and claim.get("place") and _norm_place(now_plan["place"]) != _norm_place(claim["place"]):
            out.append(t("the place"))
        return out

    def _norm_place(value: Any) -> str:
        return " ".join(str(value or "").split()).casefold()

    async def confirm_describe(args: dict[str, Any]) -> str:
        return card_of(args)[2]

    async def follow_confirm_change(args: dict[str, Any]) -> str:
        claim, now_plan, card = card_of(args)
        if claim is None:
            return ToolError(f"Error: {claim_of(args)[1]}")
        if not mail_plans.confirm(claim["id"], "owner", runner.clock()):
            return ToolError("Error: that change could not be taken (it was already taken, or its booking is gone).")
        it = runner.store.get_item(str(args.get("key") or "").strip()) or {}
        runner.look_again()   # the next tick reads the plans again: the follow item changes within the minute, not after the half-hour wait
        differs = _differs(now_plan, claim)
        if claim["changes"] != "cancels" and now_plan is not None and claim.get("start_local") == now_plan.get("start_local") and differs:
            says = t("The mail also differs in: {what}", what=", ".join(differs))   # only the place, the end or the route changed: said in words, not as a start
        else:
            says = t("it is cancelled") if claim["changes"] == "cancels" else t("it starts {when}", when=when_text(
                claim, lambda ts: datetime.fromtimestamp(ts, runner.tz).strftime("%Y-%m-%d %H:%M")))
        runner.say(t("Taken into your booking ({label}), as you allowed: the report from {sender}: {says}.", label=item_label(it),
                     sender=shown_address(claim["sender"]) or t("an address that cannot be shown"), says=says))   # said by code, never by the model
        return "Taken: the owner allowed it and has been told what changed. Kelo applies it at its next look."

    tools = [
        Tool(
            "follow_list",
            "List what Kelo keeps for the owner (the Work screen's follow list): upcoming events, flights, bookings, parcels and dates "
            "taken from the chat. Each line gives the local day (and time when there is one), the title, where it came from, its state, "
            "what Kelo does for it and its key. Call it first when the owner asks about one of these items or about a date that may be on "
            "the list.",
            {"type": "object", "properties": {"offset": {"type": "integer", "description": "items to skip"}}},
            follow_list,
            source="follow",
        ),
        Tool(
            "follow_stop",
            "Stop watching or checking an upcoming event, flight, or item by its key. Asked in this chat it goes ahead; otherwise the owner approves it on a card.",
            {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "The item key to stop watching (e.g. 'cal:123')"},
                },
                "required": ["key"],
            },
            follow_stop,
            requires_approval=True, auto_approve=lambda a: asked_in_chat(), validate=_known_key,
            describe=_stop_card(N_("Stop watching {label} ({when}, from {source})? Kelo stops its reminders and checks for it.")),
        ),
        Tool(
            "follow_remove",
            "Take an item off the list for good (the owner's own wish to drop it, not just to pause it): Kelo stops it and does not add "
            "it again. For a repeating event this takes the whole series off. Use follow_stop to pause instead. Asked in this chat it goes ahead; otherwise the owner approves it on a card.",
            {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "The item key to remove from the list (e.g. 'cal:123')"},
                },
                "required": ["key"],
            },
            follow_remove,
            requires_approval=True, auto_approve=lambda a: asked_in_chat(), validate=_known_key,
            describe=_stop_card(N_("Take {label} ({when}, from {source}) off the list for good? Kelo will not add it again.")),
        ),
    ]
    if mail_plans is not None:
        tools.append(Tool(
            "follow_confirm_change",
            "Take a change or cancellation that a mail reported for this item into the item. follow_list shows each such report under "
            "its item, with the id of its mail. The owner is always asked on a card that Kelo builds (what is kept now, what the mail "
            "says, the sender's address); nothing changes unless they allow it. One report per call.",
            {"type": "object", "properties": {
                "key": {"type": "string", "description": "The item key (as follow_list shows it)"},
                "mail": {"type": "string", "description": "The id of the mail that reported the change (as follow_list shows it)"}},
             "required": ["key", "mail"]},
            follow_confirm_change, requires_approval=True, validate=confirm_validate,
            describe=confirm_describe,
        ))
    return tools
