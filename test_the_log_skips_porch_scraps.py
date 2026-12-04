"""Everett 2026-12-04: the porch mic's one- and two-word scraps filled the
channel log on 8765. They stay in the live transcript but not in the log."""
import pathlib
import unittest

PAGE = (pathlib.Path(__file__).parent / "dashboard.html").read_text()


class TheLogSkipsPorchScraps(unittest.TestCase):
    def test_porch_lines_under_three_words_stay_out_of_the_log(self):
        self.assertIn("d.source === 'porch' && text.split(/\\s+/).filter(Boolean).length < 3", PAGE)
        self.assertIn("if (!porchScrap) addLog('Everett · Live Audio', text, 'everett');", PAGE)

    def test_the_live_transcript_still_shows_every_line(self):
        start = PAGE.index("async function pollTranscript()")
        body = PAGE[start:PAGE.index("porchScrap", start)]
        self.assertIn("el.textContent = text;", body)


if __name__ == "__main__":
    unittest.main()
