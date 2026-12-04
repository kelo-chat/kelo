#!/usr/bin/env python3
"""Generates the Unicode table of the approval text rule (briefs/p-approval-shown-rule.md section 1) for Kotlin and Swift from ONE data set.

  python3 -I gen.py [--ucd DIR]      downloads Unicode 18.0.0 into a temp folder (or reads DIR), checks every file's sha256 against PINNED,
                                     writes ApprovalTextTable.kt and ApprovalTextTable.swift and prints the table's own sha256 (the vector
                                     file records it as table_sha256; both suites check it).
Moving to a newer Unicode version means changing VERSION and PINNED here, re-running this and reviewing the vectors that change. Never silently."""
import hashlib, os, re, sys, tempfile, urllib.request
from pathlib import Path

VERSION = "18.0.0"
BASE = f"https://www.unicode.org/Public/{VERSION}/"
FILES = {   # local name -> path under BASE
    "DerivedGeneralCategory.txt": "ucd/extracted/DerivedGeneralCategory.txt", "DerivedCoreProperties.txt": "ucd/DerivedCoreProperties.txt",
    "PropList.txt": "ucd/PropList.txt", "DerivedDecompositionType.txt": "ucd/extracted/DerivedDecompositionType.txt",
    "LineBreak.txt": "ucd/LineBreak.txt", "DerivedBidiClass.txt": "ucd/extracted/DerivedBidiClass.txt",
    "DerivedCombiningClass.txt": "ucd/extracted/DerivedCombiningClass.txt", "DerivedJoiningType.txt": "ucd/extracted/DerivedJoiningType.txt",
    "GraphemeBreakProperty.txt": "ucd/auxiliary/GraphemeBreakProperty.txt", "emoji-data.txt": "ucd/emoji/emoji-data.txt",
    "StandardizedVariants.txt": "ucd/StandardizedVariants.txt", "emoji-variation-sequences.txt": "ucd/emoji/emoji-variation-sequences.txt",
    "emoji-sequences.txt": "emoji/emoji-sequences.txt", "confusables.txt": "security/confusables.txt",
}
PINNED = {   # sha256 of each file at 18.0.0 (a changed file stops the run)
    "DerivedGeneralCategory.txt": "d6b151d2d40ee9b1876d26f417980f45ffae47b6055ccf7203cb31f07a030f94",
    "DerivedCoreProperties.txt": "09c928886a178fcafd93c29e4bd59073a058e5a100b716d425cb563ab50f68c9",
    "PropList.txt": "f438f532e8737bb8a2702126cdf9c4af5e357c58c7acf9d9eb2fc7c1a1d955d6",
    "DerivedDecompositionType.txt": "0941d968cf73472500ab3eb807c02d85e6d7510832a2be7e5d21bd6c08e96e92",
    "LineBreak.txt": "ae8cf1970c73f3f1a12d77852df96c4b2b1723ca8b388e36bb5739250c6849de",
    "DerivedBidiClass.txt": "d9e23222522551348ea1ccfbb4f62efbf98982afb95840f8959c08ed992c5607",
    "DerivedCombiningClass.txt": "ef6b2611cfb660dba3f6b458b9eb4b05f44ed2417302ee7749d7f0f348793121",
    "DerivedJoiningType.txt": "e2408ff2c92b175b0f7bf62c989bbb54c7b077528fe31f8d69b96fa09e7d61ed",
    "GraphemeBreakProperty.txt": "0839dcb79e4ac639ecd538b1abf7c9d22e3f9dd265b7e182d33627aa4d75b45a",
    "emoji-data.txt": "80d00f8e616a0ef27fd6b8de3b758c06383b5d917e2977709578e68baf733bf1",
    "StandardizedVariants.txt": "c7ae634a7e2bb0932258548a1e81df984fbb38e30cecf4269391d6a4f94581ac",
    "emoji-variation-sequences.txt": "ff1707564aa1f1b2fcf4ec92d609d4cb26940bc0d4dcf07f5328ad6879e84da3",
    "emoji-sequences.txt": "1823dce71f3dd9cb0ad1976797baee4ffbdc1909756f43af8ce4c57f732843a4",
    "confusables.txt": "6ed3ee967c9dfdf6677d563c9985182fbc50a2efb7d6059cd57b2e2ce18f5b92",

}

def fetch(dest: Path) -> None:
    for name, rel in FILES.items():
        with urllib.request.urlopen(BASE + rel, timeout=120) as r:
            (dest / name).write_bytes(r.read())

