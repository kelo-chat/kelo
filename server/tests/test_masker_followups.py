"""Follow-ups of the secret masker on streamed replies (agent/found_secrets.py `Masker`, agent/loop.py): p-masker-followups.

1. A cut step the next step cannot go on from (a refused cut: the continued step repeats an earlier cut part, or adds nothing) leaves
   each word of the reply once in the run's messages (AgentDone.new_messages).
2. A stop right after a word whose last letters follow a letter or mark outside ASCII (của, für, sesión, może) shows the word. Those
   letters can only be the public start of a key, never a character of its secret part: a full start (KEY_STARTS), a digit, "_" or "-"
   still makes the stop rule hide it. A key start after a space, a mark or an escape is still hidden at a stop, and the stream still
   holds every such word until it is whole.
Fake model, no network; synthetic fake keys only."""

import unicodedata

import pytest

from assistant.agent import run_agent
from assistant.agent.found_secrets import Masker
from assistant.agent.loop import AgentDone, AssistantText
from assistant.providers import Done, TextDelta

from test_masker_stop_tail import FAMILIES, HIDDEN, chat_passes, shown, stopped_turn

LENGTH_NOTE = "The reply reached the AI model's length limit and may be cut off here."


async def run(*passes):
    """run_agent on the model's passes: (shown text, the contents of the run's assistant messages, the stream fn)."""
    fn = chat_passes(*passes, server=False)
    events = [ev async for ev in run_agent("p", "m", [{"role": "user", "content": "rooms?"}], [], stream_fn=fn, max_steps=4)]
    text = "".join(ev.text for ev in events if isinstance(ev, AssistantText))
    done = [ev for ev in events if isinstance(ev, AgentDone)][-1]
    return text, [m.get("content") for m in done.new_messages if m.get("role") == "assistant"], fn


# ------------------------------------------------------------------------------------------- 1. a refused cut (R6)
async def test_a_refused_cut_that_repeats_the_cut_step_keeps_each_word_once_in_the_runs_messages():
    # step 2 is step 1 again (no new text): the run ends there. Step 1's message keeps its cut word as the model was shown it; step 2's
    # message keeps the words it showed and the stop rule's text for its own cut word, never the view of that word beside it
    text, msgs, fn = await run([TextDelta("Rooms 5 left 1"), Done("length")], [TextDelta("Rooms 5 left 1"), Done("length")])
    assert len(fn.calls) == 2, text
    assert msgs == ["Rooms 5 left 1", "Rooms 5 left " + HIDDEN], msgs
    assert "".join(msgs) == text.replace(LENGTH_NOTE, ""), (msgs, text)   # the run's record is what was shown, word for word


@pytest.mark.parametrize("passes, record", [
    ([[TextDelta("Rooms left: 1"), Done("length")], [Done("length")]], ["Rooms left: 1"]),
    ([[TextDelta("Rooms left: 1"), Done("length")], [TextDelta("2"), Done("length")], [Done("length")]], ["Rooms left: 1", "2"]),
], ids=["cut once", "cut twice inside the word"])
async def test_a_refused_cut_whose_step_added_nothing_keeps_the_cut_word_once(passes, record):
    # the continued step adds nothing to the cut word and is cut again: the reader sees the stop rule's text in its place, the run's
    # messages hold the word once (where it began, as the model was shown it), not once more as the last step's own text
    text, msgs, _ = await run(*passes)
    assert text.replace(LENGTH_NOTE, "").rstrip().endswith(HIDDEN), text
    assert [m for m in msgs if m] == record, msgs


# ------------------------------------------------------------------------------------------- 2. a stop after letters of another script (R5)
WORDS = [
    "Đây là phòng của", "Chúng ta gặp nhau ở giữa", "Bạn có thể dùng khôn",   # vi (the last stopped inside "không")
    "Das ist für", "Viele Grüße", "Bitte den Schlüs",                            # de
    "Inicia sesión", "Hace dos días", "Ellos están", "Abre la pági",             # es
    "To może", "Który pła",                                                       # pl
    unicodedata.normalize("NFD", "Đây là phòng của"),                             # the same word written with combining marks
]


@pytest.mark.parametrize("text", WORDS)
def test_a_stop_after_letters_that_follow_a_letter_of_another_script_shows_the_word(text):
    m = Masker()
    assert m.feed(text) + m.stop() == text


async def test_the_owner_who_stops_a_reply_on_such_a_word_sees_it_and_it_is_stored(tmp_path):
    events, stored = await stopped_turn(tmp_path, [TextDelta("Đây là phòng của")])
    text = shown(events)
    assert text.rstrip().endswith("của") and HIDDEN not in text, text
    assert stored and stored[-1].strip() == text.strip(), stored


STARTS = {"aws": "AKIA", "github": "ghp_", "google": "AIza", "jwt": "eyJ", "generic": "", "openai": "sk-proj-", "anthropic": "sk-ant-",
          "stripe": "sk_live_", "slack": "xoxb-"}   # the fixed public start of each family of FAMILIES (secret_guard._KNOWN)
GLUES = ["ü", "ủ", "ủ", "ß", "é", "ż", "Ж", "키는", "的", "ก", "ا"]   # letters and marks outside ASCII, right before the key


def test_a_stop_after_a_letter_of_another_script_never_shows_a_character_past_a_keys_fixed_start():
    assert set(STARTS) == set(FAMILIES)
    bad = []
    for family, key in FAMILIES.items():
        start, secret = STARTS[family], key[len(STARTS[family]):]
        for glue in GLUES:
            for c in range(1, len(key) + 1):
                text = "Value: x" + glue + key[:c]
                for split in [None, *range(max(1, len(text) - 8), len(text))]:   # one piece, or two split inside the key's first letters
                    m = Masker()
                    out = (m.feed(text) if split is None else m.feed(text[:split]) + m.feed(text[split:])) + m.stop()
                    if (start and start in out) or any(secret[i:i + 3] in out for i in range(len(secret) - 2)):
                        bad.append((family, glue, c, split, out))
    assert not bad, f"{len(bad)} stops show a key's start or secret part: {bad[:3]}"


def test_the_stream_still_holds_a_key_start_after_a_letter_of_another_script_until_it_is_whole():
    m = Masker()
    out = m.feed("Value: xüAKI") + m.feed("AZQ81LMN0PQRSTUVW done.") + m.finish()
    assert "AKI" not in out and HIDDEN in out and out.endswith(" done."), out
    assert Masker().feed("Das ist für") == "Das ist "   # held until the next space, as before: only a stop reads it by the stop rule


@pytest.mark.parametrize("text", ["Value: AKI", "Value: *AKI", 'Value: "AKI', "Value: “AKI", "値：AKI", 'note: "line\\nAKI',
                                  "Value: sk", "Value: gi"])
def test_a_stop_after_a_space_a_mark_or_an_escape_still_hides_a_key_start(text):
    m = Masker()
    out = m.feed(text) + m.stop()
    assert out.endswith(HIDDEN), out
