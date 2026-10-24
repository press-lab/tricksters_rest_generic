import calendar
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import budget
import errors
import llm


def ok(text="hi", prompt_tokens=1000, completion_tokens=100, cache_hit=0):
    usage = SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, prompt_cache_hit_tokens=cache_hit)
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=None))], usage=usage)


def backend(label, create, paid, provider="deepseek", model="deepseek-v4-pro", thinking=None):
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return llm.Backend(label=label, provider=provider, api_format="openai", model=model,
                       client=client, paid=paid, thinking=thinking)


PERSONALITY = SimpleNamespace(name="Krog", system_prompt="be krog", response_style=SimpleNamespace(min_words=1, max_words=50))


class FallbackRoutingTests(unittest.TestCase):
    def setUp(self):
        self.primary_create = MagicMock(return_value=ok("paid answer"))
        self.fallback_create = MagicMock(return_value=ok("free answer"))
        self.primary = backend("primary", self.primary_create, paid=True, thinking="disabled")
        self.fallback = backend("fallback", self.fallback_create, paid=False, provider="openrouter", model="x:free")
        self.patches = [
            patch.object(llm, "PRIMARY", self.primary),
            patch.object(llm, "FALLBACK", self.fallback),
            patch.object(llm.budget, "record_spend"),
            patch.object(llm.budget, "log_status"),
        ]
        for p in self.patches:
            p.start()
        self.record_spend = llm.budget.record_spend

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def over_budget(self, over):
        return patch.object(llm.budget, "is_over_budget", return_value=(over, "daily limit $0.50 reached" if over else ""))

    def test_under_budget_uses_paid_model_and_records_spend(self):
        with self.over_budget(False):
            self.assertEqual(llm.ask_llm("yo", PERSONALITY), "paid answer")
        self.fallback_create.assert_not_called()
        self.record_spend.assert_called_once()
        self.assertEqual(self.primary_create.call_args.kwargs["extra_body"], {"thinking": {"type": "disabled"}})

    def test_over_budget_goes_straight_to_free_model(self):
        with self.over_budget(True):
            self.assertEqual(llm.ask_llm("yo", PERSONALITY), "free answer")
        self.primary_create.assert_not_called()
        self.record_spend.assert_not_called()

    def test_paid_model_error_falls_back(self):
        self.primary_create.side_effect = RuntimeError("deepseek down")
        with self.over_budget(False):
            self.assertEqual(llm.ask_llm("yo", PERSONALITY), "free answer")

    def test_both_failing_raises_fallback_error(self):
        self.primary_create.side_effect = RuntimeError("deepseek down")
        self.fallback_create.side_effect = ValueError("openrouter down")
        with self.over_budget(False), self.assertRaises(ValueError):
            llm.ask_llm("yo", PERSONALITY)

    def test_lore_extraction_does_not_spend_free_quota_by_default(self):
        with self.over_budget(True), self.assertRaises(llm.BudgetExhausted):
            llm.ask_llm_raw("extract lore")
        self.fallback_create.assert_not_called()

    def test_trivia_judge_may_use_fallback(self):
        with self.over_budget(True):
            self.assertEqual(llm.ask_llm_raw("judge", allow_fallback=True), "free answer")

    def test_llm_off_stops_everything(self):
        with patch.object(llm, "_primary_enabled", False), self.assertRaises(llm.BudgetExhausted):
            llm.ask_llm("yo", PERSONALITY)
        self.fallback_create.assert_not_called()

    def test_empty_openrouter_response_is_an_error(self):
        self.primary_create.side_effect = RuntimeError("down")
        self.fallback_create.return_value = SimpleNamespace(choices=None, error={"message": "upstream error"})
        with self.over_budget(False), self.assertRaises(llm.EmptyResponse) as ctx:
            llm.ask_llm("yo", PERSONALITY)
        self.assertEqual(errors.classify_llm_error(ctx.exception), "provider")

    def test_status_reports_which_model_is_active(self):
        with self.over_budget(True):
            self.assertIn("now using: fallback (paid model over budget)", llm.llm_status())


class PricingTests(unittest.TestCase):
    PEAK = calendar.timegm((2026, 10, 14, 8, 0, 0))      # Wednesday 08:00 UTC
    OFF_PEAK = calendar.timegm((2026, 10, 14, 12, 0, 0))  # Wednesday 12:00 UTC
    WEEKEND = calendar.timegm((2026, 10, 17, 8, 0, 0))    # Saturday 08:00 UTC

    def test_v4_pro_peak_and_off_peak(self):
        peak = budget.cost_for_usage("deepseek-v4-pro", 1_000_000, 1_000_000, when=self.PEAK)
        self.assertAlmostEqual(peak, 1.32 + 3.96)
        self.assertAlmostEqual(budget.cost_for_usage("deepseek-v4-pro", 1_000_000, 1_000_000, when=self.OFF_PEAK), peak / 2)
        self.assertAlmostEqual(budget.cost_for_usage("deepseek-v4-pro", 1_000_000, 1_000_000, when=self.WEEKEND), peak / 2)

    def test_cache_hits_are_cheaper(self):
        full = budget.cost_for_usage("deepseek-v4-pro", 1_000_000, 0, when=self.PEAK)
        cached = budget.cost_for_usage("deepseek-v4-pro", 1_000_000, 0, cache_hit_tokens=1_000_000, when=self.PEAK)
        self.assertAlmostEqual(full, 1.32)
        self.assertAlmostEqual(cached, 0.044)

    def test_free_models_cost_nothing(self):
        self.assertEqual(budget.cost_for_usage("google/gemma-4-31b-it:free", 10**6, 10**6), 0)
        self.assertEqual(budget.cost_for_usage("openrouter/free", 10**6, 10**6), 0)


class ErrorMessageTests(unittest.TestCase):
    def test_messages_are_plain_language(self):
        for key in ("rate_limit", "timeout", "auth", "connection", "provider", "generic"):
            self.assertIn(key, errors.settings.error_messages)
        self.assertEqual(errors.classify_llm_error(KeyError("x")), "generic")


if __name__ == "__main__":
    unittest.main()


class FreeOnlyTests(unittest.TestCase):
    def test_free_only_never_touches_primary(self):
        import llm
        from unittest import mock
        fake = mock.Mock()
        fake.choices = [mock.Mock(message=mock.Mock(content="hi", tool_calls=None))]
        with mock.patch.object(llm, "PRIMARY") as primary, mock.patch.object(llm, "FALLBACK") as fb:
            fb.complete.return_value = fake
            resp, backend = llm._call([{"role": "user", "content": "x"}], free_only=True)
            primary.complete.assert_not_called()
            self.assertIs(backend, fb)

    def test_free_only_without_fallback_raises(self):
        import llm
        from unittest import mock
        with mock.patch.object(llm, "FALLBACK", None):
            with self.assertRaises(llm.BudgetExhausted):
                llm._call([{"role": "user", "content": "x"}], free_only=True)