def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()

def ranges(d: Path, fname: str, want=None) -> dict:
    out = {}
    for line in open(d / fname, encoding="utf-8-sig"):
        line = line.split("#")[0].strip()
        if not line:
            continue
        f = [x.strip() for x in line.split(";")]
        if want and f[1] != want:
            continue
        a, b = (f[0].split("..") + [f[0]])[:2]
        for c in range(int(a, 16), int(b, 16) + 1):
            out[c] = f[1]
    return out

GC_BITS = {"Cc": 1, "Cf": 2, "Co": 3, "Cs": 4, "Cn": 5, "Zl": 6, "Zp": 7}   # everything else: 0
BIDI = {"L": 0, "R": 1, "AL": 2, "other": 3, "explicit": 4, "NSM": 5}
JT = {"U": 0, "D": 1, "L": 2, "R": 3, "C": 4, "T": 5}
GCB = {"other": 0, "Extend": 1, "ZWJ": 2, "SpacingMark": 3}
EXPLICIT = {"LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"}
# flag layout (one Int per range): gc 3 bits | DI 1 | WS 1 | PCM 1 | IDEO 1 | SA 1 | BIDI 3 | NS 1 | VIRAMA 1 | JT 3 | GCB 2 | EP 1 | ESC 1
SHIFT = {"gc": 0, "DI": 3, "WS": 4, "PCM": 5, "IDEO": 6, "SA": 7, "BIDI": 8, "NS": 11, "VIRAMA": 12, "JT": 13, "GCB": 16, "EP": 18, "ESC": 19}

def build(d: Path):
    GC = ranges(d, "DerivedGeneralCategory.txt")
    DI = set(ranges(d, "DerivedCoreProperties.txt", "Default_Ignorable_Code_Point"))
    WS = set(ranges(d, "PropList.txt", "White_Space"))
    PCM = set(ranges(d, "PropList.txt", "Prepended_Concatenation_Mark"))
    IDEO = set(ranges(d, "PropList.txt", "Ideographic"))
    DT = ranges(d, "DerivedDecompositionType.txt")
    LB = ranges(d, "LineBreak.txt")
    BC = ranges(d, "DerivedBidiClass.txt")
    CCC = ranges(d, "DerivedCombiningClass.txt")
    JTY = ranges(d, "DerivedJoiningType.txt")
    GCBP = ranges(d, "GraphemeBreakProperty.txt")
    EP = set(ranges(d, "emoji-data.txt", "Extended_Pictographic"))
    conf = {}
    for line in open(d / "confusables.txt", encoding="utf-8-sig"):
        line = line.split("#")[0].strip()
        if line:
            f = [x.strip() for x in line.split(";")]
            conf[int(f[0], 16)] = tuple(int(x, 16) for x in f[1].split())
    skel = lambda c: conf.get(c, (c,))
    ESC = {c for c in set(conf) | {0x27E6, 0x27E7} if skel(c) in (skel(0x27E6), skel(0x27E7))}
    vs = set()
    for fn in ("StandardizedVariants.txt", "emoji-variation-sequences.txt"):
        for line in open(d / fn, encoding="utf-8"):
            line = line.split("#")[0].strip()
            if line:
                seq = line.split(";")[0].split()
                if len(seq) == 2:
                    vs.add((int(seq[0], 16) << 21) | int(seq[1], 16))
    tags = []
    for line in open(d / "emoji-sequences.txt", encoding="utf-8"):
        if "RGI_Emoji_Tag_Sequence" in line and not line.startswith("#"):
            tags.append([int(x, 16) for x in line.split(";")[0].split()])
    flags = []
    for c in range(0x110000):
        g = GC.get(c, "Cn")
        b = BC.get(c, "L")
        bid = BIDI["explicit"] if b in EXPLICIT else BIDI["NSM"] if b == "NSM" else BIDI.get(b, BIDI["other"]) if b in ("L", "R", "AL") else BIDI["other"]
        ccc = int(CCC.get(c, "0"))
        f = GC_BITS.get(g, 0) << SHIFT["gc"]
        f |= (c in DI) << SHIFT["DI"] | (c in WS) << SHIFT["WS"] | (c in PCM) << SHIFT["PCM"]
        f |= (c in IDEO and DT.get(c, "None") == "None") << SHIFT["IDEO"]
        f |= (LB.get(c) == "SA") << SHIFT["SA"]
        f |= bid << SHIFT["BIDI"]
        f |= (ccc != 0) << SHIFT["NS"] | (ccc == 9) << SHIFT["VIRAMA"]
        f |= JT.get(JTY.get(c, "U"), 0) << SHIFT["JT"]
        f |= GCB.get(GCBP.get(c, "other"), 0) << SHIFT["GCB"]
        f |= (c in EP) << SHIFT["EP"] | (c in ESC) << SHIFT["ESC"]
        flags.append(f)
    runs, start = [], 0
    for c in range(1, 0x110001):
        if c == 0x110000 or flags[c] != flags[start]:
            runs.append((start, c - 1, flags[start]))
            start = c
    return runs, sorted(vs), tags

