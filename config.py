import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "bot_config.toml"
PERSONALITIES_DIR = BASE_DIR / "personalities"


PROVIDER_DEFAULTS = {
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-v4-flash",
        "key_env": "DEEPSEEK_API_KEY",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "model": "openrouter/free",
        "key_env": "OPENROUTER_API_KEY",
    },
}


@dataclass(frozen=True)
class LoreCard:
    title: str
    triggers: tuple[str, ...]
    content: str
    # Speaker-only cards contain behavior that is safe only when this user is
    # the exact author of the current message.
    speaker_only: bool = False


@dataclass(frozen=True)
class ChaosChannel:
    channel_id: int
    min_minutes: float
    max_minutes: float


@dataclass(frozen=True)
class ResponseStyle:
    min_words: int
    max_words: int


@dataclass(frozen=True)
class Personality:
    name: str
    system_prompt: str
    exhausted_messages: tuple[str, ...]
    lore_cards: tuple[LoreCard, ...]
    lore_cards_file: str | None
    response_style: ResponseStyle
    # Hidden: parses and responds but not listed in no-name prompt or slash commands
    hidden: bool
    # If non-empty, only these users (by Discord ID or display name) can trigger this personality
    trigger_users: frozenset[str]
    # 1-in-N chance of ignoring a call (0 = never ignore)
    ignore_chance: int
    # Additional configured names that route to this same personality.
    aliases: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Settings:
    discord_token: str
    discord_guild_id: int
    allowed_channel_ids: frozenset[int]
    message_content_intent: bool
    # LLM
    llm_primary_enabled: bool
    llm_provider: str
    llm_api_key: str
    llm_api_format: str
    llm_base_url: str
    llm_model: str
    llm_timeout_seconds: float
    llm_fallback_enabled: bool
    llm_fallback_provider: str
    llm_fallback_api_key: str | None
    llm_fallback_api_format: str
    llm_fallback_base_url: str
    llm_fallback_model: str
    llm_fallback_timeout_seconds: float
    # Spend limits
    budget_daily_limit_usd: float
    budget_hourly_limit_usd: float
    budget_exhausted_messages: list[str]
    # Personalities
    personalities: tuple[Personality, ...]
    default_personality: str | None
    # Response style (global defaults; overridden per personality)
    response_style_min_words: int
    response_style_max_words: int
    # Misc
    respond_to_mentions: bool
    deterministic_enabled: bool
    deterministic_responses: list[dict]
    error_messages: dict[str, str]
    context_enabled: bool
    context_max_messages: int
    context_focus_messages: int
    context_max_characters: int
    context_include_bot_messages: bool
    chaos_chamber_channels: tuple[ChaosChannel, ...]
    lore_trusted_update_user_ids: frozenset[int]
    # House points
    house_points_enabled: bool
    house_points_roster_file: str
    house_points_database_file: str
    house_points_announcement_channel_id: int | None
    house_points_timezone: str
    house_points_rollover_hour: int
    house_points_max_change: int
    house_points_expulsion_threshold: int


def required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def optional_int(name: str) -> int | None:
    value = os.getenv(name)
    if not value:
        return None
    return int(value)


