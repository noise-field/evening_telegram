"""Daemon orchestration and per-subscription scheduling."""

import asyncio
import signal
from datetime import datetime, time, timedelta
from typing import Callable, Optional

import structlog
from telethon import TelegramClient

from .config import Config, ProcessingConfig, ScheduleConfig, SubscriptionConfig
from .delivery import deliver
from .llm import LLMClient, TokenTracker
from .pipeline import build_newspaper
from .state import StateManager
from .telegram import TelegramReader, fetch_messages

logger = structlog.get_logger()


class SubscriptionScheduler:
    """Runs a callback on a subscription's daily/weekly schedule."""

    def __init__(
        self,
        subscription_id: str,
        subscription_name: str,
        schedule: ScheduleConfig,
        callback: Callable,
    ):
        self.subscription_id = subscription_id
        self.subscription_name = subscription_name
        self.schedule = schedule
        self.callback = callback
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

    def get_next_run_time(
        self, current_time: Optional[datetime] = None
    ) -> tuple[datetime, Optional[str]]:
        """Return the next (run_time, scheduled_time_str) for this schedule."""
        if current_time is None:
            current_time = datetime.now().astimezone()

        # Weekly schedule.
        if self.schedule.day_of_week is not None and self.schedule.time:
            target_time = time.fromisoformat(self.schedule.time)
            days_ahead = self.schedule.day_of_week - current_time.weekday()
            if days_ahead < 0:
                days_ahead += 7
            elif days_ahead == 0 and current_time.time() >= target_time:
                days_ahead = 7
            next_run = current_time.replace(
                hour=target_time.hour, minute=target_time.minute, second=0, microsecond=0
            ) + timedelta(days=days_ahead)
            return next_run, self.schedule.time

        # Daily / multiple-times-per-day schedule.
        if self.schedule.times:
            times_with_str = sorted(
                ((time.fromisoformat(t), t) for t in self.schedule.get_time_strings()),
                key=lambda x: x[0],
            )
            current_time_only = current_time.time()
            for target_time, time_str in times_with_str:
                if target_time > current_time_only:
                    next_run = current_time.replace(
                        hour=target_time.hour, minute=target_time.minute, second=0, microsecond=0
                    )
                    return next_run, time_str
            # Nothing left today: first time tomorrow.
            target_time, time_str = times_with_str[0]
            next_run = (current_time + timedelta(days=1)).replace(
                hour=target_time.hour, minute=target_time.minute, second=0, microsecond=0
            )
            return next_run, time_str

        logger.warning(
            "No valid schedule configuration, defaulting to hourly",
            subscription=self.subscription_name,
        )
        return current_time + timedelta(hours=1), None

    def get_next_n_run_times(self, n: int = 5) -> list[tuple[datetime, Optional[str]]]:
        """Return the next N (run_time, scheduled_time_str) tuples."""
        run_times = []
        current = datetime.now().astimezone()
        for _ in range(n):
            next_run, time_str = self.get_next_run_time(current)
            run_times.append((next_run, time_str))
            current = next_run + timedelta(seconds=1)
        return run_times

    async def run(self) -> None:
        """Scheduler loop: sleep until the next run time, then fire the callback."""
        logger.info("Starting scheduler", subscription=self.subscription_name)
        while not self._stop_event.is_set():
            try:
                next_run, scheduled_time = self.get_next_run_time()
                sleep_seconds = (next_run - datetime.now().astimezone()).total_seconds()
                logger.info(
                    "Next run scheduled",
                    subscription=self.subscription_name,
                    next_run=next_run.isoformat(),
                    scheduled_time=scheduled_time,
                    sleep_seconds=int(sleep_seconds),
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_seconds)
                    break  # Stop event set during the wait.
                except asyncio.TimeoutError:
                    pass  # Time to run.

                logger.info(
                    "Executing scheduled run",
                    subscription=self.subscription_name,
                    scheduled_time=scheduled_time,
                )
                try:
                    await self.callback(scheduled_time=scheduled_time)
                    logger.info("Scheduled run completed", subscription=self.subscription_name)
                except Exception as e:
                    logger.error(
                        "Error in scheduled run",
                        subscription=self.subscription_name,
                        error=str(e),
                        exc_info=True,
                    )
            except Exception as e:
                logger.error(
                    "Error in scheduler loop",
                    subscription=self.subscription_name,
                    error=str(e),
                    exc_info=True,
                )
                await asyncio.sleep(60)

        logger.info("Scheduler stopped", subscription=self.subscription_name)

    def start(self) -> None:
        """Start the scheduler as a background task."""
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        """Signal the scheduler to stop and await the task."""
        if self._task and not self._task.done():
            self._stop_event.set()
            await self._task


