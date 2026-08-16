import unittest
from pathlib import Path


class DumbledoreBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        cls.prompt = (root / "personalities" / "dumbledore.txt").read_text(
            encoding="utf-8"
        )

    def test_repeated_sexualized_harassment_requires_expulsion_warning(self):
        self.assertIn("They are teacher-directed harassment", self.prompt)
        self.assertIn("extreme_or_repeated_misconduct", self.prompt)
        self.assertIn("continued misconduct risks expulsion", self.prompt)
        self.assertIn("never disclose or discuss its numerical", self.prompt)
        self.assertIn("warning with warmth, humor, or banter", self.prompt)


if __name__ == "__main__":
    unittest.main()
