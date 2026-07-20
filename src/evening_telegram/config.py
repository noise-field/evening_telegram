"""Configuration models (Pydantic) and YAML loader with env-var support."""

import re
from pathlib import Path
from typing import Any, Optional

import yaml
from envyaml import EnvYAML
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class TelegramConfig(BaseModel):
    """Telegram authentication configuration."""

    api_id: int
    api_hash: str
    phone: str
    session_file: Path = Path("~/.config/evening-telegram/telegram.session")


class TelegramDeliveryConfig(BaseModel):
    """Telegram delivery configuration for a subscription."""

    bot_token: str
    chat_id: int | list[int]  # Single chat ID or list of chat IDs


class ScheduleTimeEntry(BaseModel):
    """A single scheduled time with optional custom lookback."""

    time: str  # e.g., "10:00"
    lookback: Optional[str] = None  # e.g., "4 hours", defaults to parent lookback


class ScheduleConfig(BaseModel):
    """Schedule configuration for a subscription."""

    lookback: str = "24 hours"

    # For daily/multiple times per day schedules
    # Can be list of strings ["10:00", "22:00"] or list of dicts with time and lookback
    times: Optional[list[str | ScheduleTimeEntry]] = None

    # For weekly schedules
    day_of_week: Optional[int] = None  # 0=Monday, 6=Sunday
    time: Optional[str] = None  # e.g., "09:00"

    # For explicit time ranges (overrides lookback)
    from_time: Optional[str] = Field(None, alias="from")
    to_time: Optional[str] = Field(None, alias="to")

    def get_time_strings(self) -> list[str]:
        """Get list of time strings from times config."""
        if not self.times:
            return []
        return [entry if isinstance(entry, str) else entry.time for entry in self.times]

    def get_lookback_for_time(self, time_str: str) -> str:
        """Get lookback value for a specific scheduled time."""
        if not self.times:
            return self.lookback
        for entry in self.times:
            if isinstance(entry, str):
                if entry == time_str:
                    return self.lookback
            elif entry.time == time_str:
                return entry.lookback or self.lookback
        return self.lookback


class LLMConfig(BaseModel):
    """LLM provider configuration."""

    base_url: str = "https://api.openai.com/v1"
    api_key: str
    model: str = "gpt-4o"
    temperature: float = 0.3
    max_tokens: int = 4096
    timeout: int = 120

    # What to send as `response_format` to chat.completions.create. One of:
    #   "none"        -> send nothing (default; rely on the prompt asking for JSON)
    #   "json_object" -> response_format {"type": "json_object"}
    #   "json_schema" -> response_format {"type": "json_schema", "json_schema": ...}
    #   "parse"       -> OpenAI SDK native beta parse helper (Pydantic response_format)
    # Legacy bools: false == "none", true == "parse".
    structured_output: bool | str = False

    # Arbitrary extra parameters forwarded verbatim to chat.completions.create,
    # e.g. top_p, frequency_penalty, presence_penalty, seed, reasoning_effort,
    # or provider-specific fields. Values here override temperature/max_tokens.
    params: dict[str, Any] = Field(default_factory=dict)

    @property
    def output_mode(self) -> str:
        """Normalize ``structured_output`` to none / json_object / json_schema / parse."""
        value = self.structured_output
        if value is True:
            return "parse"
        if value is False:
            return "none"
        normalized = str(value).strip().lower()
        aliases = {
            "none": "none",
            "off": "none",
            "false": "none",
            "json_object": "json_object",
            "json": "json_object",
            "object": "json_object",
            "json_schema": "json_schema",
            "schema": "json_schema",
            "parse": "parse",
            "native": "parse",
            "true": "parse",
        }
        return aliases.get(normalized, "none")


class SubscriptionEmailConfig(BaseModel):
    """Email configuration specific to a subscription."""

    to: list[str]
    from_address: Optional[str] = None
    from_name: Optional[str] = None


