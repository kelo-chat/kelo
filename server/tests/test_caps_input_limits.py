"""What the owner types, pastes or saves reaches the server whole: no input cap on a text the owner or the agent writes.

Each check is a removed silent cut (briefs/p-caps-app-fields.md, part 2). A refusal here would be a new silent stop, so the
limit is gone rather than moved.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from assistant.agent import Tool  # noqa: F401  (imports the agent package the same way the other tests do)
from assistant.api.browser import BrowserTaskIn
from assistant.api.data import ImportTextIn
from assistant.api.files import FileIn
from assistant.goals import GoalBook
from assistant.home import Home
from assistant.schedules import Schedules
from assistant.server import AnswerIn, TalkIn


def test_a_long_message_is_not_refused():
    assert len(TalkIn(text="x" * 60_000).text) == 60_000


def test_quick_reply_answers_are_not_counted_or_bounded():
    answers = [AnswerIn(question=i, value="v" * 1_000) for i in range(12)]
    talk = TalkIn(text="ok", answers=answers)
    assert len(talk.answers) == 12 and len(talk.answers[0].value) == 1_000
    assert AnswerIn(question=25, value="a").question == 25


def test_a_quick_reply_answer_is_kept_whole_by_the_goal_check():
    text = "word " * 300                      # 1500 characters, the old cut was 300
    assert GoalBook.check_answer({"kind": "text"}, text) == " ".join(text.split())
    assert GoalBook.check_answer({"kind": "choice"}, "Other " + "x" * 400).endswith("x")


def test_a_schedule_keeps_a_long_name_and_prompt():
    Schedules._check_text("n" * 120, "p" * 5_000)   # no ScheduleError


def test_a_file_save_of_300000_characters_is_accepted():
    assert len(FileIn(content="c" * 300_000).content) == 300_000


def test_an_agent_write_of_300000_bytes_is_saved_whole(tmp_path):
    home = Home(tmp_path)
    body = "# notes\n" + "line of text\n" * 25_000        # about 300 KB
    assert len(body.encode("utf-8")) > 200_000
    home.write("notes/long.md", body)
    # the file on disk is whole (a read by the agent may still show a told "[truncated ...]" note: that is the read tool's own limit)
    assert (tmp_path / "notes" / "long.md").read_text(encoding="utf-8") == body


def test_a_browser_task_prompt_of_10000_characters_is_accepted():
    assert len(BrowserTaskIn(prompt="p" * 10_000).prompt) == 10_000


def test_an_import_of_3000000_characters_is_accepted():
    assert len(ImportTextIn(text="t" * 3_000_000).text) == 3_000_000


def test_an_empty_message_is_still_refused():
    with pytest.raises(ValidationError):
        TalkIn(text="")


# ---- round 4: the remaining server cuts on what the owner types (mail app password, vault password, checklist, address
# note, phone device name). Each one used to refuse or cut silently; now it is kept whole.

def test_a_mail_app_password_of_300_characters_is_accepted():
    from assistant.api.mail_calendar import MailIn
    assert len(MailIn(provider="imap", address="me@example.com", password="p" * 300).password) == 300


def test_a_vault_login_password_of_600_characters_is_accepted():
    from assistant.api.vault import LoginIn
    assert len(LoginIn(username="me", password="p" * 600).password) == 600


def test_a_checklist_keeps_more_than_30_items_of_more_than_300_characters():
    from assistant.checklist import ChecklistIn, checklist_items, with_items
    items = [f"item {i} " + "x" * 400 for i in range(40)]
    assert len(ChecklistIn(items=items).items) == 40
    assert len(with_items("", items).splitlines()) == 40
    assert len(checklist_items(with_items("", items))) == 40
    assert checklist_items(with_items("", items[:1]))[0].endswith("x" * 400)


def test_a_delivery_note_of_300_characters_is_kept_whole():
    from assistant.shipping import ShippingBook
    from assistant.store import Store
    kr = {"country": "KR", "name": "홍길동", "postal_code": "06236", "address_line1": "서울특별시 강남구 테헤란로 152",
          "address_line2": "10층", "phone": "010-1234-5678", "label": "집"}
    note = "문 앞에 " * 40                       # 240 characters: the old cut was 200
    assert ShippingBook(Store(":memory:")).add({**kr, "note": note})["note"] == note.strip()


async def test_a_phone_device_name_of_60_characters_is_kept_whole(tmp_path):
    import httpx
    from test_devices import add_phone, bearer
    from test_phone_calendar import app_for, snapshot
    from test_server import Running
    name = "Pixel 8 Pro " + "n" * 48          # 60 characters: the old cut was 40
    async with Running(app_for(tmp_path)) as srv, httpx.AsyncClient(base_url=srv.url) as c:
        _, r = await add_phone(c, "Pixel")
        phone = bearer(r.json()["token"])
        assert (await c.put("/api/phone-calendar", json=snapshot(name=name), headers=phone)).json()["ok"]
        st = (await c.get("/api/phone-calendar", headers=phone)).json()
        assert [d["name"] for d in st["devices"] if d["this"]] == [name]


def test_a_secret_over_4096_characters_is_still_refused_as_a_protection():
    # kept on purpose (`# source: protection`): a stored credential value has one bound on the request
    from assistant.api.connections import SecretIn
    import pytest as _pytest
    with _pytest.raises(ValidationError):
        SecretIn(secret="s" * 4097)
    assert len(SecretIn(secret="s" * 4096).secret) == 4096


# ---- round 5: the server cuts and refusals that had no source (protection kept only where it is sourced)

def test_a_long_provider_key_is_accepted_whole():
    from assistant.api.providers import KeyIn
    assert len(KeyIn(api_key="k" * 600).api_key) == 600


def test_a_shipping_label_of_60_characters_is_kept_whole_and_profiles_are_not_counted():
    from assistant.shipping import ShippingBook
    from test_address_shipping import US
    from assistant.store import Store
    book = ShippingBook(Store(":memory:"))
    assert book._check({**US, "label": "L" * 60})["label"] == "L" * 60
    for i in range(35):
        book.add({**US, "label": f"Place {i}"})
    assert len(book.profiles()) == 35


def test_an_address_name_and_postal_code_are_kept_whole():
    from assistant import address
    from test_address_shipping import JP
    long_name = "N" * 150
    assert address.clean({**JP, "name": long_name})["name"] == long_name
    assert address._text("P" * 25, "postal_code") == "P" * 25


def test_a_phone_contact_and_message_are_kept_whole():
    from assistant.phone_data import clean_contact, clean_message
    contact = clean_contact({"name": "n" * 300, "org": "o" * 200, "title": "t" * 200,
                             "phones": [{"number": "0" * 60 + "1", "label": "l" * 50}],
                             "emails": ["a" * 150 + "@example.com"], "birthday": "1990-01-02"})
    assert len(contact["name"]) == 300 and len(contact["org"]) == 200 and len(contact["title"]) == 200
    assert len(contact["phones"][0]["number"]) == 61 and len(contact["phones"][0]["label"]) == 50
    assert contact["emails"][0].endswith("@example.com") and len(contact["emails"][0]) == 162
    assert contact["birthday"] == "1990-01-02"
    message = clean_message({"address": "1" * 80, "name": "n" * 150, "body": "b" * 2500, "at": 1_700_000_000})
    assert len(message["address"]) == 80 and len(message["name"]) == 150 and len(message["body"]) == 2500


def test_a_phone_calendar_event_text_is_kept_whole():
    from assistant.phone_calendar import clean_event, fingerprint
    base = {"start": 1_700_000_000, "end": 1_700_003_600}
    e = clean_event({**base, "title": "t" * 400, "location": "l" * 400, "calendar": "c" * 200, "notes": "n" * 900,
                     "account": "a" * 200, "account_type": "x" * 100})
    assert len(e["title"]) == 400 and len(e["location"]) == 400 and len(e["calendar"]) == 200
    assert len(e["notes"]) == 900 and len(e["account"]) == 200 and len(e["account_type"]) == 100
    assert fingerprint({**e}) != fingerprint({**e, "title": "t" * 300})
