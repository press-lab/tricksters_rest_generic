"""Application composition root for Discord and terminal adapters."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from pathlib import Path

from config import BASE_DIR, Settings, load_lore_cards, load_settings
from conversation import ContextBuilder, ContextPolicy, ConversationService
from house_points import HousePointTracker
from house_point_tools import HousePointToolService
from language_model import LLMService
from lore_store import LoreStore
from personality_registry import PersonalityRegistry


@dataclass(frozen=True)
class Application:
    base_dir: Path
    settings: Settings
    personalities: PersonalityRegistry
    llm: LLMService
    lore_store: LoreStore
    house_point_tracker: HousePointTracker | None
    house_point_tools: HousePointToolService | None
    conversations: ConversationService


def create_application(*, base_dir: Path = BASE_DIR) -> Application:
    """Construct production dependencies without import-time side effects."""
    settings = load_settings(base_dir=base_dir)
    personalities_dir = base_dir / "personalities"
    lore_loader = partial(
        load_lore_cards,
        personalities_dir=personalities_dir,
    )
    personalities = PersonalityRegistry(
        settings.personalities,
        default_personality=settings.default_personality,
        lore_loader=lore_loader,
    )
    house_point_tracker = None
    house_point_tools = None
    if settings.house_points_enabled:
        house_point_tracker = HousePointTracker(
            base_dir / settings.house_points_roster_file,
            base_dir / settings.house_points_database_file,
            timezone_name=settings.house_points_timezone,
            rollover_hour=settings.house_points_rollover_hour,
            max_change=settings.house_points_max_change,
            expulsion_threshold=settings.house_points_expulsion_threshold,
        )
        house_point_tools = HousePointToolService(
            house_point_tracker,
            max_change=settings.house_points_max_change,
        )
    llm = LLMService(settings)
    lore_store = LoreStore(
        personalities,
        personalities_dir=personalities_dir,
        trusted_update_user_ids=settings.lore_trusted_update_user_ids,
        lore_loader=lore_loader,
    )
    context_builder = ContextBuilder(
        ContextPolicy.from_settings(settings),
        trusted_update_user_ids=settings.lore_trusted_update_user_ids,
        house_points=house_point_tools,
    )
    conversations = ConversationService(
        llm=llm,
        context_builder=context_builder,
        lore_store=lore_store,
        house_points=house_point_tools,
        budget_exhausted_messages=settings.budget_exhausted_messages,
        error_messages=settings.error_messages,
    )
    return Application(
        base_dir=base_dir,
        settings=settings,
        personalities=personalities,
        llm=llm,
        lore_store=lore_store,
        house_point_tracker=house_point_tracker,
        house_point_tools=house_point_tools,
        conversations=conversations,
    )


def run_discord() -> None:
    """Compose the application and hand it to the Discord adapter."""
    from discord_adapter import create_discord_bot

    application = create_application()
    client = create_discord_bot(application)
    client.run(application.settings.discord_token, log_handler=None)
