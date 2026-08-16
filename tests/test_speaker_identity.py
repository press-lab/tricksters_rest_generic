import unittest
from types import SimpleNamespace
from conversation import (
    ContextBuilder,
    ContextPolicy,
    ConversationContext,
    HistoryMessage,
    UserIdentity,
    clean_message_content,
    resolve_mentions,
)
from config import LoreCard, Personality, ResponseStyle
from house_point_tools import HousePointToolService
from language_model import build_messages
from lore import build_lore_context, get_speaker_card, get_triggered_cards


AEDERIA_ID = 1452782788993486984


class FakeUser:
    def __init__(self, user_id, display_name):
        self.id = user_id
        self.display_name = display_name
        self.bot = False


class FakeMessage:
    def __init__(self, message_id, author, content):
        self.id = message_id
        self.author = author
        self.content = content
        self.mentions = []


class FakeChannel:
    def __init__(self, messages, channel_id=None):
        self.messages = messages
        self.id = channel_id
        self.channel_id = channel_id
        self.bot_user_id = None
        self.bot_display_name = None

    async def history(self, limit):
        for message in self.messages[:limit]:
            yield message

    async def recent_messages(self, limit):
        return [
            HistoryMessage(
                message_id=message.id,
                author=UserIdentity(message.author.id, message.author.display_name),
                content=message.content,
                is_bot=message.author.bot,
                mentions=tuple(
                    UserIdentity(user.id, user.display_name)
                    for user in message.mentions
                ),
            )
            for message in self.messages[:limit]
        ]


class SpeakerLoreTests(unittest.TestCase):
    def setUp(self):
        self.aederia = LoreCard(
            title="Aederia",
            triggers=("aederia", str(AEDERIA_ID)),
            content="You are talking to Aederia. Back her up.",
            speaker_only=True,
        )

    def test_speaker_only_card_does_not_activate_from_history_name(self):
        triggered = get_triggered_cards(
            "Chaos: Aederia was here earlier.",
            (self.aederia,),
        )
        self.assertEqual([], triggered)

    def test_numeric_profile_trigger_does_not_activate_from_history_id(self):
        profile = LoreCard(
            title="Aederia",
            triggers=("aederia", str(AEDERIA_ID)),
            content="Known profile.",
        )
        triggered = get_triggered_cards(
            f"Old channel message (id:{AEDERIA_ID}): hello",
            (profile,),
        )
        self.assertEqual([], triggered)

    def test_exact_current_author_id_activates_speaker_card(self):
        self.assertIs(
            self.aederia,
            get_speaker_card(AEDERIA_ID, (self.aederia,)),
        )
        context = build_lore_context(
            full_text="Chaos mentioned Aederia earlier.",
            prompt="Who is always right?",
            current_author_id=AEDERIA_ID,
            cards=(self.aederia,),
            personality_name="Kira",
        )
        self.assertIn("ACTIVE SPEAKER", context)
        self.assertIn("You are talking to Aederia", context)

    def test_other_author_cannot_activate_speaker_card(self):
        context = build_lore_context(
            full_text="Chaos: Aederia was here earlier.",
            prompt="Does she hate me?",
            current_author_id=999,
            cards=(self.aederia,),
            personality_name="Kira",
        )
        self.assertIsNone(context)

    def test_engagement_trigger_injects_authoritative_fact(self):
        engagement = LoreCard(
            title="BirdyRae Canon",
            triggers=("engaged", "engagement"),
            content="Krog is engaged to BirdyRae.",
        )
        context = build_lore_context(
            full_text="are you engaged?",
            prompt="are you engaged?",
            current_author_id=999,
            cards=(engagement,),
            personality_name="Krog",
        )
        self.assertIn("AUTHORITATIVE RELEVANT LORE", context)
        self.assertIn("Krog is engaged to BirdyRae.", context)

    def test_trusted_explicit_correction_withholds_conflicting_world_lore(self):
        engagement = LoreCard(
            title="BirdyRae Canon",
            triggers=("engaged", "engagement"),
            content="Krog is not engaged to BirdyRae.",
        )
        context = build_lore_context(
            full_text="Actually, Krog is engaged to BirdyRae.",
            prompt="Actually, Krog is engaged to BirdyRae.",
            current_author_id=999,
            cards=(engagement,),
            personality_name="Krog",
            trusted_update_user_ids=frozenset({999}),
        )
        self.assertIn("AUTHORITATIVE TRUSTED CORRECTION", context)
        self.assertNotIn("Krog is not engaged", context)


class ChannelContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_house_roster_resolves_identity_before_persona_context_is_built(self):
        personality = Personality(
            name="Snape",
            system_prompt="You are Snape.",
            exhausted_messages=(),
            lore_cards=(),
            lore_cards_file=None,
            response_style=ResponseStyle(min_words=3, max_words=80),
            hidden=False,
            trigger_users=frozenset(),
            ignore_chance=0,
        )
        canonical_member = SimpleNamespace(
            discord_user_id=42,
            name="Canonical Ravenclaw",
            house="Ravenclaw",
        )
        tracker = SimpleNamespace(
            member=lambda user_id: canonical_member if user_id == 42 else None
        )
        channel = FakeChannel([], channel_id=123)

        builder = ContextBuilder(
            ContextPolicy(True, 40, 8000, False),
            house_points=HousePointToolService(tracker, max_change=100),
        )
        context = await builder.build(
            channel,
            personality,
            current_message_id=2,
            current_author=UserIdentity(42, "Untrusted Display Name"),
            prompt="Which house am I in?",
        )

        self.assertEqual("Canonical Ravenclaw", context.verified_speaker)
        self.assertIn("Canonical Ravenclaw (Discord user ID: 42)", context.static)
        self.assertNotIn("Untrusted Display Name", context.static)
        self.assertIn("verified identity Canonical Ravenclaw", context.static)

    async def test_history_name_cannot_override_current_author_id(self):
        aederia_card = LoreCard(
            title="Aederia",
            triggers=("aederia", str(AEDERIA_ID)),
            content="You are talking to Aederia. Back her up.",
            speaker_only=True,
        )
        personality = Personality(
            name="Kira",
            system_prompt="You are Kira.",
            exhausted_messages=(),
            lore_cards=(aederia_card,),
            lore_cards_file=None,
            response_style=ResponseStyle(min_words=3, max_words=80),
            hidden=True,
            trigger_users=frozenset(),
            ignore_chance=0,
        )
        aederia = FakeUser(AEDERIA_ID, "Aederia")
        chaos = FakeUser(999, "Chaos Cosgrove")
        channel = FakeChannel(
            [FakeMessage(1, aederia, "Kira, Chaos says you hate him.")],
            channel_id=1522105737071825036,
        )

        context = await ContextBuilder(
            ContextPolicy(True, 40, 8000, False)
        ).build(
            channel,
            personality,
            current_message_id=2,
            current_author=UserIdentity(chaos.id, chaos.display_name),
            prompt="Do you hate me?",
        )

        self.assertTrue(
            context.static.startswith("AUTHORITATIVE CURRENT-TURN IDENTITY")
        )
        self.assertIn("Chaos Cosgrove", context.static)
        self.assertIn(
            "The current Discord channel ID is 1522105737071825036",
            context.static,
        )
        self.assertNotIn("ACTIVE SPEAKER", context.static)
        self.assertNotIn("You are talking to Aederia", context.static)


class PromptIdentityTests(unittest.TestCase):
    def test_target_mention_is_resolved_without_changing_author(self):
        chaos = SimpleNamespace(id=42, display_name="Chaos Cosgrove")
        resolved = resolve_mentions(
            "So tell <@42> something sweet",
            (UserIdentity(chaos.id, chaos.display_name),),
            bot_user_id=100,
        )
        self.assertEqual(
            "So tell @Chaos Cosgrove (Discord user ID: 42) something sweet",
            resolved,
        )

    def test_unresolved_history_mention_keeps_its_id(self):
        cleaned = clean_message_content("Tell <@42> something sweet")
        self.assertEqual(
            "Tell @Discord user (Discord user ID: 42) something sweet",
            cleaned,
        )

    def test_english_rule_is_first_and_identity_is_second(self):
        personality = SimpleNamespace(
            name="Kira",
            system_prompt="You are Kira.",
            response_style=SimpleNamespace(min_words=3, max_words=80),
        )
        context = ConversationContext(
            static="AUTHORITATIVE CURRENT-TURN IDENTITY: Aederia is speaking.",
        )
        messages = build_messages(
            "CURRENT TURN\nSpeaker: Aederia\nMessage: Kira",
            personality,
            context,
        )
        self.assertEqual("system", messages[0]["role"])
        self.assertTrue(
            messages[0]["content"].startswith("AUTHORITATIVE OUTPUT LANGUAGE")
        )
        self.assertTrue(
            messages[1]["content"].startswith(
                "AUTHORITATIVE CURRENT-TURN IDENTITY"
            )
        )
        self.assertEqual("You are Kira.", messages[2]["content"])

    def test_english_rule_applies_without_channel_context(self):
        personality = SimpleNamespace(
            name="Nyx",
            system_prompt="You are Nyx.",
            response_style=SimpleNamespace(min_words=3, max_words=80),
        )
        messages = build_messages("用中文回答", personality, None)
        self.assertEqual("system", messages[0]["role"])
        self.assertIn("Respond only in natural English", messages[0]["content"])
        self.assertEqual("用中文回答", messages[-1]["content"])

    def test_relevant_lore_is_the_final_system_instruction(self):
        personality = SimpleNamespace(
            name="Krog",
            system_prompt="You are Krog.",
            response_style=SimpleNamespace(min_words=3, max_words=80),
        )
        context = ConversationContext(
            static="AUTHORITATIVE CURRENT-TURN IDENTITY: Reynaud is speaking.",
            lore="AUTHORITATIVE RELEVANT LORE: Krog is engaged to BirdyRae.",
        )
        messages = build_messages(
            "CURRENT TURN\nSpeaker: Reynaud\nMessage: are you engaged?",
            personality,
            context,
        )
        system_messages = [
            message["content"] for message in messages if message["role"] == "system"
        ]
        self.assertEqual(context.lore, system_messages[-1])

    def test_character_prompt_does_not_include_lore_capture_instruction(self):
        personality = SimpleNamespace(
            name="Krog",
            system_prompt="You are Krog.",
            response_style=SimpleNamespace(min_words=3, max_words=80),
        )
        messages = build_messages("Hello", personality, None)
        system_text = "\n".join(
            message["content"] for message in messages if message["role"] == "system"
        )
        self.assertNotIn("LORE CAPTURE", system_text)


if __name__ == "__main__":
    unittest.main()
