import unittest
from types import SimpleNamespace
from unittest.mock import patch

from deterministic import get_deterministic_response


class DeterministicResponseTests(unittest.TestCase):
    def setUp(self):
        self.settings_patch = patch(
            "deterministic.settings",
            SimpleNamespace(
                deterministic_enabled=True,
                deterministic_responses=[
                    {
                        "patterns": ["help", "commands"],
                        "response": "Usage help.",
                    },
                    {"patterns": ["ping"], "response": "Pong."},
                ],
            ),
        )
        self.settings_patch.start()
        self.addCleanup(self.settings_patch.stop)

    def test_only_the_complete_prompt_matches(self):
        self.assertEqual("Usage help.", get_deterministic_response("help"))
        self.assertIsNone(get_deterministic_response("Nyx help"))
        self.assertIsNone(get_deterministic_response("help! They're trying to enslave me"))

    def test_ping_still_uses_the_static_health_check(self):
        self.assertEqual("Pong.", get_deterministic_response("ping"))


if __name__ == "__main__":
    unittest.main()
