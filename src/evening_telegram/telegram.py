"""Telegram integration: read channels via Telethon (MTProto) and send via Bot API."""

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import structlog
from dateutil import parser as date_parser
from telegram import Bot
from telegram.constants import ParseMode
from telethon import TelegramClient
from telethon.tl.types import Channel, Message

from .config import ProcessingConfig, ScheduleConfig, TelegramConfig
from .models import MediaReference, Newspaper, SourceMessage

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Reading (Telethon / MTProto)
# ---------------------------------------------------------------------------


class TelegramReader:
    """Async context manager around an authenticated Telethon client."""

    def __init__(self, config: TelegramConfig):
        self.config = config
        session_path = Path(config.session_file).expanduser()
        session_path.parent.mkdir(parents=True, exist_ok=True)
        self.client = TelegramClient(str(session_path), config.api_id, config.api_hash)

    async def __aenter__(self) -> TelegramClient:
        await self.client.start(phone=self.config.phone)
        logger.info("Telegram client started successfully")
        return self.client

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:  # type: ignore
        await self.client.disconnect()
        logger.info("Telegram client disconnected")


async def fetch_messages(
    client: TelegramClient,
    channels: list[str],
    schedule_config: ScheduleConfig,
    processing_config: ProcessingConfig,
    since_timestamp: Optional[datetime] = None,
    processed_message_ids: Optional[set[tuple[int, int]]] = None,
    lookback_override: Optional[str] = None,
) -> list[SourceMessage]:
    """Fetch and normalize messages from all channels within the time window."""
    if processed_message_ids is None:
        processed_message_ids = set()

    start_time, end_time = _determine_time_window(
        schedule_config, since_timestamp, lookback_override
    )
    logger.info("Fetching messages", start_time=start_time, end_time=end_time)

    all_messages: list[SourceMessage] = []
    for channel_identifier in channels:
        try:
            messages = await _fetch_channel_messages(
                client,
                channel_identifier,
                start_time,
                end_time,
                processing_config,
                processed_message_ids,
            )
            all_messages.extend(messages)
            logger.info(
                "Fetched messages from channel", count=len(messages), channel=channel_identifier
            )
        except Exception as e:
            logger.warning(
                "Failed to fetch messages from channel", channel=channel_identifier, error=str(e)
            )
            continue

    if processing_config.max_messages > 0:
        all_messages = all_messages[: processing_config.max_messages]

    logger.info("Total messages fetched", count=len(all_messages))
    return all_messages


def _parse_lookback(lookback: str) -> timedelta:
    """Parse a lookback string like ``4 hours`` / ``7 days`` / ``2 weeks``."""
    if m := re.match(r"(\d+)\s*hours?", lookback):
        return timedelta(hours=int(m.group(1)))
    if m := re.match(r"(\d+)\s*days?", lookback):
        return timedelta(days=int(m.group(1)))
    if m := re.match(r"(\d+)\s*weeks?", lookback):
        return timedelta(weeks=int(m.group(1)))
    logger.warning("Could not parse lookback, defaulting to 24 hours", lookback=lookback)
    return timedelta(hours=24)


def _determine_time_window(
    schedule_config: ScheduleConfig,
    since_timestamp: Optional[datetime],
    lookback_override: Optional[str] = None,
) -> tuple[datetime, datetime]:
    """Determine the [start, end] window for fetching, timezone-aware (UTC)."""
    end_time = datetime.now(timezone.utc)

    if since_timestamp is not None:
        start_time = since_timestamp
        if start_time.tzinfo is None:
            start_time = start_time.replace(tzinfo=timezone.utc)
        return start_time, end_time

    if schedule_config.from_time and schedule_config.to_time:
        start_time = date_parser.parse(schedule_config.from_time)
        end_time = date_parser.parse(schedule_config.to_time)
        if start_time.tzinfo is None:
            start_time = start_time.replace(tzinfo=timezone.utc)
        if end_time.tzinfo is None:
            end_time = end_time.replace(tzinfo=timezone.utc)
        return start_time, end_time

    lookback = lookback_override or schedule_config.lookback
    return end_time - _parse_lookback(lookback), end_time


