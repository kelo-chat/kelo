"""repeats.collapse_repeat on a long reply: the work is counted in normalizations (repeats.form), never timed. A reply that says the
same words over and over takes one, and so does a long reply of many different paragraphs; collapse_repeat compares no texts by
likeness at all (test_repeat_exact.py). Only words that are exactly the end of what is kept are ever cut, on every input of a
corpus of repeats, near repeats and non-repeats. Synthetic texts only."""

import random

import pytest

from assistant import repeats
from assistant.repeats import norm


class Steps:
    """Counts repeats' normalizations (form, what texts are compared by); a count past its bound fails at once, so a costly shape
    shows as a failure, never as a long run."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, norms: int) -> None:
        self.norms = 0
        real_form = repeats.form

        def normalized(text):
            self.norms += 1
            assert self.norms <= norms, f"more than {norms} normalizations"
            return real_form(text)

        monkeypatch.setattr(repeats, "form", normalized)


@pytest.mark.parametrize("n", [500, 1000, 2000])
def test_a_reply_that_says_the_same_words_over_and_over_is_cut_with_one_normalization(monkeypatch, n):
    said = "ha " * n
    steps = Steps(monkeypatch, norms=1)   # the same bound for every n: it does not grow with the text
    kept = repeats.collapse_repeat(said)
    assert said.startswith(kept) and len(kept) < len(said)
    assert kept == said[:len(kept)].rstrip() and norm(said[len(kept):]) == norm(kept) and steps.norms == 1


WORDS = ("mail box read new old send reply date range sender subject archive find today later week folder label draft spam "
         "calendar meeting invite moved note list price order track store").split()


def numbered_reply(paragraphs: int, seed: int = 3) -> str:
    rnd = random.Random(seed)
    return "\n\n".join(f"{i + 1}. " + " ".join(rnd.choice(WORDS) for _ in range(10)) + "." for i in range(paragraphs))


@pytest.mark.parametrize("p", [10, 20, 40])
def test_a_long_reply_of_different_paragraphs_is_kept_whole_with_one_normalization(monkeypatch, p):
    said = numbered_reply(p)
    steps = Steps(monkeypatch, norms=1)   # the whole text once; no pair of paragraphs is compared (before A1: each pair once)
    assert repeats.collapse_repeat(said) == said
    assert steps.norms == 1


def test_cut_lengths_are_the_lengths_norm_gives(monkeypatch):
    rnd = random.Random(11)
    atoms = ["ha", "a", "x y", " ", "  ", "\n", "\n\n", "\t", " ", "　", "<message_break/>", "<message_break />",
             "<message_break>", "<message_br", "eak/>", "1.", "받은", "Done."]
    for _ in range(400):
        raw = "".join(rnd.choice(atoms) for _ in range(rnd.randint(0, 25)))
        lengths = repeats._CutLengths(raw)
        for at in range(1, len(raw)):
            got = lengths.at(at)
            assert got is None or got == (len(norm(raw[:at])), len(norm(raw[at:]))), (raw, at)


P1 = "받은편지함의 안 읽은 메일 12통을 모두 읽음으로 바꿨어요. 이제 받은편지함에는 새 메일만 남아 있어요."
P2 = "다시 찾고 싶은 메일이 있으면 보내는 사람이나 제목을 말씀해 주세요. 바로 찾아 드릴게요."
P1_AGAIN = "받은편지함에 있던 안 읽은 메일 12통을 전부 읽음 표시로 바꿨어요. 지금은 새 메일만 남아 있어요."
P2_AGAIN = P2 + " 보관한 메일도 같이 찾아볼 수 있고, 날짜 범위를 정해 주시면 더 정확하게 골라 드릴 수 있어요."
INTRO = ("'Goal A' 다짐을 같이 시작해 볼게요. 맞춤 계획을 세우려고 몇 가지만 여쭤볼게요.<message_break/>"
         "1. 지금 어느 정도인가요?\n2. 언제까지 하고 싶으세요?\n3. 하루에 쓸 수 있는 시간은요?")
REWORDED = INTRO.replace("어느 정도인가요", "어느 정도예요").replace("여쭤볼게요", "물어볼게요")
ATOMS = ["ha", "ah", "a", "b", "x y", " ", "  ", "\n", "\n\n", "\t", " ", "<message_break/>", "<message_break />", "<message_break>",
         "<message_br", "eak/>", "1.", "**", "받은", "메일", "Done.", "ok", "　"]


def corpus() -> list:
    """The existing tests' inputs, then generated repeats, near repeats, non-repeats and restated paragraphs (fixed seed)."""
    rnd = random.Random(7)
    texts = [P1 + "\n\n" + P2 + "\n\n" + P1_AGAIN + "\n\n" + P2_AGAIN,
             P1 + "<message_break/>" + P2 + "<message_break/>" + P1_AGAIN + "<message_break/>" + P2_AGAIN,
             P1 + "\n\n다시 찾고 싶은 메일이 있으면 말씀해 주세요. 지금 바로 찾아볼게요.", P1 + "\n\n" + P2,
             INTRO + "\n\n" + INTRO, INTRO + "\n\n" + REWORDED, INTRO, "ok ok", "", None]
    for n in range(1, 120, 7):
        texts += ["ha " * n, "ha " * n + "h", "  ha " * n, "ha\n\n" * n, "ha<message_break/>" * n]

    def text(k):
        return "".join(rnd.choice(ATOMS) for _ in range(k))

    def mutate(s):
        s = list(s)
        for _ in range(rnd.randint(0, 4)):
            if not s:
                break
            i, op = rnd.randrange(len(s)), rnd.random()
            if op < .4:
                s[i] = rnd.choice("abhx .\n")
            elif op < .7:
                del s[i]
            else:
                s.insert(i, rnd.choice("abhx .\n"))
        return "".join(s)

    for _ in range(800):
        base, r = text(rnd.randint(1, 10)), rnd.random()
        if r < .3:
            texts.append(base * rnd.randint(2, 6))
        elif r < .6:
            texts.append(base + rnd.choice(["", " ", "\n\n", "<message_break/>"]) + mutate(base))
        elif r < .8:
            texts.append(text(rnd.randint(5, 50)))
        else:
            texts.append(mutate(base * rnd.randint(2, 5)) + rnd.choice(["", "\n\n" + text(5)]))
    paras = [P1, P2, P1_AGAIN, P2_AGAIN, "1. 지금 어느 정도인가요?", "Done with the first part.", "새 메일만 남아 있어요.", "ha ha ha"]
    for _ in range(300):
        ps = [rnd.choice(paras) if rnd.random() < .8 else mutate(rnd.choice(paras)) for _ in range(rnd.randint(1, 6))]
        texts.append("".join(p + rnd.choice(["\n\n", "<message_break/>", "\n \n", "\n\n\n"]) for p in ps))
    return texts


def test_only_words_that_are_exactly_the_end_of_what_is_kept_are_ever_cut_on_every_input():
    texts = corpus()
    cut = [t for t in texts if repeats.collapse_repeat(t) != t]
    assert cut   # the corpus holds exact copies too
    for t in cut:
        kept = repeats.collapse_repeat(t)
        assert t.startswith(kept) and norm(t[len(kept):]) and norm(kept).endswith(norm(t[len(kept):])), (t, kept)
