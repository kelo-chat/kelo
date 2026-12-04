#!/usr/bin/env python3
"""Designer's reference prototype of briefs/p-approval-shown-rule.md (NOT shipped, not the generator), with Kelo Bot's decisions Q2 (a run of
U+0020 / TAB of SPACE_RUN or more is one mark) and Q4 (a folded lines mark also counts the hidden characters inside). The vector file is made from this
by make_vectors.py; both platforms must give its output. (Revision 1 (M2) of the brief is the designer's.)
Designer's original text follows:
It produced the expected outputs in the brief. Usage: UCD_DIR=<dir with the Unicode 18.0.0 files> python3 -I p-approval-shown-rule-ref.py p-approval-shown-rule-vectors.tsv
Files: DerivedGeneralCategory, DerivedCoreProperties, PropList, DerivedDecompositionType, LineBreak, DerivedBidiClass,
DerivedCombiningClass, DerivedJoiningType, GraphemeBreakProperty, emoji-data, StandardizedVariants, emoji-variation-sequences,
emoji-sequences, confusables (all from https://www.unicode.org/Public/18.0.0/)."""
import re, sys, os
D = os.environ.get("UCD_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "ucd")

def ranges(fname, want=None):
    out = {}
    for line in open(os.path.join(D, fname), encoding="utf-8"):
        line = line.split("#")[0].strip()
        if not line: continue
        f = [x.strip() for x in line.split(";")]
        r, v = f[0], f[1]
        if want and v != want: continue
        a, b = (r.split("..") + [r])[:2]
        for c in range(int(a, 16), int(b, 16) + 1): out[c] = v
    return out

GC = ranges("DerivedGeneralCategory.txt")
DI = set(ranges("DerivedCoreProperties.txt", "Default_Ignorable_Code_Point"))
WS = set(ranges("PropList.txt", "White_Space"))
PCM = set(ranges("PropList.txt", "Prepended_Concatenation_Mark"))
IDEO = set(ranges("PropList.txt", "Ideographic"))
DT = ranges("DerivedDecompositionType.txt")
LB = ranges("LineBreak.txt")
BC = ranges("DerivedBidiClass.txt")
CCC = ranges("DerivedCombiningClass.txt")
JT = ranges("DerivedJoiningType.txt")
GCB = ranges("GraphemeBreakProperty.txt")
EP = set(ranges("emoji-data.txt", "Extended_Pictographic"))
VS_PAIRS = set()
for fn in ("StandardizedVariants.txt", "emoji-variation-sequences.txt"):
    for line in open(os.path.join(D, fn), encoding="utf-8"):
        line = line.split("#")[0].strip()
        if not line: continue
        seq = line.split(";")[0].split()
        if len(seq) == 2: VS_PAIRS.add((int(seq[0], 16), int(seq[1], 16)))
TAGSEQ = []
for line in open(os.path.join(D, "emoji-sequences.txt"), encoding="utf-8"):
    if "RGI_Emoji_Tag_Sequence" in line and not line.startswith("#"):
        TAGSEQ.append([int(x, 16) for x in line.split(";")[0].split()])
# escape set: single code points whose confusables skeleton equals that of U+27E6 / U+27E7
CONF = {}
for line in open(os.path.join(D, "confusables.txt"), encoding="utf-8-sig"):
    line = line.split("#")[0].strip()
    if not line: continue
    f = [x.strip() for x in line.split(";")]
    CONF[int(f[0], 16)] = tuple(int(x, 16) for x in f[1].split())
def skel(c): return CONF.get(c, (c,))
ESC = {c for c in set(CONF) | {0x27E6, 0x27E7} if skel(c) in (skel(0x27E6), skel(0x27E7))}

gc = lambda c: GC.get(c, "Cn")
ccc = lambda c: int(CCC.get(c, "0"))
jt = lambda c: JT.get(c, "U")
bc = lambda c: BC.get(c, "L")  # unlisted default is L except some ranges; DerivedBidiClass lists all assigned+defaults
TERMS = {0x0A, 0x0B, 0x0C, 0x0D, 0x85, 0x2028, 0x2029}
BLANK = lambda c: (c in WS and c not in TERMS) or c in DI or c == 0x2800
FLOOD = 30  # UAX #15 section 13, UAX15-D3
SPACE_RUN = 32  # Q2: the width one row of an approval card holds (TokenText.ROW_MAX, an existing constant)
EXPLICIT = {"LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"}

def lines_of(cps):
    out, cur, i = [], [], 0
    while i < len(cps):
        c = cps[i]
        if c == 0x0D and i + 1 < len(cps) and cps[i + 1] == 0x0A: i += 1
        if c in TERMS: out.append(cur); cur = []
        else: cur.append(c)
        i += 1
    out.append(cur)
    return out

def default_marked(c):
    if c in PCM: return False
    if c == 0x09: return False
    if c == 0xFFFC: return True   # object replacement: draws a box or nothing, depending on the font
    if c in ESC or c == 0x2800 or c in DI: return True
    return gc(c) in ("Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp")

def line_pieces(L):
    n = len(L)
    # right-to-left: next non-T joining type
    nxt = [None] * (n + 1)
    for i in range(n - 1, -1, -1):
        nxt[i] = nxt[i + 1] if jt(L[i]) == "T" else jt(L[i])
    # whitespace run lengths
    wsrun = [0] * n
    i = 0
    while i < n:
        if L[i] in WS:
            j = i
            while j < n and L[j] in WS: j += 1
            for k in range(i, j): wsrun[k] = j - i
            i = j
        else: i += 1
    pieces = []
    def emit_text(c):
        if pieces and pieces[-1][0] == "t": pieces[-1][1].append(c)
        else: pieces.append(["t", [c]])
    def emit_mark_n(c, k):
        if pieces and pieces[-1][0] == "cp" and pieces[-1][1] == c: pieces[-1][2] += k
        else: pieces.append(["cp", c, k])
    def emit_mark(c):
        if pieces and pieces[-1][0] == "cp" and pieces[-1][1] == c: pieces[-1][2] += 1
        else: pieces.append(["cp", c, 1])
    prev_bidi = None; prev_nonT = None; prev_nonExtend = None
    nonstart = 0; excess = 0; tag_keep = 0
    i = 0
    while i < n:
        c = L[i]
        if c in (0x20, 0x09) and (i == 0 or L[i - 1] not in (0x20, 0x09)):   # Q2 (a run may mix U+0020 and TAB)
            e = i
            while e < n and L[e] in (0x20, 0x09): e += 1
            if e - i >= SPACE_RUN:
                sp = sum(1 for x in L[i:e] if x == 0x20)
                if sp: emit_mark_n(0x20, sp)
                if e - i - sp: emit_mark_n(0x09, e - i - sp)
                prev_bidi = None; i = e
                continue
        p = L[i - 1] if i else None
        nx = L[i + 1] if i + 1 < n else None
        # flood bookkeeping (on code points as received)
        if GCB.get(c) not in ("Extend", "ZWJ", "SpacingMark"):
            if excess: pieces.append(["marks", excess]); excess = 0; prev_bidi = None
            nonstart = 0
        if ccc(c) != 0:
            nonstart += 1
            if nonstart > FLOOD:
                excess += 1; i += 1
                continue
        elif excess:
            pieces.append(["marks", excess]); excess = 0; prev_bidi = None
        keep = None
        if tag_keep > 0:
            keep = True; tag_keep -= 1
        elif c == 0x1F3F4:
            for s in TAGSEQ:
                if L[i:i + len(s)] == s: tag_keep = len(s) - 1
        if keep is None:
            if c == 0x200D:
                keep = (p is not None and ccc(p) == 9) or (
                    prev_nonExtend is not None and prev_nonExtend in EP and gc(prev_nonExtend) != "Cn"
                    and nx is not None and nx in EP and gc(nx) != "Cn")
            elif c == 0x200C:
                keep = (p is not None and ccc(p) == 9) or (
                    prev_nonT in ("L", "D", "R") and nxt[i + 1] in ("R", "D"))
            elif c == 0x200B:
                keep = p is not None and nx is not None and LB.get(p) == "SA" and LB.get(nx) == "SA"
            elif 0xFE00 <= c <= 0xFE0F or 0x180B <= c <= 0x180D or c == 0x180F:
                keep = p is not None and (p, c) in VS_PAIRS
            elif 0xE0100 <= c <= 0xE01EF:
                keep = p is not None and ((p in IDEO and DT.get(p, "None") == "None") or (p, c) in VS_PAIRS)
            elif c in (0x200E, 0x200F, 0x061C):
                # Revision 1 (M2): kept only when it repeats the class of the code point right before it (NSM skipped),
                # so it cannot change the visual order (UAX #9 W1-W7, N0-N2, P2-P3 consult only that class).
                keep = prev_bidi == {0x200E: "L", 0x200F: "R", 0x061C: "AL"}[c]
            elif c in WS and wsrun[i] >= 2 and c not in (0x20, 0x09):
                keep = False
            elif bc(c) in EXPLICIT:
                keep = False
            else:
                keep = not default_marked(c)
        if keep: emit_text(c)
        else: emit_mark(c)
        if not keep: prev_bidi = None
        elif bc(c) != "NSM": prev_bidi = bc(c)
        if jt(c) != "T": prev_nonT = jt(c)
        if GCB.get(c) != "Extend": prev_nonExtend = c
        i += 1
    if excess: pieces.append(["marks", excess])
    return pieces

def shown(cps):
    cps = [0xFFFD if 0xD800 <= c <= 0xDFFF else c for c in cps]
    out, lines, i = [], lines_of(cps), 0
    first = True
    def nl():
        out.append(["t", [0x0A]])
    while i < len(lines):
        j = i
        hidden = 0
        while j < len(lines) and all(BLANK(c) for c in lines[j]):
            hidden += sum(1 for c in lines[j] if (c in DI or c == 0x2800) and c not in WS)   # Q4
            j += 1
        if j - i >= 2:
            if not first: nl()
            out.append(["lines", j - i, hidden]); first = False; i = j; continue
        if not first: nl()
        out.extend(line_pieces(lines[i])); first = False; i += 1
    # merge adjacent text pieces
    m = []
    for p in out:
        if m and p[0] == "t" and m[-1][0] == "t": m[-1][1] = m[-1][1] + p[1]
        else: m.append(p)
    return m

def plain(pieces):
    s = []
    for p in pieces:
        if p[0] == "t": s.append("".join(map(chr, p[1])))
        elif p[0] == "cp": s.append("⟦U+%04X%s⟧" % (p[1], "" if p[2] == 1 else "×%d" % p[2]))
        elif p[0] == "lines": s.append("⟦⏎×%d%s⟧" % (p[1], " ◌×%d" % p[2] if p[2] else ""))
        elif p[0] == "marks": s.append("⟦◌×%d⟧" % p[1])
    return "".join(s)

def esc(s): return "".join(ch if 0x20 <= ord(ch) < 0x7f else "\\u{%X}" % ord(ch) for ch in s)

if __name__ == "__main__":
    print("ESC", sorted(hex(c) for c in ESC))
    for line in open(sys.argv[1], encoding="utf-8"):
        line = line.rstrip("\n")
        if not line or line.startswith("#"): continue
        name, hx = line.split("\t")
        cps = []
        for tok in hx.split(","):
            if "*" in tok:
                a, k = tok.split("*"); cps += [int(a, 16)] * int(k)
            elif tok: cps.append(int(tok, 16))
        r = plain(shown(cps))
        print(name + "\t" + (esc(r) if len(r) < 400 else esc(r[:200]) + "...len=%d" % len(r)))
