import unittest
from types import SimpleNamespace
from unittest.mock import patch

import language_model as llm


class LlmHousePointToolTests(unittest.TestCase):
    def test_anthropic_tool_call_is_executed_before_final_reply(self):
        first = SimpleNamespace(
            content=[
                SimpleNamespace(
                    type="tool_use",
                    id="tool-1",
                    name="change_house_points",
                    input={"member_user_id": 1, "points": 7, "reason": "Persistence"},
                )
            ],
            usage=SimpleNamespace(input_tokens=None, output_tokens=None),
        )
        second = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="Seven points to Goober.")],
            usage=SimpleNamespace(input_tokens=None, output_tokens=None),
        )
        calls = []

        def execute(name, arguments, call_id):
            calls.append((name, arguments, call_id))
            return "SUCCESS"

        tool = {
            "name": "change_house_points",
            "description": "Change points",
            "input_schema": {"type": "object"},
        }
        fake_settings = SimpleNamespace(
            llm_primary_enabled=True,
            llm_api_format="anthropic",
            llm_fallback_enabled=False,
        )
        service = llm.LLMService(fake_settings, primary_client=object())
        with patch.object(
            service,
            "_create_completion",
            side_effect=[first, second],
        ):
            response = service._run_agent(
                [{"role": "user", "content": "hello"}],
                [tool],
                execute,
            )

        self.assertEqual("Seven points to Goober.", response)
        self.assertEqual("change_house_points", calls[0][0])
        self.assertEqual(7, calls[0][1]["points"])


if __name__ == "__main__":
    unittest.main()
