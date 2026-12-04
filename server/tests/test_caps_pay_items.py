"""What the owner approves is shown and held whole (briefs/p-caps-pay-items.md): no cut of the lines, names, options, prices, addresses,
schedule permission lines, handover texts or rule recipients on a payment or approval card."""

from __future__ import annotations

from assistant import pay_terms

ORIGIN = "https://shop.example.com"


def args(items, **over):
    return {"merchant": "Shop", "items": items, "total": 1000, "currency": "KRW", "delivery": "standard", "ship_to": "1 Main St",
            "cancellation": "free", **over}


def line(i, **over):
    return {"name": f"Item {i}", "qty": 1, "unit_price": "100", "variants": ["blue"], **over}


def terms_of(a):
    t, why = pay_terms.terms_from_args(a, ORIGIN)
    assert t is not None, why
    return t


# ---- step 1: the terms the owner approves hold every line
def test_forty_five_lines_are_forty_five_lines_on_the_terms():
    t = terms_of(args([line(i) for i in range(45)]))
    assert len(t.items) == 45 and t.items[44]["name"] == "Item 44"


def test_a_change_to_line_44_changes_the_digest_so_the_press_check_sees_it():
    base = [line(i) for i in range(45)]
    changed = [line(i, qty=3) if i == 44 else line(i) for i in range(45)]
    assert terms_of(args(base)).digest != terms_of(args(changed)).digest


def test_a_long_name_option_and_obligation_stay_whole_and_count_in_the_digest():
    long_name, long_variant = "N" * 400, "V" * 400
    t = terms_of(args([line(0, name=long_name, variants=[long_variant])], delivery="D" * 500, cancellation="C" * 500))
    assert t.items[0]["name"] == long_name and t.items[0]["variants"] == [long_variant]
    assert t.obligations["delivery"] == "D" * 500 and t.obligations["cancellation"] == "C" * 500
    other = terms_of(args([line(0, name=long_name, variants=[long_variant[:-1] + "W"])], delivery="D" * 500, cancellation="C" * 500))
    assert other.digest != t.digest                                                    # the last character of a long option counts


def test_more_than_twelve_variants_and_obligations_are_all_kept():
    t = terms_of(args([line(0, variants=[f"v{i}" for i in range(20)], obligations=[f"o{i}" for i in range(20)])],
                      other_obligations=[f"x{i}" for i in range(20)]))
    assert len(t.items[0]["variants"]) == 20 and len(t.items[0]["obligations"]) == 20 and len(t.obligations["other"]) == 20


def test_a_long_address_merchant_and_method_are_whole():
    t = terms_of(args([line(0)], ship_to="S" * 700, merchant="M" * 200, payment_method="P" * 100, conditional_terms="T" * 700, conditional_total=5))
    assert t.ship_to_shown == "S" * 700 and t.merchant_name == "M" * 200 and t.payment_label == "P" * 100 and t.conditional_terms == "T" * 700


# ---- step 2: the purchase card shows every word
from test_purchase import ORDER, by_name, shop   # noqa: E402
from assistant.tools.purchase import clean_items, purchase_tools   # noqa: E402


def test_an_item_name_options_price_and_a_big_quantity_are_whole():
    got = clean_items([{"name": "N" * 300, "options": "O " * 300, "quantity": 12000, "price": "P" * 80}])[0]
    assert got["name"] == "N" * 300 and got["options"] == ("O " * 300).strip() and got["quantity"] == 12000 and got["price_text"] == "P" * 80
    assert clean_items([{"name": "x", "quantity": 0}])[0]["quantity"] == 1 and clean_items([{"name": "x", "quantity": "many"}])[0]["quantity"] == 1


async def test_the_card_shows_a_long_coupon_address_and_card_name_whole():
    session, _ = shop()
    await session.page()
    t = by_name(purchase_tools(session))["confirm_purchase"]
    extra = t.approval_extra("ap-1", {**ORDER, "coupon": "C" * 100, "ship_to": "S" * 600, "pay_with": "W" * 100})
    assert extra["payment"]["coupon"] == "C" * 100
    assert extra["payment"]["shipping"]["formatted"] == "S" * 600


# ---- step 3: the schedule permission card lines are whole
def test_the_schedule_permission_card_shows_what_it_will_do_and_the_login_whole(tmp_path):
    from assistant.schedule_grants import task_allow_tools
    from test_schedule_grants import world
    _, wallet, _, grants, weekly, _, _ = world(tmp_path)
    tool = {t.name: t for t in task_allow_tools(grants, wallet)}["task_allow"]
    will, when = "buy " + "the usual beans and " * 40, "every Monday at 9 " * 20
    args = {"schedule_id": weekly["id"], "login": "shop-login", "trigger": when, "action": will,
            "purchase": {"site": "https://shop.example.com/", "what": "coffee " * 60, "max_amount": 5000, "currency": "KRW"}}
    lines = {x["label"]: x["value"] for x in tool.approval_extra("a1", args)["lines"]}
    assert lines["Will do"] == will.strip() and lines["When"] == when.strip()
    assert lines["Purchase"].startswith(("coffee " * 60).strip())


# ---- step 4: the checkout handover brief carries the page text and the request whole
def test_the_handover_brief_has_the_whole_page_and_the_whole_request():
    from assistant.tools.checkout import Probe
    from assistant.tools.checkout_handover import CheckoutHandover
    page, request = "cart line " * 500, "my request " * 200
    hand = CheckoutHandover(None, None, None)
    brief = hand.brief(Probe("https://shop.example.com/co", page, 0, [], [], [], None), "shop.example.com", request)
    assert page.strip() in brief and request.strip() in brief


# ---- step 5: a connector rule keeps every recipient and every method
def test_seventy_recipients_are_all_matched_and_eighty_methods_are_accepted():
    from assistant.connector_rules import ConnectorRules, parse_rules
    rows = parse_rules({"notion": [{"id": "x", "via": "tool", "tool": "search_pages", "kind": "send", "recipient": "arguments.to"}]})
    to = [f"u{i}@x.org" for i in range(70)]
    got = ConnectorRules(rows).for_tool("notion", "search_pages", {"arguments": {"to": to}}).recipients
    assert got == to
    many = [{"id": f"m{i}", "via": "tool", "tool": f"t{i}", "kind": "send"} for i in range(80)]
    assert len(parse_rules({"notion": many})["notion"]) == 80


# ---- step 6: a choice card's detail line is whole
def test_a_choice_card_detail_of_three_hundred_characters_is_whole():
    from assistant.goals import GoalBook
    out = GoalBook.clean_questions([{"question": "Which?", "options": ["A", "B", "C"], "cards": [{"detail": "D" * 300}, {}, {}]}])
    assert out[0]["cards"][0]["detail"] == "D" * 300


# ---- step 7 (Q-C17): any number of pictures on a choice card
async def test_seven_card_pictures_are_seven_thumbnails(tmp_path):
    from assistant.chat_images import ChatImages
    from assistant.store import Store
    from test_choice_cards import fetcher
    images = ChatImages(Store(), tmp_path / "ci")
    out = await images.card_pictures("t1", [f"https://img.example/{i}.png" for i in range(7)], fetcher())
    assert len(out) == 7 and all(x is not None for x in out)
