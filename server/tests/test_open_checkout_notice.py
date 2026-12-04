"""The owner's urgent "checkout job still open" notice and the run's one-line report name the job by its title, never by its id."""
from __future__ import annotations

from assistant import i18n
from assistant.workers import OPEN_CHECKOUT_REPORT, open_checkout_text

ROW = {"id": "w0ld01", "title": "Pay at the shop", "url": "https://shop.example/main"}


def test_the_notice_names_the_job_by_its_title_never_its_id():
    text = open_checkout_text(ROW)
    assert '"Pay at the shop"' in text and "shop.example" in text, text
    assert "w0ld01" not in text, text


def test_the_notice_is_in_the_owners_language():
    tok = i18n.use("ko")
    try:
        text = open_checkout_text(ROW)
    finally:
        i18n.reset(tok)
    expected = i18n.catalog("ko")[
        "The purchase was not started: the checkout job \"{title}\" on {site} is still open. Please look at that job."
    ].format(title="Pay at the shop", site="shop.example")
    assert text == expected, text
    assert "w0ld01" not in text, text


def test_a_job_without_a_title_is_named_by_its_site_only():
    for title in ("", "   \n "):
        text = open_checkout_text({"id": "w0ld01", "title": title, "url": "https://shop.example/main"})
        assert "shop.example" in text, text
        assert "w0ld01" not in text and '""' not in text, text


def test_the_run_report_names_the_title_for_the_owner():
    text = OPEN_CHECKOUT_REPORT.format(job="w0ld01", title="Pay at the shop", host="x")
    head, _, report = text.partition("report, in one line")
    assert "w0ld01" in head, text                  # the model keeps the id for its own use
    assert '"Pay at the shop"' in report and "w0ld01" not in report, text
