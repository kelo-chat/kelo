"""The Korean outside-text card reads as plain Korean: whole sentences, no particle after a placeholder (outside_rule TARGET_LINE /
CHANGE_LINE in locales/ko.json; owner screen 2026-11-25 "웹페이지을(를) ... amap.com은(는)", review 2026-11-26: "외부 텍스트 내용" doubled)."""

from assistant import i18n
from assistant.outside_rule import _card_words


def test_the_korean_outside_card_is_the_whole_plain_sentence():
    tok = i18n.use("ko")
    try:
        target = _card_words(["site:amap.com"], {"page"})
        change = _card_words(["calendar"], {"page"})
    finally:
        i18n.reset(tok)
    assert target == "이 단계 전에 Kelo가 다른 사람이 쓴 글을 읽었어요: 웹페이지. 이 단계가 가는 곳은 직접 말씀하신 곳이 아니에요: amap.com."
    assert change == "이 단계 전에 Kelo가 다른 사람이 쓴 글을 읽었어요: 웹페이지. 요청하신 변경이 맞는지 확인해 주세요."