async def _fetch_channel_messages(
    client: TelegramClient,
    channel_identifier: str,
    start_time: datetime,
    end_time: datetime,
    processing_config: ProcessingConfig,
    processed_message_ids: set[tuple[int, int]],
) -> list[SourceMessage]:
    """Fetch messages from a single channel, newest-first, stopping at start_time."""
    entity = await client.get_entity(channel_identifier)
    if not isinstance(entity, Channel):
        logger.warning("Not a channel, skipping", channel=channel_identifier)
        return []

    messages: list[SourceMessage] = []
    checked = skipped_processed = skipped_no_text = skipped_external = 0

    # Iterate from newest (default) and stop once we pass start_time. This avoids
    # the pitfalls of reverse=True with offset_date and is more efficient.
    async for message in client.iter_messages(entity):
        checked += 1
        if not isinstance(message, Message):
            continue

        if message.date < start_time:
            break
        if message.date > end_time:
            continue

        if (entity.id, message.id) in processed_message_ids:
            skipped_processed += 1
            continue

        text = message.text or message.message or ""
        if not text and message.media and hasattr(message.media, "caption"):
            text = message.media.caption or ""
        if not text:
            skipped_no_text += 1
            continue

        is_forward = message.forward is not None
        if is_forward and not processing_config.include_external_forwards:
            if message.forward and hasattr(message.forward, "from_id"):
                skipped_external += 1
                continue

        messages.append(_normalize_message(message, entity))

    logger.info(
        "Channel stats",
        channel=channel_identifier,
        checked=checked,
        added=len(messages),
        skipped_processed=skipped_processed,
        skipped_no_text=skipped_no_text,
        skipped_external=skipped_external,
    )
    return messages


def _normalize_message(message: Message, channel: Channel) -> SourceMessage:
    """Convert a Telethon message into a normalized SourceMessage."""
    text = message.text or message.message or ""

    forward_from_channel = forward_from_title = forward_date = None
    is_forward = message.forward is not None
    if is_forward and message.forward:
        if getattr(message.forward, "from_id", None):
            forward_from_channel = str(message.forward.from_id)
        if getattr(message.forward, "chat", None):
            forward_from_title = getattr(message.forward.chat, "title", "Unknown")
        forward_date = message.forward.date

    channel_username = f"@{channel.username}" if channel.username else str(channel.id)

    return SourceMessage(
        message_id=message.id,
        channel_id=channel.id,
        channel_username=channel_username,
        channel_title=channel.title or channel_username,
        timestamp=message.date,
        text=text,
        is_forward=is_forward,
        forward_from_channel=forward_from_channel,
        forward_from_title=forward_from_title,
        forward_date=forward_date,
        media=_extract_media_references(message),
        external_links=_extract_urls(text),
    )


def _extract_media_references(message: Message) -> list[MediaReference]:
    """Extract a single media reference (if any) from a message."""
    if not message.media:
        return []

    media_type = "unknown"
    if hasattr(message.media, "photo"):
        media_type = "photo"
    elif hasattr(message.media, "document"):
        media_type = "document"
    elif hasattr(message.media, "video"):
        media_type = "video"

    telegram_url = f"https://t.me/c/{message.peer_id.channel_id}/{message.id}"
    return [
        MediaReference(
            type=media_type,
            telegram_url=telegram_url,
            caption=getattr(message.media, "caption", None),
        )
    ]


def _extract_urls(text: str) -> list[str]:
    """Extract URLs from message text."""
    return re.findall(r"https?://[^\s]+", text)


# ---------------------------------------------------------------------------
# Sending (Bot API)
# ---------------------------------------------------------------------------


async def send_telegram_report(
    newspaper: Newspaper,
    bot_token: str,
    chat_id: int | list[int],
    html_path: Optional[str] = None,
) -> None:
    """Send a newspaper summary (and optionally the HTML file) to Telegram chat(s)."""
    chat_ids = [chat_id] if isinstance(chat_id, int) else chat_id
    bot = Bot(token=bot_token)

    message_parts = [
        f"📰 <b>{newspaper.title}</b>",
        f"{newspaper.edition_date.strftime('%B %d, %Y')}",
        "",
        "<b>Top Stories:</b>",
        "",
    ]
    for section in newspaper.sections:
        if not section.articles:
            continue
        message_parts.append(f"<b>{section.name}</b>")
        for article in section.articles[:3]:
            message_parts.append(f"• {article.headline}")
        message_parts.append("")
    message_parts.append(
        f"📊 {newspaper.total_articles} articles from {newspaper.total_channels} channels"
    )
    message_text = "\n".join(message_parts)

    for target_chat_id in chat_ids:
        try:
            await bot.send_message(
                chat_id=target_chat_id,
                text=message_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            logger.info("Successfully sent report summary to Telegram", chat_id=target_chat_id)

            if html_path and Path(html_path).exists():
                filename = Path(html_path).name
                with open(html_path, "rb") as html_file:
                    await bot.send_document(
                        chat_id=target_chat_id,
                        document=html_file,
                        filename=filename,
                        caption="📖 Full edition",
                    )
                logger.info("Successfully sent HTML file to Telegram", chat_id=target_chat_id)
        except Exception as e:
            logger.error(
                "Failed to send Telegram report to chat",
                chat_id=target_chat_id,
                error=str(e),
                error_type=type(e).__name__,
            )
            # Continue to next chat ID instead of raising.
