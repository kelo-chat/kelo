"""Tool output too long for one result, kept whole on the server: an MCP answer, a work room run's output.

It is NOT one of the owner's files: it sits next to the home folder (`Home.tool_output_dir`), so the file browser, the prompt's file
list and the owner's notes never show it. The model reads it with read_file and the path `tool-output/<name>` (offset paging), and
read_file shows it as outside text (fenced). Removal: no rule yet (docs/disk-growth.md, open).
"""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path

PREFIX = "tool-output/"
NAME = re.compile(r"[0-9a-f]{16}\.txt")   # (used with fullmatch)


class ToolOutputStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def keep(self, text: str) -> str:
        """Write the whole text; returns its path for read_file (`tool-output/<name>`)."""
        name = secrets.token_hex(8) + ".txt"
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)   # the server's own: never readable by another user of the machine
        fd = os.open(self.root / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)   # a new file only: never over another
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        return PREFIX + name

    def read(self, rel: str) -> str:
        """The stored text for a path from keep(); raises FileNotFoundError for anything else."""
        name = rel[len(PREFIX):] if rel.startswith(PREFIX) else ""
        if not NAME.fullmatch(name):
            raise FileNotFoundError(rel)
        return (self.root / name).read_text(encoding="utf-8")
