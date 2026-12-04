"""Mail that Kelo sends, reads and lists is never cut silently (briefs/p-caps-mail.md). The rows done so far: a designed mail is sanitised
and previewed whole, a send takes as many recipients as the mailbox accepts, a code past line 200 is found, email_read reads every uid."""

from __future__ import annotations

from email.message import EmailMessage

from test_mail import ADDRESS, PASSWORD, FakeMailServer, message

from assistant import mail_html
from assistant.mail import Mail
from assistant.store import Store
from assistant.tools.mail_tools import mail_tools


def test_a_designed_mail_of_120000_characters_is_sanitised_and_converted_whole():
    html = "<p>start</p>" + "<p>x</p>" * 15_000 + "<table><tr><td>END</td></tr></table>"
    assert len(html) > 120_000
    assert "END" in mail_html.clean(html) and "END" in mail_html.to_text(html)


def test_a_one_megabyte_html_is_read_to_the_end():
    html = "<div>" + "<span>word</span> " * 60_000 + "<b>LAST</b></div>"
    assert len(html) > 1_000_000
    assert "LAST" in mail_html.to_text(html)


def test_the_preview_of_a_thousand_blocks_has_a_thousand_blocks():
    html = "".join(f"<p>block {i}</p>" for i in range(1000))
    got = mail_html.preview(html)
    assert got is not None and len(got.blocks) == 1000 and got.cut is False
    assert "block 999" in got.html


def test_a_code_past_line_200_and_char_4000_is_found():
    from assistant.tools.login_code import _candidates
    text = "\n".join(f"line {i} of the mail" for i in range(400)) + "\n482913\n"
    assert any(code == "482913" for _score, code, _clear in _candidates(text))


async def _tools(tmp_path):
    fake = FakeMailServer()
    st = Store(tmp_path / "s.db")
    mail = Mail(st, imap=fake.imap, smtp=fake.smtp)
    await mail.connect("gmail", ADDRESS, PASSWORD)
    return fake, {t.name: t for t in mail_tools(mail)}


async def test_a_send_to_35_recipients_goes_out(tmp_path):
    fake, tools = await _tools(tmp_path)
    to = [f"u{i}@example.com" for i in range(35)]
    args = {"to": to, "subject": "hi", "body": "hello"}
    assert await tools["email_send"].validate(args) is None
    out = await tools["email_send"].handler(args)
    assert out.startswith("sent to"), out
    assert len(fake.sent) == 1


async def test_email_read_reads_every_uid_asked(tmp_path):
    fake, tools = await _tools(tmp_path)
    for i in range(3, 15):
        fake.box[str(i)] = message(str(i), f"s{i}@example.com", f"subject {i}", f"body of {i}", f"<m{i}@example.com>")
    uids = [str(i) for i in range(1, 15)]
    got = await tools["email_read"].handler({"uids": uids})
    for u in uids:
        assert f"--- message uid {u} ---" in got, u


async def test_a_long_message_can_be_read_on_from_an_offset(tmp_path):
    fake, tools = await _tools(tmp_path)
    fake.box["9"] = message("9", "long@example.com", "long one", "a" * 30_000 + "THE END", "<m9@example.com>")
    first = await tools["email_read"].handler({"uid": "9"})
    assert len(first) <= 20_000 and "THE END" not in first      # one result holds one size; the cut is told, with the next start
    import re
    nxt = int(re.search(r"call email_read again with uid=9 and start=(\d+) for more", first).group(1))
    second = await tools["email_read"].handler({"uid": "9", "start": nxt})
    assert "THE END" in second and "[The message: characters" not in second
    tail = await tools["email_read"].handler({"uid": "9", "start": 29_990})
    assert "THE END" in tail and "a" * 100 not in tail


async def test_several_long_messages_name_what_was_not_shown(tmp_path):
    fake, tools = await _tools(tmp_path)
    fake.box["8"] = message("8", "l8@example.com", "eight", "b" * 15_000 + "END8", "<m8@example.com>")
    fake.box["9"] = message("9", "long@example.com", "long one", "a" * 30_000 + "END9", "<m9@example.com>")
    got = await tools["email_read"].handler({"uids": ["8", "9", "1"]})
    from assistant.agent.fence import render
    assert len(render(got, source="email")) <= 20_000
    assert "END8" in got and "uid=9 and start=" in got
    assert "Not shown yet: uid 1" in got


async def test_the_booking_classifier_gets_the_whole_mail():
    from assistant.event_kinds import MailBookings
    seen = []

    async def ask(system, user):
        seen.append(user)
        return None
    body = "word " * 1800 + "THE END"
    await MailBookings(ask).read([("m1", "S" * 400, body)])
    assert seen and "THE END" in seen[0] and ("S" * 400) in seen[0]


async def test_email_list_says_how_many_more_matched_and_pages_by_offset(tmp_path):
    fake, tools = await _tools(tmp_path)
    for i in range(3, 26):
        fake.box[str(i)] = message(str(i), f"s{i}@example.com", f"subject {i}", f"body {i}", f"<m{i}@example.com>")
    fake_search_all = [str(i).encode() for i in range(1, 26)]

    orig = fake.imap

    def imap(host):
        conn = orig(host)
        real = conn.uid

        def uid(cmd, *a):
            if cmd == "SEARCH":
                fake.searches.append(a)
                return "OK", [b" ".join(fake_search_all)]
            return real(cmd, *a)
        conn.uid = uid
        return conn
    fake.imap = imap
    mail = Mail(Store(tmp_path / "s2.db"), imap=fake.imap, smtp=fake.smtp)
    await mail.connect("gmail", ADDRESS, PASSWORD)
    t = {x.name: x for x in mail_tools(mail)}
    first = await t["email_list"].handler({"limit": 10})
    assert "uid 25" in first and "uid 16" in first and "uid 15" not in first and "[15 more matched; call email_list again with offset=10 for them]" in first
    second = await t["email_list"].handler({"limit": 10, "offset": 10})
    assert "uid 15" in second and "uid 6" in second and "[5 more matched;" in second


async def test_the_briefing_look_back_goes_past_thirty_bulk_mails(tmp_path):
    from email.message import EmailMessage as EM
    fake, _ = await _tools(tmp_path)
    for i in range(3, 46):          # 43 newer bulk mails, newest last: uids 3..45; the two personal mails (1, 2) are the oldest
        m = EM()
        m["From"], m["To"], m["Subject"], m["Date"], m["Message-ID"] = "ads@example.com", ADDRESS, f"sale {i}", "Fri, 06 Nov 2026 10:00:00 +0900", f"<b{i}@example.com>"
        m["List-Unsubscribe"] = "<mailto:u@example.com>"
        m.set_content("buy")
        fake.box[str(i)] = m.as_bytes()
    all_uids = [str(i).encode() for i in range(1, 46)]
    orig = fake.imap

    def imap(host):
        conn = orig(host)
        real = conn.uid

        def uid(cmd, *a):
            if cmd == "SEARCH":
                return "OK", [b" ".join(all_uids)]
            return real(cmd, *a)
        conn.uid = uid
        return conn
    fake.imap = imap
    mail = Mail(Store(tmp_path / "s3.db"), imap=fake.imap, smtp=fake.smtp)
    await mail.connect("gmail", ADDRESS, PASSWORD)
    got = await mail.list("gmail", "INBOX", "", 2, False, skip_bulk=True)
    assert sorted(m["uid"] for m in got) == ["1", "2"]          # both personal mails are found, however far back they are
