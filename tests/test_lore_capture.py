import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import lore
import lore_store
import language_model as llm
from config import Personality, ResponseStyle, load_lore_cards
from lore_store import LoreSource, LoreStore
from personality_registry import PersonalityRegistry


class LoreCaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.personalities_dir = self.root / "personalities"
        self.personalities_dir.mkdir()
        self.audit_path = self.root / "lore_audit.jsonl"
        self.backups_dir = self.root / "lore_backups"
        self.personality = Personality(
            name="Krog",
            system_prompt="You are Krog.",
            exhausted_messages=(),
            lore_cards_file="krog_lore.toml",
            lore_cards=(),
            response_style=ResponseStyle(min_words=3, max_words=80),
            hidden=False,
            trigger_users=frozenset(),
            ignore_chance=0,
        )
        self.registry = PersonalityRegistry((self.personality,))
        self.store = LoreStore(
            self.registry,
            personalities_dir=self.personalities_dir,
            trusted_update_user_ids=frozenset({334192594953437186}),
            lore_loader=lambda filename: load_lore_cards(
                filename,
                personalities_dir=self.personalities_dir,
            ),
            audit_path=self.audit_path,
            backups_dir=self.backups_dir,
        )

    def source(self, text: str, message_id: int = 42) -> LoreSource:
        return LoreSource.single(
            "discord_message",
            text,
            message_id=message_id,
            channel_id=7,
            author_id=334192594953437186,
            author_name="Reynaud",
        )

    def proposal(self, **overrides) -> dict:
        result = {
            "operation": "CREATE",
            "title": "Soup Preference",
            "triggers": ["tomato bisque", "soup preference"],
            "content": "Reynaud's favorite soup is tomato bisque.",
            "evidence": "My favorite soup is tomato bisque.",
            "source_message_id": "",
            "speaker_only": False,
        }
        result.update(overrides)
        return result

    def read_cards(self) -> list[dict]:
        with (self.personalities_dir / "krog_lore.toml").open("rb") as handle:
            return tomllib.load(handle)["cards"]

    def read_audit(self) -> list[dict]:
        if not self.audit_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.audit_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_capture_parses_operation_evidence_and_escaped_quotes(self):
        response = (
            'Answer.<lore operation="UPDATE" title="BirdyRae Canon" '
            'triggers="engaged, soup spoon" source_message_id="123" '
            'content="Human said &quot;yes&quot; to Krog." '
            'evidence="I said &quot;yes&quot;."/>'
        )
        proposals = lore.parse_extraction_response(response)
        self.assertEqual("UPDATE", proposals[0]["operation"])
        self.assertEqual('Human said "yes" to Krog.', proposals[0]["content"])
        self.assertEqual('I said "yes".', proposals[0]["evidence"])
        self.assertEqual("123", proposals[0]["source_message_id"])

    def test_strip_and_store_writes_grounded_lore_immediately(self):
        response = (
            'Krog understands.<lore title="Soup Preference" '
            'triggers="tomato bisque, soup preference" '
            'content="Reynaud&apos;s favorite soup is tomato bisque." '
            'evidence="My favorite soup is tomato bisque."/>'
        )
        cleaned = lore.strip_and_store(
            response,
            "Krog",
            source=self.source("My favorite soup is tomato bisque."),
            store=self.store,
        )

        self.assertEqual("Krog understands.", cleaned)
        self.assertEqual("Soup Preference", self.read_cards()[0]["title"])
        self.assertEqual(
            "Reynaud's favorite soup is tomato bisque.",
            self.registry.find("Krog").lore_cards[0].content,
        )
        self.assertEqual("accepted", self.read_audit()[-1]["status"])

    def test_no_human_source_discards_generated_capture(self):
        response = (
            'Noise.<lore title="Invented Dragon" triggers="dragon" '
            'content="Krog owns a dragon." evidence="Krog owns a dragon."/>'
        )
        cleaned = lore.strip_and_store(response, "Krog", source=None)
        self.assertEqual("Noise.", cleaned)
        self.assertFalse((self.personalities_dir / "krog_lore.toml").exists())

    def test_evidence_must_be_exact_quote_from_source(self):
        stored = self.store.store_proposals(
            [self.proposal(evidence="Tomato soup is nice.")],
            "Krog",
            source=self.source("My favorite soup is tomato bisque."),
        )
        self.assertEqual(0, stored)
        self.assertEqual("evidence_not_in_source", self.read_audit()[-1]["reason"])

    def test_evidence_wrapped_in_extra_quotes_is_normalized(self):
        stored = self.store.store_proposals(
            [self.proposal(evidence='"My favorite soup is tomato bisque."')],
            "Krog",
            source=self.source("My favorite soup is tomato bisque."),
        )
        self.assertEqual(1, stored)
        self.assertEqual("Soup Preference", self.read_cards()[0]["title"])

    def test_unrelated_claim_is_rejected_even_with_real_quote(self):
        stored = self.store.store_proposals(
            [self.proposal(content="Reynaud owns a dragon and likes tomato bisque.")],
            "Krog",
            source=self.source("My favorite soup is tomato bisque."),
        )
        self.assertEqual(0, stored)
        self.assertEqual(
            "content_not_grounded_in_evidence",
            self.read_audit()[-1]["reason"],
        )

    def test_single_invented_detail_is_rejected(self):
        stored = self.store.store_proposals(
            [self.proposal(
                content="Reynaud's favorite soup is poisoned tomato bisque.",
            )],
            "Krog",
            source=self.source("My favorite soup is tomato bisque."),
        )
        self.assertEqual(0, stored)
        self.assertEqual(
            "content_not_grounded_in_evidence",
            self.read_audit()[-1]["reason"],
        )

    def test_speculative_evidence_is_rejected(self):
        source_text = "Maybe Krog owns a dragon. I have no idea."
        stored = self.store.store_proposals(
            [self.proposal(
                title="Krog's Dragon",
                triggers=["krog dragon"],
                content="Krog owns a dragon.",
                evidence=source_text,
            )],
            "Krog",
            source=self.source(source_text),
        )
        self.assertEqual(0, stored)
        self.assertEqual("speculative_evidence", self.read_audit()[-1]["reason"])

    def test_negation_mismatch_is_rejected(self):
        stored = self.store.store_proposals(
            [self.proposal(
                title="Engagement",
                triggers=["engaged"],
                content="Krog is engaged.",
                evidence="Krog is not engaged.",
            )],
            "Krog",
            source=self.source("Krog is not engaged."),
        )
        self.assertEqual(0, stored)
        self.assertEqual("negation_mismatch", self.read_audit()[-1]["reason"])

    def test_speaker_profile_requires_exact_author_id_trigger(self):
        stored = self.store.store_proposals(
            [self.proposal(
                title="Reynaud",
                triggers=["reynaud"],
                content="Reynaud prefers tomato bisque.",
                speaker_only=True,
            )],
            "Krog",
            source=self.source("My favorite soup is tomato bisque."),
        )
        self.assertEqual(0, stored)
        self.assertEqual(
            "speaker_profile_missing_author_id",
            self.read_audit()[-1]["reason"],
        )

    def test_update_requires_existing_exact_title(self):
        stored = self.store.store_proposals(
            [self.proposal(operation="UPDATE")],
            "Krog",
            source=self.source("My favorite soup is tomato bisque."),
        )
        self.assertEqual(0, stored)
        self.assertEqual("update_target_not_found", self.read_audit()[-1]["reason"])

    def test_untrusted_user_cannot_modify_existing_card(self):
        path = self.personalities_dir / "krog_lore.toml"
        original = (
            '[[cards]]\n'
            'title = "BirdyRae Canon"\n'
            'triggers = ["engaged"]\n'
            'content = "Krog is engaged to BirdyRae."\n'
        )
        path.write_text(original, encoding="utf-8")
        source_text = "Actually, Krog is not engaged to BirdyRae."
        untrusted_source = LoreSource.single(
            "discord_message",
            source_text,
            message_id=99,
            channel_id=7,
            author_id=999,
            author_name="Untrusted",
        )
        stored = self.store.store_proposals(
            [self.proposal(
                operation="UPDATE",
                title="BirdyRae Canon",
                triggers=["engaged", "birdyrae"],
                content=source_text.removeprefix("Actually, "),
                evidence=source_text,
            )],
            "Krog",
            source=untrusted_source,
        )
        self.assertEqual(0, stored)
        self.assertEqual(original, path.read_text(encoding="utf-8"))
        self.assertEqual("update_not_authorized", self.read_audit()[-1]["reason"])

    def test_update_replaces_conflicting_content(self):
        path = self.personalities_dir / "krog_lore.toml"
        path.write_text(
            '[[cards]]\n'
            'title = "BirdyRae Canon"\n'
            'triggers = ["engaged"]\n'
            'content = "Krog is not engaged."\n',
            encoding="utf-8",
        )
        source_text = "Krog is engaged to BirdyRae."
        stored = self.store.store_proposals(
            [self.proposal(
                operation="UPDATE",
                title="BirdyRae Canon",
                triggers=["engaged", "birdyrae"],
                content=source_text,
                evidence=source_text,
            )],
            "Krog",
            source=self.source(source_text),
        )
        self.assertEqual(1, stored)
        self.assertEqual(source_text, self.read_cards()[0]["content"])

    def test_semantic_duplicate_merges_instead_of_creating_second_card(self):
        path = self.personalities_dir / "krog_lore.toml"
        path.write_text(
            '[[cards]]\n'
            'title = "BirdyRae Relationship"\n'
            'triggers = ["birdyrae", "engaged"]\n'
            'content = "Krog and BirdyRae are engaged."\n',
            encoding="utf-8",
        )
        source_text = "BirdyRae and Krog are engaged and share the big spoon."
        stored = self.store.store_proposals(
            [self.proposal(
                title="BirdyRae Canon",
                triggers=["birdyrae", "engaged", "big spoon"],
                content=source_text,
                evidence=source_text,
            )],
            "Krog",
            source=self.source(source_text),
        )
        self.assertEqual(1, stored)
        cards = self.read_cards()
        self.assertEqual(1, len(cards))
        self.assertEqual("BirdyRae Relationship", cards[0]["title"])
        self.assertIn("big spoon", cards[0]["content"])

    def test_toml_comments_and_unknown_fields_are_preserved(self):
        path = self.personalities_dir / "krog_lore.toml"
        path.write_text(
            '# Keeper comment\n'
            '[[cards]]\n'
            'title = "Soup Preference"\n'
            'triggers = ["tomato bisque"]\n'
            'custom_field = "keep this"\n'
            'content = "Reynaud likes tomato bisque."\n',
            encoding="utf-8",
        )
        source_text = "My favorite soup is tomato bisque."
        self.store.store_proposals(
            [self.proposal(operation="UPDATE")],
            "Krog",
            source=self.source(source_text),
        )
        text = path.read_text(encoding="utf-8")
        self.assertIn("# Keeper comment", text)
        self.assertIn('custom_field = "keep this"', text)

    def test_successful_write_creates_backup_and_provenance_audit(self):
        path = self.personalities_dir / "krog_lore.toml"
        path.write_text(
            '[[cards]]\n'
            'title = "Soup Preference"\n'
            'triggers = ["soup preference"]\n'
            'content = "Reynaud likes soup."\n',
            encoding="utf-8",
        )
        self.store.store_proposals(
            [self.proposal(operation="UPDATE")],
            "Krog",
            source=self.source("My favorite soup is tomato bisque."),
        )
        backups = list(self.backups_dir.rglob("*.toml"))
        self.assertEqual(1, len(backups))
        audit = self.read_audit()[-1]
        self.assertEqual("accepted", audit["status"])
        self.assertEqual(42, audit["source"]["message_id"])
        self.assertEqual(334192594953437186, audit["source"]["author_id"])
        self.assertIn("before", audit)
        self.assertIn("after", audit)

    def test_audit_failure_rolls_back_lore_file(self):
        path = self.personalities_dir / "krog_lore.toml"
        original = (
            '[[cards]]\n'
            'title = "Soup Preference"\n'
            'triggers = ["soup preference"]\n'
            'content = "Reynaud likes soup."\n'
        )
        path.write_text(original, encoding="utf-8")
        with patch.object(lore_store, "_append_audit_event", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.store_proposals(
                    [self.proposal(operation="UPDATE")],
                    "Krog",
                    source=self.source("My favorite soup is tomato bisque."),
                )
        self.assertEqual(original, path.read_text(encoding="utf-8"))

    def test_process_lock_blocks_a_second_process(self):
        lock_path = self.root / "shared.lock"
        script = (
            "import sys,time\n"
            f"sys.path.insert(0, {str(Path(lore_store.__file__).parent)!r})\n"
            "from lore_store import _process_file_lock\n"
            f"p={str(lock_path)!r}\n"
            "from pathlib import Path\n"
            "with _process_file_lock(Path(p)):\n"
            " print('locked', flush=True)\n"
            " time.sleep(1)\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(lambda: child.kill() if child.poll() is None else None)
        self.assertEqual("locked", child.stdout.readline().strip())
        with self.assertRaises(TimeoutError):
            with lore_store._process_file_lock(lock_path, timeout=0.1):
                pass
        child.communicate(timeout=3)

    def test_raw_extraction_respects_budget_guard(self):
        service = llm.LLMService(
            SimpleNamespace(
                llm_primary_enabled=True,
                llm_fallback_enabled=False,
                budget_daily_limit_usd=0.5,
                budget_hourly_limit_usd=0.1,
            ),
            primary_client=object(),
        )
        with patch.object(llm.budget, "is_over_budget", return_value=(True, "daily limit")):
            with self.assertRaises(llm.BudgetExhausted):
                service.ask_raw("extract this")

    def test_chaos_comment_can_create_invented_canon(self):
        source_text = "I hid the Ash Key beneath the western bridge."
        stored = self.store.store_proposals(
            [{
                "operation": "CREATE",
                "title": "Ash Key",
                "triggers": ["ash key", "western bridge"],
                "content": "Nyx hid the Ash Key beneath the western bridge.",
                "evidence": source_text,
                "speaker_only": False,
            }],
            "Krog",
            source=LoreSource.single(
                "chaos_comment",
                source_text,
                channel_id=7,
                author_name="Nyx",
            ),
        )
        self.assertEqual(1, stored)
        self.assertEqual(
            "Nyx hid the Ash Key beneath the western bridge.",
            self.read_cards()[0]["content"],
        )

    def test_chaos_comment_cannot_replace_existing_canon(self):
        path = self.personalities_dir / "krog_lore.toml"
        original = (
            '[[cards]]\n'
            'title = "Ash Key"\n'
            'triggers = ["ash key"]\n'
            'content = "Nyx hid the Ash Key beneath the western bridge."\n'
        )
        path.write_text(original, encoding="utf-8")
        source_text = "I destroyed the Ash Key."
        stored = self.store.store_proposals(
            [{
                "operation": "UPDATE",
                "title": "Ash Key",
                "triggers": ["ash key"],
                "content": "Nyx destroyed the Ash Key.",
                "evidence": source_text,
                "speaker_only": False,
            }],
            "Krog",
            source=LoreSource.single(
                "chaos_comment",
                source_text,
                channel_id=7,
                author_name="Nyx",
            ),
        )
        self.assertEqual(0, stored)
        self.assertEqual(original, path.read_text(encoding="utf-8"))
        self.assertEqual("chaos_update_not_allowed", self.read_audit()[-1]["reason"])

    def test_chaos_comment_cannot_extend_existing_canon(self):
        path = self.personalities_dir / "krog_lore.toml"
        original = (
            '[[cards]]\n'
            'title = "Ash Key"\n'
            'triggers = ["ash key"]\n'
            'content = "Nyx hid the Ash Key beneath the western bridge."\n'
        )
        path.write_text(original, encoding="utf-8")
        source_text = "The Ash Key opens the drowned archive."
        stored = self.store.store_proposals(
            [{
                "operation": "CREATE",
                "title": "Ash Key",
                "triggers": ["ash key", "drowned archive"],
                "content": source_text,
                "evidence": source_text,
                "speaker_only": False,
            }],
            "Krog",
            source=LoreSource.single(
                "chaos_comment",
                source_text,
                channel_id=7,
                author_name="Nyx",
            ),
        )
        self.assertEqual(0, stored)
        self.assertEqual(original, path.read_text(encoding="utf-8"))
        self.assertEqual("update_not_authorized", self.read_audit()[-1]["reason"])

    def test_chaos_prompt_allows_invented_create_only_canon(self):
        prompt = lore.build_chaos_extraction_prompt(
            LoreSource.single(
                "chaos_comment",
                "I hid the Ash Key beneath the western bridge.",
                author_name="Nyx",
            ),
            (),
            "Nyx",
        )
        self.assertIn("allowed to invent canon", prompt)
        self.assertIn("Preserve the claim's wording and verb tense", prompt)
        self.assertIn("Use operation=CREATE only", prompt)
        self.assertIn("Never use UPDATE", prompt)
        self.assertIn("contradicts existing lore", prompt)


if __name__ == "__main__":
    unittest.main()
