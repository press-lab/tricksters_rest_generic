import logging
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
# override=True: the repo .env wins over any stale key set in Windows environment variables.
load_dotenv(BASE_DIR / ".env", override=True)


PROVIDER_DEFAULTS = {
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-v4-flash",
        "key_env": "DEEPSEEK_API_KEY",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "model": "google/gemma-4-31b-it:free",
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


@dataclass(frozen=True)
class FallbackLLM:
    """Free backup model used when the paid model is over budget or failing."""
    provider: str
    api_format: str
    base_url: str
    model: str
    models: tuple[str, ...]
    api_key: str
    timeout_seconds: float
    use_for_lore: bool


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
    # OpenRouter only: models tried in order if the primary model is unavailable
    llm_fallback_models: tuple[str, ...]
    # DeepSeek only: "enabled" or "disabled" (thinking costs extra output tokens)
    llm_thinking: str | None
    # Backup model for when the primary is over budget or erroring (None = no fallback)
    llm_fallback: FallbackLLM | None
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


def load_settings() -> Settings:
    config = load_bot_config()
    llm_config = config.get("llm", {})
    response_style_config = config.get("response_style", {})
    discord_config = config.get("discord", {})
    deterministic_config = config.get("deterministic", {})
    error_config = config.get("errors", {})
    context_config = config.get("context", {})
    chaos_config = config.get("chaos_chamber", {})
    personality_config = config.get("personality", {})
    lore_config = config.get("lore", {})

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

    budget_config = config.get("budget", {})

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
        llm_fallback_models=tuple(str(m) for m in llm_config.get("fallback_models", [])),
        llm_thinking=(str(llm_config["thinking"]).lower() if llm_config.get("thinking") else None),
        llm_fallback=load_fallback_llm(llm_config.get("fallback", {})),
        budget_daily_limit_usd=float(budget_config.get("daily_limit_usd", 0.50)),
        budget_hourly_limit_usd=float(budget_config.get("hourly_limit_usd", 0.10)),
        budget_exhausted_messages=budget_config.get("exhausted_messages", [
            "Out finding soup. Try later.",
            "The well is dry. Try again later.",
            "Spent. Not taking questions until the hour turns.",
            "Spirit coins depleted.",
            "The ether is tapped. Come back later.",
        ]),
        personalities=load_personalities(personality_config, response_style_config),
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
    )


def load_personalities(personality_config: dict, response_style_config: dict) -> tuple[Personality, ...]:
    global_min = int(response_style_config.get("min_words", 15))
    global_max = int(response_style_config.get("max_words", 120))

    result = []
    for char in personality_config.get("characters", []):
        if not bool(char.get("enabled", True)):
            continue
        name = str(char["name"])
        lore_file = PERSONALITIES_DIR / str(char["lore_file"])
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
        lore_cards = load_lore_cards(lore_cards_file) if lore_cards_file else ()
        hidden = bool(char.get("hidden", False))
        trigger_users = frozenset(str(u).strip() for u in char.get("trigger_users", []) if str(u).strip())
        ignore_chance = int(char.get("ignore_chance", 0))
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
        ))
    return tuple(result)


def load_lore_cards(filename: str) -> tuple[LoreCard, ...]:
    path = PERSONALITIES_DIR / filename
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


def load_fallback_llm(fallback_config: dict) -> FallbackLLM | None:
    if not fallback_config or not bool(fallback_config.get("enabled", False)):
        return None
    provider = str(fallback_config.get("provider", "openrouter")).lower()
    defaults = PROVIDER_DEFAULTS.get(provider, {})
    key_env = str(fallback_config.get("key_env") or defaults.get("key_env", ""))
    api_key = os.getenv(key_env, "").strip() if key_env else ""
    if not api_key:
        logging.getLogger("discord_ask_bot.config").warning(
            "Fallback LLM disabled: %s is not set in .env", key_env or "key_env"
        )
        return None
    return FallbackLLM(
        provider=provider,
        api_format=str(fallback_config.get("api_format", "openai")).lower(),
        base_url=str(fallback_config.get("base_url") or defaults.get("base_url", "")),
        model=str(fallback_config.get("model") or defaults.get("model", "")),
        models=tuple(str(m) for m in fallback_config.get("fallback_models", [])),
        api_key=api_key,
        timeout_seconds=float(fallback_config.get("timeout_seconds", 45)),
        use_for_lore=bool(fallback_config.get("use_for_lore", False)),
    )


def load_bot_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    with CONFIG_PATH.open("rb") as config_file:
        return tomllib.load(config_file)


def optional_config_int(config: dict, name: str) -> int | None:
    value = config.get(name)
    if not value:
        return None
    return int(value)


def load_chaos_channels(chaos_config: dict) -> tuple[ChaosChannel, ...]:
    if not bool(chaos_config.get("enabled", True)):
        return ()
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
    # Shown to Discord users, so plain language: what happened and what to do.
    defaults = {
        "rate_limit": "Too many people are talking to me at once. Give it a minute and try again.",
        "timeout": "I took too long to think of an answer and gave up. Try again in a moment.",
        "auth": "I can't log in to my AI service right now. Let the bot owner know so they can fix it.",
        "connection": "I can't reach my AI service. It might be down. Try again in a few minutes.",
        "provider": "My AI service hiccuped and didn't answer. Try again in a moment.",
        "generic": "Something broke on my end. Try again, and if it keeps happening, let the bot owner know.",
    }
    configured_messages = error_config.get("messages", {})
    return defaults | configured_messages


settings = load_settings()