def load_settings(
    *,
    base_dir: Path = BASE_DIR,
    env_file: Path | None = None,
) -> Settings:
    """Load runtime configuration when called by an application entrypoint."""
    load_dotenv(env_file or base_dir / ".env")
    personalities_dir = base_dir / "personalities"
    config = load_bot_config(base_dir / "bot_config.toml")
    llm_config = config.get("llm", {})
    fallback_config = llm_config.get("fallback", {})
    response_style_config = config.get("response_style", {})
    discord_config = config.get("discord", {})
    deterministic_config = config.get("deterministic", {})
    error_config = config.get("errors", {})
    context_config = config.get("context", {})
    chaos_config = config.get("chaos_chamber", {})
    personality_config = config.get("personality", {})
    lore_config = config.get("lore", {})
    house_points_config = config.get("house_points", {})

    provider = llm_config.get("provider", "deepseek").lower()
    if provider not in PROVIDER_DEFAULTS:
        choices = ", ".join(PROVIDER_DEFAULTS)
        raise RuntimeError(f"bot_config.toml llm.provider must be one of: {choices}")

    defaults = PROVIDER_DEFAULTS[provider]
    api_format = str(llm_config.get("api_format", "openai")).lower()
    if api_format not in {"openai", "anthropic"}:
        raise RuntimeError("bot_config.toml llm.api_format must be openai or anthropic")

    api_key = os.getenv(defaults["key_env"]) or os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError(f"Missing {defaults['key_env']} or OPENAI_API_KEY")

    fallback_enabled = bool(fallback_config.get("enabled", False))
    fallback_provider = str(fallback_config.get("provider", "openrouter")).lower()
    if fallback_provider not in PROVIDER_DEFAULTS:
        choices = ", ".join(PROVIDER_DEFAULTS)
        raise RuntimeError(f"bot_config.toml llm.fallback.provider must be one of: {choices}")
    fallback_defaults = PROVIDER_DEFAULTS[fallback_provider]
    fallback_api_format = str(fallback_config.get("api_format", "openai")).lower()
    if fallback_api_format not in {"openai", "anthropic"}:
        raise RuntimeError("bot_config.toml llm.fallback.api_format must be openai or anthropic")
    fallback_key_env = str(
        fallback_config.get("key_env", fallback_defaults["key_env"])
    ).strip()
    fallback_api_key = os.getenv(fallback_key_env) if fallback_key_env else None
    if fallback_enabled and not fallback_api_key:
        raise RuntimeError(f"Missing fallback provider environment variable: {fallback_key_env}")

    budget_config = config.get("budget", {})

    global_lore_file = str(lore_config.get("global_lore_cards_file", "")).strip() or None
    global_lore_cards = (
        load_lore_cards(global_lore_file, personalities_dir=personalities_dir)
        if global_lore_file
        else ()
    )

    return Settings(
        discord_token=required("DISCORD_TOKEN"),
        discord_guild_id=int(required("DISCORD_GUILD_ID")),
        allowed_channel_ids=frozenset(int(cid) for cid in discord_config.get("allowed_channel_ids", [])),
        message_content_intent=bool(discord_config.get("message_content_intent", False)),
        llm_primary_enabled=bool(llm_config.get("primary_enabled", True)),
        llm_provider=provider,
        llm_api_key=api_key,
        llm_api_format=api_format,
        llm_base_url=llm_config.get(
            "base_url",
            f"{defaults['base_url']}/anthropic" if api_format == "anthropic" else defaults["base_url"],
        ),
        llm_model=llm_config.get("model", defaults["model"]),
        llm_timeout_seconds=float(llm_config.get("timeout_seconds", 45)),
        llm_fallback_enabled=fallback_enabled,
        llm_fallback_provider=fallback_provider,
        llm_fallback_api_key=fallback_api_key,
        llm_fallback_api_format=fallback_api_format,
        llm_fallback_base_url=fallback_config.get(
            "base_url",
            (
                f"{fallback_defaults['base_url']}/anthropic"
                if fallback_api_format == "anthropic"
                else fallback_defaults["base_url"]
            ),
        ),
        llm_fallback_model=fallback_config.get("model", fallback_defaults["model"]),
        llm_fallback_timeout_seconds=float(
            fallback_config.get("timeout_seconds", llm_config.get("timeout_seconds", 45))
        ),
        budget_daily_limit_usd=float(budget_config.get("daily_limit_usd", 0.50)),
        budget_hourly_limit_usd=float(budget_config.get("hourly_limit_usd", 0.10)),
        budget_exhausted_messages=budget_config.get("exhausted_messages", [
            "Out finding soup. Try later.",
            "The well is dry. Try again later.",
            "Spent. Not taking questions until the hour turns.",
            "Spirit coins depleted.",
            "The ether is tapped. Come back later.",
        ]),
        personalities=load_personalities(
            personality_config,
            response_style_config,
            global_lore_cards,
            personalities_dir=personalities_dir,
        ),
        default_personality=personality_config.get("default", "") or None,
        response_style_min_words=int(response_style_config.get("min_words", 15)),
        response_style_max_words=int(response_style_config.get("max_words", 120)),
        respond_to_mentions=bool(discord_config.get("respond_to_mentions", True)),
        deterministic_enabled=bool(deterministic_config.get("enabled", True)),
        deterministic_responses=deterministic_config.get("responses", []),
        error_messages=load_error_messages(error_config),
        context_enabled=bool(context_config.get("enabled", True)),
        context_max_messages=int(context_config.get("max_messages", 40)),
        context_focus_messages=int(context_config.get("focus_messages", 10)),
        context_max_characters=int(context_config.get("max_characters", 8000)),
        context_include_bot_messages=bool(context_config.get("include_bot_messages", False)),
        chaos_chamber_channels=load_chaos_channels(chaos_config),
        lore_trusted_update_user_ids=frozenset(
            int(user_id)
            for user_id in lore_config.get("trusted_update_user_ids", [])
            if str(user_id).strip()
        ),
        house_points_enabled=bool(house_points_config.get("enabled", True)),
        house_points_roster_file=str(house_points_config.get("roster_file", "house_roster.toml")),
        house_points_database_file=str(house_points_config.get("database_file", "house_points.sqlite3")),
        house_points_announcement_channel_id=(
            int(house_points_config["announcement_channel_id"])
            if int(house_points_config.get("announcement_channel_id", 0)) > 0
            else None
        ),
        house_points_timezone=str(house_points_config.get("timezone", "America/Los_Angeles")),
        house_points_rollover_hour=int(house_points_config.get("rollover_hour", 8)),
        house_points_max_change=int(house_points_config.get("max_change", 100)),
        house_points_expulsion_threshold=int(
            house_points_config.get("expulsion_threshold", 500)
        ),
    )


