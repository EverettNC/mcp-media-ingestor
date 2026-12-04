"""Everett 2026-12-04: the chat boxes on 8765 kept growing down the page and
took over the screen. Each one must be a fixed box that scrolls inside itself."""
import pathlib
import re
import unittest

PAGE = (pathlib.Path(__file__).parent / "dashboard.html").read_text()


def rule(selector_pattern):
    m = re.search(selector_pattern + r"\s*\{([^}]*)\}", PAGE)
    return m.group(1) if m else ""


class TheChatBoxesScroll(unittest.TestCase):
    def test_every_seat_box_stops_growing_and_scrolls(self):
        body = rule(r"\.claude-inbox, \.duey-inbox, \.brockston-inbox, \.opus5-inbox")
        self.assertIn("max-height", body)
        self.assertIn("overflow-y: auto", body)

    def test_every_seat_box_on_the_page_uses_a_capped_class(self):
        for seat in ("duey", "brockston", "claude", "opus5", "fable5", "opus55"):
            m = re.search(r'class="(\w+-inbox)" id="%s-inbox-display"' % seat, PAGE)
            self.assertIsNotNone(m, seat)
            self.assertIn(m.group(1), ("claude-inbox", "duey-inbox", "brockston-inbox", "opus5-inbox"))

    def test_the_transcript_and_ide_output_stop_growing(self):
        self.assertIn("max-height", rule(r"#transcript-text"))
        self.assertIn("max-height", rule(r"\.ide-output"))

    def test_the_channel_log_is_still_a_fixed_box(self):
        body = rule(r"#message-log")
        self.assertIn("height: 240px", body)
        self.assertIn("overflow-y: auto", body)

    def test_a_repeat_of_the_same_message_does_not_move_the_box(self):
        self.assertIn("if (box.textContent === shown) return;", PAGE)


if __name__ == "__main__":
    unittest.main()
