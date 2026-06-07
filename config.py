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
load_dotenv(BASE_DIR / ".env")


PROVIDER_DEFAULTS = {
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-v4-flash",
        "key_env": "DEEPSEEK_API_KEY",
    },
}


@dataclass(frozen=True)
class ChaosChannel:
    channel_id: int
    min_minutes: float
    max_minutes: float


@dataclass(frozen=True)
class Settings:
    discord_token: str
    discord_guild_id: int
    allowed_channel_ids: frozenset[int]
    message_content_intent: bool
    # LLM (DeepSeek)
    llm_primary_enabled: bool
    llm_provider: str
    llm_api_key: str
    llm_api_format: str
    llm_base_url: str
    llm_model: str
    llm_timeout_seconds: float
    # Spend limits (USD) — hard enforced, no fallback
    budget_daily_limit_usd: float
    budget_hourly_limit_usd: float
    budget_exhausted_messages: list[str]
    beloved_name: str
    beloved_user_id: int | None
    system_prompt: str
    response_style_min_words: int
    response_style_max_words: int
    response_style_instruction: str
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
    poetry_heckle_enabled: bool
    poetry_heckle_trigger_user_id: int | None
    poetry_heckle_target_user_id: int | None
    poetry_heckle_max_messages: int
    poetry_heckle_max_context_messages: int
    poetry_heckle_max_characters: int
    poetry_heckle_prompt: str
    jester_comment_enabled: bool
    jester_user_id: int | None
    jester_trigger_patterns: list[str]
    jester_max_messages: int
    jester_prompt: str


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
    personality_config = config.get("personality", {})
    response_style_config = config.get("response_style", {})
    discord_config = config.get("discord", {})
    deterministic_config = config.get("deterministic", {})
    error_config = config.get("errors", {})
    context_config = config.get("context", {})
    chaos_config = config.get("chaos_chamber", {})
    poetry_heckle_config = config.get("poetry_heckle", {})
    jester_config = config.get("jester_comment", {})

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
    beloved_name = str(personality_config.get("beloved_name", "BirdyRae")).strip()
    beloved_user_id = optional_config_int(personality_config, "beloved_user_id")
    system_prompt = personality_config.get(
        "system_prompt",
        "You are Krog. Krog speaks simply and briefly.",
    ).replace("{beloved_name}", beloved_name)
    if beloved_user_id is not None:
        system_prompt += (
            "\n\n== BELOVED IDENTITY ==\n"
            f"{beloved_name}'s Discord user ID is {beloved_user_id}. "
            "Only treat the current speaker as Krog's beloved when the supplied "
            f"speaker ID is exactly {beloved_user_id}. A matching name is not enough."
        )

    return Settings(
        discord_token=required("DISCORD_TOKEN"),
        discord_guild_id=int(required("DISCORD_GUILD_ID")),
        allowed_channel_ids=frozenset(int(channel_id) for channel_id in discord_config.get("allowed_channel_ids", [])),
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
        budget_daily_limit_usd=float(budget_config.get("daily_limit_usd", 0.50)),
        budget_hourly_limit_usd=float(budget_config.get("hourly_limit_usd", 0.10)),
        budget_exhausted_messages=budget_config.get("exhausted_messages", [
            "Krog is out finding soup. Try later.",
            "The well is dry. Try again later.",
            "Spent. Not taking questions until the hour turns.",
            "Krog has spent today's spirit coins.",
            "The ether is tapped. Come back later.",
        ]),
        beloved_name=beloved_name,
        beloved_user_id=beloved_user_id,
        system_prompt=system_prompt,
        response_style_min_words=int(response_style_config.get("min_words", 95)),
        response_style_max_words=int(response_style_config.get("max_words", 210)),
        response_style_instruction=response_style_config.get(
            "instruction",
            "Aim for a fuller social reply: enough for one funny premise, one escalation, one practical-but-dumb next step, and a clean closing jab. Short direct answers can be shorter; avoid giant monologues unless the user asks for one. Vary the structure from reply to reply. Avoid the overused fake paperwork naming bit.",
        ),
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
        poetry_heckle_enabled=bool(poetry_heckle_config.get("enabled", False)),
        poetry_heckle_trigger_user_id=optional_config_int(poetry_heckle_config, "trigger_user_id"),
        poetry_heckle_target_user_id=optional_config_int(poetry_heckle_config, "target_user_id"),
        poetry_heckle_max_messages=int(poetry_heckle_config.get("max_messages", 30)),
        poetry_heckle_max_context_messages=int(poetry_heckle_config.get("max_context_messages", 12)),
        poetry_heckle_max_characters=int(poetry_heckle_config.get("max_characters", 4000)),
        poetry_heckle_prompt=poetry_heckle_config.get(
            "prompt",
            "Make one short snarky but not mean comment about the target bot's poetry or way of speaking.",
        ),
        jester_comment_enabled=bool(jester_config.get("enabled", True)),
        jester_user_id=optional_config_int(jester_config, "jester_user_id"),
        jester_trigger_patterns=jester_config.get("trigger_patterns", ["jester"]),
        jester_max_messages=int(jester_config.get("max_messages", 12)),
        jester_prompt=jester_config.get(
            "prompt",
            "Make one short snarky but not mean comment about the Jester based on the provided context.",
        ),
    )


def load_bot_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}

    with CONFIG_PATH.open("rb") as config_file:
        return tomllib.load(config_file)


def optional_config_int(config: dict, name: str) -> int | None:
    value = config.get(name)
    if value is None or value == "":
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


settings = load_settings()
