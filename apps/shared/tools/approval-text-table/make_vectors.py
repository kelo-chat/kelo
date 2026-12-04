#!/usr/bin/env python3
"""Writes apps/shared/test-vectors/approval-shown.json from vectors.tsv and reference.py (the designer's prototype with decisions Q2 and Q4).
  UCD_DIR=<Unicode 18.0.0 files> python3 -I make_vectors.py
The file is ASCII only (hex code points, JSON \\u escapes). Both suites read it; if a platform differs from it, that is a finding, not a vector to edit."""
import json, os, re, sys
from pathlib import Path
here = Path(__file__).resolve().parent
sys.path.insert(0, str(here))
import reference as ref   # noqa: E402

RULES = {
    "S1": ["lone-surrogate"],
    "S2": ["one-blank", "crlf-run", "lone-cr-run", "ls-ps-nel-vt-ff"],
    "S3": ["spaces-tab-nbsp-ideo-lines", "zwsp-lines", "cgj-lines", "space-cgj-lines", "vs-khmer-mongol-lines", "filler-lines", "space-acute-lines",
           "single-zwsp-line", "leading-blank", "trailing-blank", "only-newlines", "nbsp-line-single"],
    "S4": ["plain-ascii", "korean", "spaces-31", "spaces-32", "tabs-40", "space-run"],
    "S5": ["zalgo-30", "zalgo-31", "zalgo-cgj-interleave", "zalgo-two-bases", "zalgo-300k"],
    "K1": ["flag-england", "tag-smuggle"],
    "K2": ["family-emoji", "emoji-skin-zwj", "eye-bubble", "sinhala-zwj", "zwj-host", "devanagari-zwnj-zwj", "zwj-to-unassigned"],
    "K3": ["persian-zwnj", "persian-zwnj-after-waw", "zwnj-latin"],
    "K4": ["zwsp-thai", "zwsp-latin"],
    "K5": ["heart-vs16", "keycap", "vs16-after-latin"],
    "K6": ["cjk-ivs", "ivs-after-latin"],
    "K7": ["rlm-hebrew", "lrm-after-latin", "rlm-in-digits", "alm-arabic", "rlm-then-latin-digits"],
    "M1": ["rlo-site", "isolates"],
    "M2": ["nbsp-single", "nbsp-run", "nbsp-space-alt", "ideo-space-run"],
    "M3": ["forged-markers"],
    "M4": ["braille-blank"],
    "M5": ["controls", "private-use", "noncharacter", "unassigned", "shy-host", "bom", "pcm-arabic-number", "zwsp-run", "new-emoji-U18", "fffc-single", "fffc-lines"],
    "Q2": ["spaces-31", "spaces-32", "tabs-40", "space-tab-alt-40", "space-tab-mix", "space-tab-alt-31"],
    "Q4": ["zwsp-lines", "cgj-lines", "filler-lines"],
}
RULE_OF = {}
for rule, names in RULES.items():
    for n in names:
        RULE_OF.setdefault(n, rule)
for n in ("zwsp-1m", "zalgo-300k"):
    RULE_OF.setdefault(n, "S5" if n.startswith("zalgo") else "M5")

def parse(hx):
    cps, spec = [], []
    for tok in hx.split(","):
        if "*" in tok:
            a, k = tok.split("*"); cps += [int(a, 16)] * int(k); spec.append((int(a, 16), int(k)))
        elif tok:
            cps.append(int(tok, 16)); spec.append((int(tok, 16), 1))
    return cps, spec

def spec_text(spec):
    return " ".join(("%04X*%d" % (c, k)) if k > 1 else "%04X" % c for c, k in spec)

def hexes(cps):
    out, i = [], 0
    while i < len(cps):
        j = i
        while j < len(cps) and cps[j] == cps[i]: j += 1
        out.append(("%04X*%d" % (cps[i], j - i)) if j - i > 1 else "%04X" % cps[i]); i = j
    return " ".join(out)

vectors = []
for line in open(here / "vectors.tsv", encoding="utf-8"):
    line = line.rstrip("\n")
    if not line or line.startswith("#"):
        continue
    name, hx = line.split("\t")
    cps, spec = parse(hx)
    pieces = ref.shown(cps)
    outp = []
    for p in pieces:
        if p[0] == "t": outp.append({"text": hexes(p[1])})
        elif p[0] == "cp": outp.append({"cp": "%04X" % p[1], "n": p[2]})
        elif p[0] == "lines": outp.append({"lines": p[1], "hidden": p[2]})
        elif p[0] == "marks": outp.append({"flood": p[1]})
    vectors.append({"name": name, "rule": RULE_OF.get(name, "S4"), "in": spec_text(spec), "plain": ref.plain(pieces), "pieces": outp})

table_sha = re.search(r"table_sha256=([0-9a-f]{64})", (here.parents[1] / "src/commonMain/kotlin/chat/kelo/app/chat/ApprovalTextTable.kt").read_text(encoding="utf-8")).group(1)
doc = {"unicode": "18.0.0", "space_run": ref.SPACE_RUN, "flood": ref.FLOOD, "table_sha256": table_sha, "vectors": vectors}
dest = here.parents[1] / "test-vectors" / "approval-shown.json"
dest.write_text(json.dumps(doc, indent=1, ensure_ascii=True) + "\n", encoding="utf-8")
print("wrote", dest, len(vectors), "vectors")