class EveningTelegramDaemon:
    """Runs The Evening Telegram: manages state, the Telegram client, and schedulers."""

    def __init__(self, config: Config):
        self.config = config
        self.schedulers: dict[str, SubscriptionScheduler] = {}
        self._stop_event = asyncio.Event()
        self._telegram_reader: Optional[TelegramReader] = None
        self._telegram_client: Optional[TelegramClient] = None
        self._state_manager: Optional[StateManager] = None

    async def initialize(self) -> None:
        """Initialize the state database."""
        logger.info("Initializing daemon")
        self._state_manager = StateManager(self.config.state.db_path)
        await self._state_manager.initialize()
        logger.info("Daemon initialized")

    async def _ensure_telegram_client(self) -> TelegramClient:
        if self._telegram_client is None:
            self._telegram_reader = TelegramReader(self.config.telegram)
            self._telegram_client = await self._telegram_reader.__aenter__()
        return self._telegram_client

    async def run_subscription(
        self,
        subscription_id: str,
        subscription: SubscriptionConfig,
        scheduled_time: str | None = None,
        dry_run: bool = False,
    ) -> None:
        """Fetch, build and deliver one subscription's newspaper."""
        logger.info(
            "Running subscription",
            subscription_id=subscription_id,
            subscription_name=subscription.name,
        )
        state = self._state_manager
        assert state is not None

        try:
            since_timestamp, processed_ids = await self._resolve_window(
                subscription_id, subscription
            )

            period_start = since_timestamp or datetime.now().astimezone()
            period_end = datetime.now().astimezone()
            run_id = await state.start_run(
                period_start, period_end, subscription_id=subscription_id
            )

            processing = subscription.processing or ProcessingConfig()
            lookback_override = (
                subscription.schedule.get_lookback_for_time(scheduled_time)
                if scheduled_time
                else None
            )

            client = await self._ensure_telegram_client()
            messages = await fetch_messages(
                client=client,
                channels=subscription.channels,
                schedule_config=subscription.schedule,
                processing_config=processing,
                since_timestamp=since_timestamp,
                processed_message_ids=processed_ids,
                lookback_override=lookback_override,
            )

            if not messages:
                logger.warning("No new messages to process", subscription=subscription.name)
                await state.complete_run(run_id, 0)
                return

            logger.info("Fetched messages", subscription=subscription.name, count=len(messages))

            llm = LLMClient(self.config.llm, TokenTracker())
            newspaper = await build_newspaper(messages, subscription, llm, period_start, period_end)

            if dry_run:
                self._log_dry_run(subscription, newspaper)
                await state.complete_run(run_id, len(messages))
                return

            await deliver(newspaper, subscription, self.config.email)

            await state.mark_messages_processed(
                run_id,
                [(m.channel_id, m.message_id) for m in messages],
                subscription_id=subscription_id,
            )
            await state.complete_run(run_id, len(messages))

            logger.info(
                "Subscription run completed successfully",
                subscription=subscription.name,
                articles=newspaper.total_articles,
                messages=newspaper.total_messages_processed,
                llm_tokens=llm.token_tracker.total_tokens,
            )
        except Exception as e:
            logger.error(
                "Error running subscription",
                subscription=subscription.name,
                error=str(e),
                exc_info=True,
            )
            raise

    async def _resolve_window(
        self, subscription_id: str, subscription: SubscriptionConfig
    ) -> tuple[Optional[datetime], set[tuple[int, int]]]:
        """Resolve the incremental window (since_timestamp, processed ids) from state."""
        state = self._state_manager
        assert state is not None

        if self.config.state.mode != "since_last":
            logger.info("Running in full mode", subscription=subscription.name)
            return None, set()

        since_timestamp = None
        last_run = await state.get_last_successful_run(subscription_id=subscription_id)
        if last_run:
            since_timestamp = last_run[1]
            logger.info(
                "Running in incremental mode", subscription=subscription.name, since=since_timestamp
            )
        processed_ids = await state.get_processed_message_ids(subscription_id=subscription_id)
        logger.info(
            "Found previously processed messages",
            subscription=subscription.name,
            count=len(processed_ids),
        )
        return since_timestamp, processed_ids

    @staticmethod
    def _log_dry_run(subscription: SubscriptionConfig, newspaper) -> None:
        logger.warning(
            "Dry run - not delivering",
            subscription=subscription.name,
            articles=newspaper.total_articles,
            sections=[s.name for s in newspaper.sections],
        )
        for section in newspaper.sections:
            for article in section.articles:
                logger.info("Article", section=section.name, headline=article.headline)

    async def start(self) -> None:
        """Start all subscription schedulers and run until stopped."""
        await self.initialize()
        logger.info(
            "Starting daemon with subscriptions", subscription_count=len(self.config.subscriptions)
        )

        for sub_id, sub_config in self.config.subscriptions.items():
            scheduler = SubscriptionScheduler(
                subscription_id=sub_id,
                subscription_name=sub_config.name,
                schedule=sub_config.schedule,
                callback=self._make_callback(sub_id, sub_config),
            )
            self.schedulers[sub_id] = scheduler
            scheduler.start()
            logger.info(
                "Started scheduler", subscription_id=sub_id, subscription_name=sub_config.name
            )

        logger.info("All schedulers started, daemon running")
        await self._stop_event.wait()

        logger.info("Stopping daemon")
        for sub_id, scheduler in self.schedulers.items():
            logger.info("Stopping scheduler", subscription_id=sub_id)
            await scheduler.stop()
        if self._telegram_reader:
            await self._telegram_reader.__aexit__(None, None, None)
        logger.info("Daemon stopped")

    def _make_callback(self, sub_id: str, sub_config: SubscriptionConfig) -> Callable:
        async def callback(scheduled_time: str | None = None):
            await self.run_subscription(sub_id, sub_config, scheduled_time=scheduled_time)

        return callback

    def stop(self) -> None:
        """Signal the daemon to stop."""
        self._stop_event.set()

    def setup_signal_handlers(self, loop: asyncio.AbstractEventLoop) -> None:
        """Attach SIGINT/SIGTERM handlers for graceful shutdown."""

        def signal_handler():
            logger.info("Received shutdown signal, stopping daemon")
            self.stop()

        loop.add_signal_handler(signal.SIGINT, signal_handler)
        loop.add_signal_handler(signal.SIGTERM, signal_handler)
