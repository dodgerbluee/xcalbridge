import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ThemeTests(unittest.TestCase):
    def test_every_accent_is_offered_accepted_and_coloured(self):
        script = (ROOT / "static/theme.js").read_text()
        accents = re.findall(r"'(\w+)'", re.search(r"accents = \[(.*?)\]", script).group(1))
        page = (ROOT / "templates/settings/appearance.html").read_text()
        offered = re.findall(r'"(\w+)"', re.search(r'for value in \(("indigo".*?)\)', page).group(1))
        self.assertEqual(accents, offered)
        tokens = (ROOT / "static/tokens.css").read_text()
        for accent in accents:
            self.assertRegex(tokens, rf'(?m)^(:root, )?\[data-accent="{accent}"\] {{')
            self.assertIn(f'[data-theme="dark"][data-accent="{accent}"]', tokens)


if __name__ == "__main__":
    unittest.main()
