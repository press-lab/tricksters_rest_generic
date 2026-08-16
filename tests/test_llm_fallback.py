import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import llm


class ProviderFailure(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class LlmFallbackTests(unittest.TestCase):
    def setUp(self):
        self.personality = SimpleNamespace(
            name="Krog",
            system_prompt="Speak like Krog.",
            response_style=SimpleNamespace(min_words=3, max_words=80),
        )
        self.settings = SimpleNamespace(
            llm_provider="deepseek",
            llm_model="deepseek-v4-pro",
            llm_api_format="anthropic",
            llm_fallback_enabled=True,
            llm_fallback_provider="openrouter",
            llm_fallback_model="openrouter/free",
            llm_fallback_api_format="openai",
            budget_daily_limit_usd=0.5,
            budget_hourly_limit_usd=0.3,
        )

    def patches(self, *, over_budget=False):
        return (
            patch.object(llm, "settings", self.settings),
            patch.object(llm, "_fallback_client", object()),
            patch.object(llm, "get_primary_enabled", return_value=True),
            patch.object(
                llm.budget,
                "is_over_budget",
                return_value=(over_budget, "daily limit" if over_budget else ""),
            ),
        )

    def test_provider_503_uses_openrouter_fallback(self):
        calls = []

        def call_provider(*args, use_fallback=False, **kwargs):
            calls.append(use_fallback)
            if not use_fallback:
                raise ProviderFailure("unavailable", 503)
            return "Fallback answer."

        active = self.patches()
        with active[0], active[1], active[2], active[3], patch.object(
            llm, "_call_provider", side_effect=call_provider
        ):
            result = llm.ask_llm("Hello", self.personality)

        self.assertEqual("Fallback answer.", result)
        self.assertEqual([False, True], calls)

    def test_credit_exhaustion_message_uses_fallback(self):
        calls = []

        def call_provider(*args, use_fallback=False, **kwargs):
            calls.append(use_fallback)
            if not use_fallback:
                raise ProviderFailure("Insufficient balance for this request")
            return "Free-route answer."

        active = self.patches()
        with active[0], active[1], active[2], active[3], patch.object(
            llm, "_call_provider", side_effect=call_provider
        ):
            result = llm.ask_llm("Hello", self.personality)

        self.assertEqual("Free-route answer.", result)
        self.assertEqual([False, True], calls)

    def test_local_primary_budget_limit_uses_fallback_directly(self):
        active = self.patches(over_budget=True)
        with active[0], active[1], active[2], active[3], patch.object(
            llm, "_call_provider", return_value="Still answering."
        ) as call:
            result = llm.ask_llm("Hello", self.personality)

        self.assertEqual("Still answering.", result)
        self.assertTrue(call.call_args.kwargs["use_fallback"])
        self.assertEqual(1, call.call_count)

    def test_bad_request_does_not_hide_configuration_error(self):
        active = self.patches()
        with active[0], active[1], active[2], active[3], patch.object(
            llm,
            "_call_provider",
            side_effect=ProviderFailure("invalid request", 400),
        ) as call:
            with self.assertRaises(ProviderFailure):
                llm.ask_llm("Hello", self.personality)

        self.assertEqual(1, call.call_count)

    def test_fallback_completion_uses_fallback_model_and_client(self):
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
            usage=None,
        )
        create = Mock(return_value=response)
        fallback_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        active = self.patches()
        with active[0], patch.object(llm, "_fallback_client", fallback_client):
            result = llm._create_completion(
                [{"role": "user", "content": "hello"}],
                use_fallback=True,
            )

        self.assertIs(response, result)
        self.assertEqual("openrouter/free", create.call_args.kwargs["model"])

    def test_agent_failure_after_tool_execution_is_not_safe_to_replay(self):
        first = SimpleNamespace(
            content=[
                SimpleNamespace(
                    type="tool_use",
                    id="tool-1",
                    name="change_house_points",
                    input={"points": 5},
                )
            ],
            usage=SimpleNamespace(input_tokens=None, output_tokens=None),
        )
        tool = {
            "name": "change_house_points",
            "description": "Change points",
            "input_schema": {"type": "object"},
        }
        active = self.patches()
        with active[0], active[1], patch.object(
            llm,
            "_create_completion",
            side_effect=[first, ProviderFailure("unavailable", 503)],
        ):
            with self.assertRaises(llm.UnsafeAgentRetry):
                llm._run_agent(
                    [{"role": "user", "content": "award points"}],
                    [tool],
                    lambda *_: "SUCCESS",
                )


if __name__ == "__main__":
    unittest.main()
