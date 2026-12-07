"""Guard against global overlays being nested inside the house detail modal."""

from html.parser import HTMLParser
from pathlib import Path
import unittest


class ElementTree(HTMLParser):
    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr",
    }

    def __init__(self):
        super().__init__()
        self.stack = []
        self.elements = []

    def handle_starttag(self, tag, attrs):
        element = (tag, dict(attrs))
        self.elements.append((element, tuple(self.stack)))
        if tag not in self.VOID_TAGS:
            self.stack.append(element)

    def handle_startendtag(self, tag, attrs):
        self.elements.append(((tag, dict(attrs)), tuple(self.stack)))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break


class ModalStructureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = ElementTree()
        cls.tree.feed((Path(__file__).resolve().parents[1] / "index.html").read_text())

    def find(self, predicate):
        matches = [(element, parents) for element, parents in self.tree.elements if predicate(element)]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def test_global_overlays_are_outside_house_detail(self):
        detail, _ = self.find(lambda e: e[1].get("x-show") == "detailHouse")
        for expression in (
            "showManualAddressModal", "showShortcuts", "compareHouses.length > 0",
            "dedupGroups.length > 0", "sameEngineDedupOpen", "confirmModal.show",
            "toastMessage", "tooltip.visible",
        ):
            with self.subTest(expression=expression):
                _, parents = self.find(lambda e: e[1].get("x-show") == expression)
                self.assertNotIn(detail, parents)

    def test_detail_footer_is_outside_fullscreen_scroll_body(self):
        detail, _ = self.find(lambda e: e[1].get("x-show") == "detailHouse")
        scroll_body, _ = self.find(lambda e: e[1].get("x-ref") == "detailBody")
        _, parents = self.find(
            lambda e: "shadow-[0_-6px_18px_rgba(15,23,42,0.12)]" in e[1].get("class", "")
        )
        self.assertIn(detail, parents)
        self.assertNotIn(scroll_body, parents)


if __name__ == "__main__":
    unittest.main()