class OutputConfig(BaseModel):
    """Output configuration for a subscription."""

    language: str = "en"
    newspaper_name: str = "The Evening Telegram"
    tagline: str = "All the news that's fit to aggregate"
    html_path: Path = Path("~/evening-telegram/editions/%Y-%m-%d.html")
    # HTML template: a builtin name ("newspaper", "economist") resolved to
    # <name>.html in the package templates dir, or a path to an external .html file.
    template: str = "newspaper"
    save_html: bool = True
    send_telegram: bool = True
    send_email: bool = False
    # "local" for system timezone, or IANA timezone like "America/New_York", "Europe/London"
    timezone: str = "local"

    # Optional per-subscription delivery configs
    telegram: Optional[TelegramDeliveryConfig] = None
    email: Optional[SubscriptionEmailConfig] = None

    sections: list[str] = Field(
        default=[
            "Breaking News",
            "Politics",
            "World",
            "Business",
            "Technology",
            "Science",
            "Culture",
            "Sports",
            "Opinion",
            "In Brief",
        ]
    )


class EmailConfig(BaseModel):
    """Email delivery configuration."""

    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str
    smtp_password: str
    use_tls: bool = True
    to: list[str]
    from_address: str
    from_name: str = "The Evening Telegram"


class ProcessingConfig(BaseModel):
    """Processing options configuration."""

    min_sources_for_article: int = 2
    max_messages: int = 0
    include_external_forwards: bool = True
    clustering_batch_size: int = 50


class StateConfig(BaseModel):
    """State management configuration."""

    db_path: Path = Path("~/.config/evening-telegram/state.db")
    mode: str = "since_last"


class LoggingConfig(BaseModel):
    """Logging configuration."""

    level: str = "INFO"
    file: Optional[Path] = Path("~/.config/evening-telegram/evening-telegram.log")


class SubscriptionConfig(BaseModel):
    """Configuration for a single subscription."""

    name: str
    channels: list[str]
    schedule: ScheduleConfig
    output: OutputConfig
    processing: Optional[ProcessingConfig] = None


class Config(BaseSettings):
    """Main configuration model."""

    telegram: TelegramConfig
    llm: LLMConfig
    subscriptions: dict[str, SubscriptionConfig]

    # Global email config (fallback for subscriptions)
    email: Optional[EmailConfig] = None

    state: StateConfig = Field(default_factory=StateConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    model_config = SettingsConfigDict(
        env_prefix="EVENING_TELEGRAM_",
        env_nested_delimiter="__",
        case_sensitive=False,
    )


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def _process_env_defaults(data: Any) -> Any:
    """Recursively resolve ``$VAR:default`` syntax that EnvYAML leaves unresolved.

    EnvYAML doesn't support default values, so when a variable is unset it leaves
    the literal ``$VAR:default`` string; here we substitute the default portion.
    """
    if isinstance(data, dict):
        return {k: _process_env_defaults(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_process_env_defaults(item) for item in data]
    if isinstance(data, str):
        match = re.match(r"^\$([A-Z_][A-Z0-9_]*):(.+)$", data)
        if match:
            return match.group(2)
        return data
    return data


def load_config(
    config_path: Optional[Path] = None, overrides: Optional[dict[str, Any]] = None
) -> Config:
    """Load configuration from YAML with environment variable support.

    Supports ``$VAR`` for environment variables and ``$VAR:default`` for defaults.
    """
    if config_path is None:
        config_path = Path("~/.config/evening-telegram/config.yaml")

    config_path = config_path.expanduser()

    if not config_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")

    # Load config with environment variable substitution.
    # strict=False allows unset variables to remain as $VAR strings.
    env_config = EnvYAML(str(config_path), strict=False)

    # EnvYAML also injects all environment variables as keys; keep only the keys
    # that actually appear in the YAML file.
    with open(config_path, "r") as f:
        yaml_keys = set(yaml.safe_load(f).keys())

    config_data = {k: env_config[k] for k in yaml_keys if k in env_config}

    # Resolve any remaining $VAR:default syntax for unset variables.
    config_data = _process_env_defaults(config_data)

    if overrides:
        config_data = _apply_overrides(config_data, overrides)

    return Config(**config_data)


def _apply_overrides(config_data: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Apply dotted-key CLI overrides to configuration data."""
    for key, value in overrides.items():
        if "." in key:
            parts = key.split(".")
            current = config_data
            for part in parts[:-1]:
                current = current.setdefault(part, {})
            current[parts[-1]] = value
        else:
            config_data[key] = value
    return config_data