def load_personalities(
    personality_config: dict,
    response_style_config: dict,
    global_lore_cards: tuple[LoreCard, ...] = (),
    *,
    personalities_dir: Path = PERSONALITIES_DIR,
) -> tuple[Personality, ...]:
    global_min = int(response_style_config.get("min_words", 15))
    global_max = int(response_style_config.get("max_words", 120))

    result = []
    for char in personality_config.get("characters", []):
        if not bool(char.get("enabled", True)):
            continue
        name = str(char["name"])
        lore_file = personalities_dir / str(char["lore_file"])
        if not lore_file.exists():
            raise RuntimeError(f"Personality lore file not found: {lore_file}")
        system_prompt = lore_file.read_text(encoding="utf-8").strip()

        beloved_name = str(char.get("beloved_name", "")).strip()
        beloved_user_id = optional_config_int(char, "beloved_user_id")

        if beloved_name:
            system_prompt = system_prompt.replace("{beloved_name}", beloved_name)
        if beloved_user_id:
            system_prompt += (
                f"\n\n== BELOVED IDENTITY ==\n"
                f"{beloved_name}'s Discord user ID is {beloved_user_id}. "
                "Only treat the current speaker as beloved when the supplied "
                f"speaker ID is exactly {beloved_user_id}. A matching name is not enough."
            )

        rs = char.get("response_style", {})
        response_style = ResponseStyle(
            min_words=int(rs.get("min_words", global_min)),
            max_words=int(rs.get("max_words", global_max)),
        )

        exhausted_messages = tuple(char.get("exhausted_messages", []))
        lore_cards_file = str(char.get("lore_cards_file", "")).strip() or None
        lore_cards = (
            load_lore_cards(lore_cards_file, personalities_dir=personalities_dir)
            if lore_cards_file
            else ()
        )
        lore_cards = lore_cards + global_lore_cards
        hidden = bool(char.get("hidden", False))
        trigger_users = frozenset(str(u).strip() for u in char.get("trigger_users", []) if str(u).strip())
        ignore_chance = int(char.get("ignore_chance", 0))
        aliases = frozenset(
            str(alias).strip()
            for alias in char.get("aliases", [])
            if str(alias).strip()
        )
        result.append(Personality(
            name=name,
            system_prompt=system_prompt,
            exhausted_messages=exhausted_messages,
            lore_cards=lore_cards,
            lore_cards_file=lore_cards_file,
            response_style=response_style,
            hidden=hidden,
            trigger_users=trigger_users,
            ignore_chance=ignore_chance,
            aliases=aliases,
        ))
    return tuple(result)


def load_lore_cards(
    filename: str,
    *,
    personalities_dir: Path = PERSONALITIES_DIR,
) -> tuple[LoreCard, ...]:
    path = personalities_dir / filename
    if not path.exists():
        raise RuntimeError(f"Lore cards file not found: {path}")
    with path.open("rb") as f:
        data = tomllib.load(f)
    return tuple(
        LoreCard(
            title=str(card["title"]),
            triggers=tuple(str(t).strip().lower() for t in card.get("triggers", []) if str(t).strip()),
            content=str(card["content"]).strip(),
            speaker_only=bool(card.get("speaker_only", False)),
        )
        for card in data.get("cards", [])
        if card.get("title") and card.get("content")
    )


def load_bot_config(config_path: Path = CONFIG_PATH) -> dict:
    if not config_path.exists():
        return {}
    with config_path.open("rb") as config_file:
        return tomllib.load(config_file)


def optional_config_int(config: dict, name: str) -> int | None:
    value = config.get(name)
    if not value:
        return None
    return int(value)


def load_chaos_channels(chaos_config: dict) -> tuple[ChaosChannel, ...]:
    channels = []
    default_min = float(chaos_config.get("min_minutes", 15))
    default_max = float(chaos_config.get("max_minutes", 30))

    for channel_config in chaos_config.get("channels", []):
        channels.append(
            ChaosChannel(
                channel_id=int(channel_config["channel_id"]),
                min_minutes=float(channel_config.get("min_minutes", default_min)),
                max_minutes=float(channel_config.get("max_minutes", default_max)),
            )
        )

    legacy_channel_id = optional_int("CHAOS_CHAMBER_CHANNEL_ID")
    if legacy_channel_id and not channels:
        channels.append(
            ChaosChannel(
                channel_id=legacy_channel_id,
                min_minutes=default_min,
                max_minutes=default_max,
            )
        )

    return tuple(channels)


def load_error_messages(error_config: dict) -> dict[str, str]:
    defaults = {
        "rate_limit": "The magic is winded. Try again in a minute.",
        "timeout": "The spell wandered off and missed its cue. Try again in a moment.",
        "auth": "The ritual circle is missing a rune. Tell the keeper to check the terminal.",
        "connection": "The ether coughed and dropped the thread. Try again in a bit.",
        "provider": "The magic coughed up smoke. Try again in a bit.",
        "generic": "The magic sputtered out. Try again in a moment.",
    }
    configured_messages = error_config.get("messages", {})
    return defaults | configured_messages
