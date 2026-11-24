"""A long page is read in parts or by words (bulk-job-through, S7): tree_parts and tree_find are pure; a browser reading of a long
accessibility tree shows part 1 with a note how to get the rest, `part` shows the next part, `find` shows only the places with those
words, and a reading by parts or words does not replace the page's last full reading. Fake page only."""

from assistant.tools.browser import MAX_TREE_CHARS
from assistant.tools.page_tree import tree_find, tree_parts

from test_browser_tools import FakePage, session_with


def long_tree(n):
    return "".join(f'- listitem\n  - link "Item {i}" [ref=e{i}]\n' for i in range(1, n + 1))


def test_tree_parts_cover_the_reading_once_in_order_and_stay_within_size():
    tree = long_tree(50)
    parts = tree_parts(tree, 300)
    assert "".join(parts) == tree and len(parts) > 1
    assert all(len(p) <= 300 for p in parts)
    assert tree_parts("", 300) == [""]


def test_tree_find_returns_the_matching_item_with_its_ancestors_and_its_link_only():
    tree = ('- list\n  - listitem\n    - link "Apple" [ref=e1]\n    - button "Buy apple" [ref=e2]\n'
            '  - listitem\n    - link "Pear" [ref=e3]\n  - listitem\n    - link "Apple pie" [ref=e4]\n')
    text, n = tree_find(tree, "apple", 10_000)
    assert n == 3
    assert '- link "Apple" [ref=e1]' in text and '- button "Buy apple" [ref=e2]' in text and '- link "Apple pie" [ref=e4]' in text
    assert '"Pear"' not in text and "- list" in text
    assert tree_find(tree, "mango", 10_000) == ("", 0)


async def test_a_long_page_is_read_in_parts_and_by_words_without_replacing_its_last_reading():
    tree = long_tree(600)
    assert len(tree) > MAX_TREE_CHARS

    class TreePage(FakePage):
        async def aria_snapshot(self, mode=None, timeout=None):
            return tree

    page = TreePage()
    s = session_with(page)
    first = await s.snapshot()
    assert "[A long page: part 1 of" in first and 'ref=e1]' in first and "Item 600" not in first
    second = await s.snapshot(part=2)
    assert "Part 2 of 2" in second and 'link "Item 600"' in second and 'link "Item 1"' not in second
    last = await s.snapshot(part=99)
    assert "This page's reading has" in last and "part(s)" in last
    found = await s.snapshot(find="item 599")
    assert 'The places on this page with "item 599": 1.' in found and 'link "Item 599" [ref=e599]' in found
    assert 'Item 60"' not in found
    assert (await s.snapshot(find="zebra")).count("Nothing on this page") == 1
    many = await s.snapshot(find="item")                                      # 1200 lines (listitem and link): not all fit in one reading
    assert 'The places on this page with "item": 1200; only the first ones fit in this reading.' in many
    assert "browser_read(part=N) reads the whole page in parts" in many and 'link "Item 1" [ref=e1]' in many
    assert "Item 600" not in many
    assert "Item 600" in (await s.snapshot(part=len(tree_parts(tree, MAX_TREE_CHARS))))
    base = s._last_text
    await s.snapshot(find="item 2")
    assert s._last_text == base


async def test_a_long_list_comes_back_at_the_part_around_the_item_last_opened():
    """Owner decision (2026-11-22, S7): when a job returns to a long list, the reading shows the part around the item it last opened
    first (general, not site-specific). Without a clicked item, or when the item is not on the page, part 1 as before."""
    tree = long_tree(600)

    class Ref:
        async def count(self): return 1

    class TreePage(FakePage):
        async def aria_snapshot(self, mode=None, timeout=None):
            return tree

        def locator(self, selector):
            return Ref()

    page = TreePage()
    page.url = "https://example.com/list"
    s = session_with(page)
    parts = tree_parts(tree, MAX_TREE_CHARS)
    k = next(i for i, p in enumerate(parts, 1) if 'link "Item 590"' in p)
    assert k > 1
    before = await s.snapshot()
    assert "[A long page: part 1 of" in before and 'link "Item 590"' not in before
    await s.click("e590")                                                     # the item last opened
    again = await s.snapshot()
    assert f"part {k} of {len(parts)} shown" in again and 'link "Item 590" [ref=e590]' in again
    assert "around the item last opened" in again and 'link "Item 1"' not in again