def encode(runs, vs, tags):
    ranges_s = ";".join(f"{a:x},{b:x},{f:x}" for a, b, f in runs)
    vs_s = ",".join(f"{k:x}" for k in vs)
    tags_s = ";".join(",".join(f"{c:x}" for c in t) for t in tags)
    return ranges_s, vs_s, tags_s

def chunks(s: str, n: int = 30000):
    return [s[i:i + n] for i in range(0, len(s), n)]

def main() -> None:
    args = sys.argv[1:]
    here = Path(__file__).resolve().parent
    root = here.parents[2]   # apps/
    if "--ucd" in args:
        d = Path(args[args.index("--ucd") + 1])
    else:
        d = Path(tempfile.mkdtemp(prefix="ucd-"))
        fetch(d)
    got = {n: sha(d / n) for n in FILES}
    if "--print-pins" in args:
        for n, h in got.items():
            print(f'    "{n}": "{h}",')
        return
    bad = [n for n in FILES if PINNED.get(n) != got[n]]
    if bad:
        sys.exit("files differ from the pinned sha256: " + ", ".join(bad))
    runs, vs, tags = build(d)
    r, v, t = encode(runs, vs, tags)
    table_sha = hashlib.sha256((VERSION + "\n" + r + "\n" + v + "\n" + t).encode()).hexdigest()
    head = f"// GENERATED by apps/shared/tools/approval-text-table/gen.py from Unicode {VERSION}. Do not edit. table_sha256={table_sha}\n"
    kt = head + "package chat.kelo.app.chat\n\n/** The Unicode data the approval text rule reads (ApprovalText): one pinned version, never the runtime's own tables. */\n"
    kt += f'internal object ApprovalTextTable {{\n    const val VERSION = "{VERSION}"\n    const val SHA256 = "{table_sha}"\n'
    kt += "    /** `start,end,flags;...` (hex): the flag layout is in gen.py (SHIFT). */\n    val RANGES: List<String> = listOf(\n" + ",\n".join(f'        "{c}"' for c in chunks(r)) + ",\n    )\n"
    kt += "    /** `(base shl 21) or selector` keys (hex), sorted. */\n    val VARIANTS: List<String> = listOf(\n" + ",\n".join(f'        "{c}"' for c in chunks(v)) + ",\n    )\n"
    kt += f'    /** The tag sequences that are emoji (England, Scotland, Wales): code points (hex) of each, `;` between. */\n    const val TAG_SEQUENCES = "{t}"\n}}\n'
    sw = head + "import Foundation\n\n/// The Unicode data the approval text rule reads (ApprovalText): one pinned version, never the runtime's own tables.\n"
    sw += f'enum ApprovalTextTable {{\n    static let version = "{VERSION}"\n    static let sha256 = "{table_sha}"\n'
    sw += '    /// `start,end,flags;...` (hex): the flag layout is in gen.py (SHIFT).\n    static let ranges = ' + '"' + r + '"\n'
    sw += '    /// `(base << 21) | selector` keys (hex), sorted.\n    static let variants = "' + v + '"\n'
    sw += f'    static let tagSequences = "{t}"\n}}\n'
    kt_path = root / "shared/src/commonMain/kotlin/chat/kelo/app/chat/ApprovalTextTable.kt"
    sw_path = root / "ios/KeloCore/Sources/KeloCore/Chat/ApprovalTextTable.swift"
    kt_path.write_text(kt, encoding="utf-8")
    sw_path.write_text(sw, encoding="utf-8")
    print("table_sha256", table_sha, "ranges", len(runs), "variants", len(vs), "tag sequences", len(tags))

main()
