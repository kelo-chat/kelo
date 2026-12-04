"""Tools that let the agent read and write its own files and read skills."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from collections.abc import Callable
from typing import Any

from ..agent import Ours, OursError, Tool, ToolOutput
from ..agent.fence import LEFT_OUT, MAX_TOOL_OUTPUT_CHARS, data, fence, marked
from ..tool_output import PREFIX, ToolOutputStore
from .. import data_trail
from ..data_trail import note_item
from ..deliverables import DIR as LIBRARY_DIR
from ..deliverables import TEXT_SUFFIXES, Deliverables
from ..home import DOCUMENT_SUFFIXES, MAX_READ, Home, HomeError, Skills
from ..photos import PhotoError, is_image, view_copy
from ..tool_error import ToolError

NO_VISION = ("[The model you are running on cannot look at pictures, so the photo was NOT seen. Do not guess what it shows. Tell the user "
             "plainly, and that they can pick a model that sees images (for example Claude) in settings, or describe the photo in words.]")


# where text from outside lives in the agent's area: the user's uploads, results saved from sites and programs, text read from uploads
EXTERNAL_DIRS = ("uploads/", "files/", "notes/extracted/")


_PAGE_FOOTER = re.compile(r"\n\[showing lines \d+-\d+ of \d+; call again with offset=\d+ for the rest\]\Z")


def external_page(text: str) -> str:
    """A page of a file from outside (page() above): its text marked as external data, the pointer to the rest ours."""
    m = _PAGE_FOOTER.search(text)   # only the footer page() itself writes (numbers only): a text that ends with words of this shape stays inside
    if m and m.start() > 0:
        return data(text[:m.start()]) + text[m.start():]
    return data(text)
LIST_LINES = 80        # rows returned by one listing (a page size: bookkeeping; the listing says how many are left and the offset)


def _more_lines(start: int, last: int, total: int) -> str:
    return f"[showing lines {start}-{last} of {total}; call again with offset={last + 1} for the rest]"


def _more_entries(offset: int, total: int) -> str:
    return f"\n[{total} more entries; call again with offset={offset} for them, or narrow it with path, name or type]"


def page(text: str, offset: Any = None, cap: int | None = None) -> str:
    """Return the lines from `offset` (1-based) that fit one result, with a pointer to the rest.

    The page leaves room for its own pointer and for the fence around a file's text (the loop never cuts a page, so the next offset
    is always visible): one result's size (MAX_TOOL_OUTPUT_CHARS) less those, all computed from this text. A line longer than the room
    is wrapped into pieces that fit, each its own line for the offset. Long tool results are spilled to a private file by some CLIs,
    which the model then cannot open here; `offset` is a line number so it matches what CLIs send as StartLine.
    """
    cap = MAX_TOOL_OUTPUT_CHARS if cap is None else cap
    lines = text.split("\n")
    total = len(lines)
    try:
        start = max(1, int(offset)) if offset not in (None, "") else 1
    except (TypeError, ValueError):
        start = 1
    frame = len(fence("", source="file")) + len(LEFT_OUT) + 1                  # the fence and the room the loop keeps for words
    worst_pointer = len(_more_lines(total + 1, total + 1, total + 1)) + 1       # the longest pointer this text can need
    room = cap - frame - worst_pointer
    if any(len(ln) > room for ln in lines):
        lines = [piece for ln in lines for piece in (ln[k:k + room] for k in range(0, max(len(ln), 1), room))]
        total = len(lines)
    out, used, i = [], 0, start - 1
    while i < total:
        ln = lines[i]
        grown = used + len(ln) + (1 if out else 0)
        last = i + 1
        pointer = len(_more_lines(start, last, total)) + 1 if last < total else 0
        if out and grown + pointer + frame > cap:
            break
        out.append(ln)
        used = grown
        i += 1
    body = "\n".join(out)
    if i < total:
        body += "\n" + _more_lines(start, i, total)
    return body


def clip_listing(lines: list[str], offset: int = 0, cap: int | None = None) -> str:
    """One page of a listing from `offset` (0-based entry): up to LIST_LINES entries that fit one result with the pointer to the rest."""
    cap = MAX_TOOL_OUTPUT_CHARS if cap is None else cap
    offset = max(0, int(offset or 0))
    room = cap - len(_more_entries(len(lines) + 1, len(lines) + 1)) - 1
    shown, used = [], 0
    for ln in lines[offset:offset + LIST_LINES]:
        grown = used + len(ln) + (1 if shown else 0)
        if shown and grown > room:
            break
        shown.append(ln)
        used = grown
    more = len(lines) - offset - len(shown)
    tail = _more_entries(offset + len(shown), more) if more > 0 else ""
    return "\n".join(shown) + tail


HOW_TO = ("Call list_files with no path to see what you can read. Documents the user uploaded are under uploads/ and are read "
          "with read_file uploads/<name>.")
CLI_FILES = {"GEMINI.md", "AGENTS.md.orig", "CLAUDE.md"}   # rules files some CLIs load; their content is already in your context


def _is_upload(raw: str, rel: str) -> bool:
    return rel.startswith("uploads/") or "/uploads/" in raw.replace("\\", "/")


def home_tools(home: Home, skills: Skills | None, extractor: Any = None, catalog: Any = None, library: Deliverables | None = None,
               owner_file: Callable[[str], bool] | None = None) -> list[Tool]:
    """`owner_file(rel)`: True when an upload is a file the owner attached to their own chat message (chat_attachments.owner_attached):
    its text is given to the run, not outside text (the result is still fenced for the model: a document is data, never instructions)."""
    def own_upload(args: dict[str, Any]) -> bool:
        raw = str(args.get("path", ""))
        rel = home.relativize(raw)
        return bool(owner_file) and _is_upload(raw, rel) and owner_file(rel)

    # The write guard's state: the paths whose last read was cut (their text is not the whole file). Lifetime: this set is made once in
    # create_app with the tool list, so it lives for the whole app process and is shared by every run, per path. A path leaves it when
    # a whole read of that path comes back, or when this tool writes it. Nothing else clears it, and a restart empties it (not kept
    # across restarts: OPEN, no source, owner question); until the next read of a path after a restart, a conversation that still holds
    # an earlier cut read can save that cut text.
    cut_reads: set[str] = set()

    async def read_file(args: dict[str, Any]) -> str:
        try:
            raw = str(args.get("path", ""))
            if raw.startswith(PREFIX):   # a long tool output kept by the server (tool_output.py): not a file of the owner's
                try:
                    stored = ToolOutputStore(home.tool_output_dir).read(raw)
                except (FileNotFoundError, OSError):
                    return OursError(f"error: there is no stored output {raw}; read the tool's own result again")
                return external_page(page(stored, args.get("offset")))
            rel = home.relativize(raw)
            is_upload = _is_upload(raw, rel)
            if is_upload and is_image(raw):
                return Ours(f"{raw.rsplit('/', 1)[-1]} is a photo, not a text file: look at it with view_image.")
            if extractor and is_upload:
                got = await extractor(raw)  # "reading" an uploaded PDF / Word / Excel file means extracting its text
                note_item(rel, title=rel.rsplit("/", 1)[-1])
                return got if marked(str(got)) else Ours(got)   # the extracted text comes marked; a refusal is ours
            in_home = not rel.startswith("/") and (home.root / rel).is_file()   # (an absolute path may exist in the CLI's own folder)
            if raw.replace("\\", "/").rsplit("/", 1)[-1] in CLI_FILES and not in_home:
                return Ours("That is the rules file your command-line tool loads; its content is already in your context (your instructions). "
                            "Nothing to read there. " + HOW_TO + (f"\n\n{catalog()}" if catalog else ""))
            text = page(home.read(rel, whole=True, lax=True), args.get("offset"))   # all of it: the page's pointer reads on
            if home.read_was_cut(rel):
                cut_reads.add(rel)      # a write of this file from this text would save the cut text as the file: refused (write_file)
            else:
                cut_reads.discard(rel)
            note_item(rel, title=rel.rsplit("/", 1)[-1], kind="memory" if rel in ("MEMORY.md", "user.md") or rel.startswith("memory/") else
                      "notes" if rel.startswith("notes/") else "file")
            carry = data_trail.carried(home.root / rel)   # labels the file took when it was written (user.kelo_trail)
            for c in carry:
                if not c.get("outside"):
                    note_item(str(c.get("source_id") or rel), party=str(c.get("party") or ""), title=str(c.get("title") or ""), kind=str(c.get("kind") or ""))
            # a file from outside (an upload, a saved download, text read from an upload, a file written from outside text) is fenced;
            # the agent's own files are not
            return external_page(text) if is_upload or rel.startswith(EXTERNAL_DIRS) or any(c.get("outside") for c in carry) else Ours(text)
        except HomeError as e:
            return OursError(f"error: {e}. {HOW_TO}")

    async def write_file(args: dict[str, Any]) -> str:
        try:
            rel = home.relativize(str(args.get("path", "")))
            if rel.replace("\\", "/").lstrip("./").split("/")[0] == LIBRARY_DIR:
                return keep_for_user(rel, args.get("content", ""))
            if rel in cut_reads and home.read_was_cut(rel):
                return (f"error: not saved: the last read of {rel} was cut at {MAX_READ} bytes, so the text you have is not the whole file, "
                        "and saving it would lose the rest. Write other content under another name; the owner can change the whole file "
                        "in the file editor.")
            saved = home.write(rel, args.get("content", ""))
            cut_reads.discard(rel)
            data_trail.mark_written(home.root / rel, str(args.get("content", "")))
            return f"saved {saved}"
        except HomeError as e:
            return ToolError(f"error: {e}")

    def keep_for_user(rel: str, content: Any) -> str:
        """A text file written to files/ is a result for the user (their library), kept like one the work room made: never over an
        earlier file, and it is named as it was kept. Other formats are made in the work room."""
        suffix = Path(rel).suffix.lower()
        if library is None or suffix not in TEXT_SUFFIXES:
            raise HomeError(f"write_file saves only text files ({', '.join(sorted(TEXT_SUFFIXES))}) in files/; make {Path(rel).name or 'a file in another format'} "
                            "(Excel, Word, PowerPoint, PDF, ...) with workroom_run after reading the documents skill")
        if not isinstance(content, str):
            raise HomeError("content must be text")
        saved = library.save(Path(rel).name, content.encode("utf-8"))
        data_trail.mark_written(library.dir / saved, content)
        return f"saved {LIBRARY_DIR}/{saved} (in the user's files)"

    async def list_files(args: dict[str, Any]) -> str:
        try:
            raw = str(args.get("path", "") or "")
            rel = home.relativize(raw)
            rel = "" if rel.startswith("/") or rel.strip() in (".", "./") else rel  # "." / absolute path of another tool: the workspace root
            if args.get("recursive"):
                kind = args.get("type") if args.get("type") in ("f", "d") else None
                name = args["name"] if isinstance(args.get("name"), (str, list)) and args.get("name") else None
                depth = int(args.get("max_depth") or 4)
                offset = max(0, int(args.get("offset") or 0))
                rows = home.walk(rel, depth, kind, name, limit=offset + LIST_LINES + 1)   # one entry more: says whether there are more
            else:
                rows = home.list(rel)
        except HomeError as e:
            return ToolError(f"error: {e}")
        lines = [f"{'d' if r['type'] == 'dir' else '-'} {r['path']}" + (f" ({r['bytes']} bytes)" if r["bytes"] is not None else "")
                 for r in rows]
        if rel == "" and not args.get("name") and args.get("type") != "f":
            ups = home.uploads()
            if ups:  # show the user's documents right at the top: that is what people ask about
                at = next((i for i, ln in enumerate(lines) if ln.startswith("d uploads")), len(lines))
                lines[at + 1:at + 1] = [f"- {u['path']} ({u['bytes']} bytes)  <- " + (f"photo from the user: view_image {u['path']}" if u["kind"] == "image"
                                        else f"{u['kind']} from the user (to watch or play in the app; no text)" if u["kind"] in ("video", "audio")
                                        else f"document from the user: read_file {u['path']}") for u in ups[:20]]
        out = clip_listing(lines, args.get("offset")) or "(empty)"
        # a model that lists its CLI's own workspace folder is looking for what it can do: say so
        return out + (f"\n\n{catalog()}" if catalog and raw.strip().startswith("/") else "")

    async def read_skill(args: dict[str, Any]) -> str:
        try:
            if not skills:
                return OursError("error: no skills available")
            text = page(skills.read(str(args.get("name", "")), args.get("file") or None), args.get("offset"))
            return text if marked(text) else Ours(text)   # an installed package's text comes marked (fenced); a built-in skill is ours
        except HomeError as e:
            return OursError(f"error: {e}")

    obj = lambda props, req: {"type": "object", "properties": props, "required": req}
    tools = [
        Tool("read_file", "Read one of your files.",
             obj({"path": {"type": "string"}, "offset": {"type": "integer", "description": "line to go on from, for a long file"}}, ["path"]),
             read_file, read_only=True, untrusted=True, source="file", trail="file", own_data=own_upload),
        Tool("write_file", "Replace one of your own files with new full content; read it first and keep what is still true. Writable: "
             "CHECKLIST.md, notes/ (your notes, not something the user asked for). MEMORY.md, user.md, AGENTS.md, NOTIFY_PREFS.md and memory/ "
             "are kept by the memory pass from the user's own words: use `remember` for those. A text file the user asked for (.csv .txt "
             ".json ...): path files/<name>, kept in their files. Excel, Word, PowerPoint and PDF files: workroom_run (documents skill).",
             obj({"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]), write_file),
        Tool("list_files", "List your files (empty path: the top level).",
             obj({"path": {"type": "string"}, "recursive": {"type": "boolean"},
                  "max_depth": {"type": "integer", "description": "up to 6"}, "type": {"type": "string", "description": "f or d"},
                  "name": {"type": "string", "description": "glob"},
                  "offset": {"type": "integer", "description": "entries to skip"}}, []),
             list_files, read_only=True),
    ]
    async def view_image(args: dict[str, Any]) -> Any:
        try:
            path = home.upload_path(str(args.get("name") or args.get("path") or ""))
        except HomeError as e:
            return ToolError(f"error: {e}")
        note_item(f"uploads/{path.name}", title=path.name)
        if not is_image(path.name):
            if path.suffix.lower() not in DOCUMENT_SUFFIXES:
                return ToolError(f"error: {path.name} is a video or sound file, not a photo: it cannot be looked at")
            return ToolError(f"error: {path.name} is a document, not a photo: read it with read_file uploads/{path.name}")
        try:
            url, w, h, sw, sh = await asyncio.to_thread(view_copy, path)
        except PhotoError as e:
            return ToolError(f"error: {e}")
        return ToolOutput(f"uploads/{path.name}: a photo the user uploaded, {w}x{h} pixels (shown to you at {sw}x{sh}). The picture follows.",
                          [url], no_vision=NO_VISION)

    tools.append(Tool("view_image", "Look at a photo the user uploaded (you get the picture when your model can see images).",
                      obj({"name": {"type": "string", "description": "its file name in uploads/"}}, ["name"]), view_image, read_only=True, trail="photos", fetches=True))

    async def search_skills(args: dict[str, Any]) -> str:
        if not skills:
            return ToolError("error: no skills available")
        found = skills.search(str(args.get("query", "")))
        own = "\n".join(f"- {e['id']}: {e['description']}" for e in found if e.get("source") != "installed")
        theirs = "\n".join(f"- {e['id']}: {e['description']}" for e in found if e.get("source") == "installed")
        if not theirs:
            return Ours(own or "No skill matches. Try other words, or read the Skills list.")
        # installed packages describe themselves in their authors' words: fenced
        return (own + "\n" if own else "") + "Installed skills (third-party descriptions):\n" + data(theirs)

    if skills and (skills.dynamic or skills.index):   # dynamic: installed skill packages may appear later (packages.py)
        tools.append(Tool("search_skills", "Find skills by words from the user's request.",
                          obj({"query": {"type": "string"}}, ["query"]), search_skills, read_only=True, untrusted=True, source="package"))
        tools.append(Tool("read_skill", "Read a skill by its id.",
                          obj({"name": {"type": "string"}, "file": {"type": "string", "description": "one of the extra files it names"},
                               "offset": {"type": "integer"}}, ["name"]), read_skill, read_only=True, untrusted=True, source="package"))
    return tools
