"""CLI interface for The Evening Telegram."""

import asyncio
import logging
import sys
from pathlib import Path
from typing import Optional

import click
import structlog

from .config import Config, load_config
from .daemon import EveningTelegramDaemon, SubscriptionScheduler

logger = structlog.get_logger()

_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


@click.group()
def cli():
    """The Evening Telegram - Generate newspaper-style digests from Telegram channels."""


@cli.command()
@click.option(
    "--config",
    "-c",
    type=click.Path(exists=True, path_type=Path),
    help="Path to configuration file",
)
@click.option("-v", "--verbose", count=True, help="Increase verbosity (-v, -vv)")
def daemon(config: Optional[Path], verbose: int) -> None:
    """Run in daemon mode with scheduled subscriptions."""
    try:
        asyncio.run(_run_daemon(config, verbose))
    except KeyboardInterrupt:
        logger.warning("Interrupted by user")
        sys.exit(0)
    except Exception as e:
        logger.error("Fatal error in daemon", error=str(e), exc_info=verbose >= 2)
        sys.exit(1)


@cli.command()
@click.option(
    "--config",
    "-c",
    type=click.Path(exists=True, path_type=Path),
    help="Path to configuration file",
)
@click.option("--subscription", "-s", required=True, help="Subscription ID to run")
@click.option("--lookback", help="Override time lookback period (e.g., '24 hours', '7 days')")
@click.option("--output", "-o", type=click.Path(path_type=Path), help="Override HTML output path")
@click.option("--no-telegram", is_flag=True, help="Skip Telegram delivery")
@click.option("--no-email", is_flag=True, help="Skip email delivery")
@click.option("--dry-run", is_flag=True, help="Process but don't save or send")
@click.option("-v", "--verbose", count=True, help="Increase verbosity (-v, -vv)")
def run(
    config: Optional[Path],
    subscription: str,
    lookback: Optional[str],
    output: Optional[Path],
    no_telegram: bool,
    no_email: bool,
    dry_run: bool,
    verbose: int,
) -> None:
    """Run a specific subscription once."""
    try:
        asyncio.run(
            _run_single(
                config, subscription, lookback, output, no_telegram, no_email, dry_run, verbose
            )
        )
    except KeyboardInterrupt:
        logger.warning("Interrupted by user")
        sys.exit(1)
    except Exception as e:
        logger.error("Fatal error", error=str(e), exc_info=verbose >= 2)
        sys.exit(1)


@cli.command()
@click.option(
    "--config",
    "-c",
    type=click.Path(exists=True, path_type=Path),
    help="Path to configuration file",
)
@click.option("--dry-run", is_flag=True, help="Process but don't save or send")
@click.option("-v", "--verbose", count=True, help="Increase verbosity (-v, -vv)")
def run_all(config: Optional[Path], dry_run: bool, verbose: int) -> None:
    """Run all subscriptions once."""
    try:
        asyncio.run(_run_all(config, dry_run, verbose))
    except KeyboardInterrupt:
        logger.warning("Interrupted by user")
        sys.exit(1)
    except Exception as e:
        logger.error("Fatal error", error=str(e), exc_info=verbose >= 2)
        sys.exit(1)


@cli.command()
@click.option(
    "--config",
    "-c",
    type=click.Path(exists=True, path_type=Path),
    help="Path to configuration file",
)
def list_subscriptions(config: Optional[Path]) -> None:
    """List all configured subscriptions."""
    try:
        cfg = load_config(config, {})
        click.echo("\nConfigured Subscriptions:")
        click.echo("=" * 60)
        for sub_id, sub in cfg.subscriptions.items():
            click.echo(f"\nID: {sub_id}")
            click.echo(f"Name: {sub.name}")
            click.echo(f"Channels: {', '.join(sub.channels)}")
            click.echo(f"Default Lookback: {sub.schedule.lookback}")
            if sub.schedule.times:
                click.echo(f"Schedule: Daily at {', '.join(sub.schedule.get_time_strings())}")
            elif sub.schedule.day_of_week is not None:
                day = _WEEKDAYS[sub.schedule.day_of_week]
                click.echo(f"Schedule: Weekly on {day} at {sub.schedule.time}")
            click.echo(f"Output: {sub.output.newspaper_name}")
        click.echo("\n" + "=" * 60)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@cli.command()
@click.option(
    "--config",
    "-c",
    type=click.Path(exists=True, path_type=Path),
    help="Path to configuration file",
)
@click.option("--subscription", "-s", required=True, help="Subscription ID to test")
@click.option("--count", "-n", default=5, help="Number of next run times to show")
def test_schedule(config: Optional[Path], subscription: str, count: int) -> None:
    """Test schedule and show next execution times."""
    try:
        cfg = load_config(config, {})
        if subscription not in cfg.subscriptions:
            click.echo(f"Error: Subscription '{subscription}' not found", err=True)
            sys.exit(1)

        sub = cfg.subscriptions[subscription]
        scheduler = SubscriptionScheduler(
            subscription_id=subscription,
            subscription_name=sub.name,
            schedule=sub.schedule,
            callback=lambda: None,
        )

        click.echo(f"\nSchedule Test for: {sub.name}")
        click.echo("=" * 60)
        click.echo(f"Default Lookback: {sub.schedule.lookback}")
        if sub.schedule.times:
            click.echo(f"Daily at: {', '.join(sub.schedule.get_time_strings())}")
        elif sub.schedule.day_of_week is not None:
            click.echo(f"Weekly: {_WEEKDAYS[sub.schedule.day_of_week]} at {sub.schedule.time}")

        click.echo(f"\nNext {count} execution times:")
        click.echo("-" * 60)
        for i, (run_time, time_str) in enumerate(scheduler.get_next_n_run_times(count), 1):
            local_time = run_time.astimezone()
            lookback = (
                sub.schedule.get_lookback_for_time(time_str) if time_str else sub.schedule.lookback
            )
            click.echo(f"{i}. {local_time.strftime('%Y-%m-%d %H:%M:%S %Z')} (lookback: {lookback})")
        click.echo("=" * 60 + "\n")
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Async command implementations
# ---------------------------------------------------------------------------


async def _run_daemon(config_path: Optional[Path], verbose: int) -> None:
    cfg = _load(config_path, verbose)
    if not cfg.subscriptions:
        logger.error("No subscriptions configured")
        sys.exit(1)

    daemon_instance = EveningTelegramDaemon(cfg)
    daemon_instance.setup_signal_handlers(asyncio.get_running_loop())
    await daemon_instance.start()


async def _run_single(
    config_path: Optional[Path],
    subscription_id: str,
    lookback: Optional[str],
    output: Optional[Path],
    no_telegram: bool,
    no_email: bool,
    dry_run: bool,
    verbose: int,
) -> None:
    cfg = _load(config_path, verbose)
    if subscription_id not in cfg.subscriptions:
        logger.error("Subscription not found", subscription_id=subscription_id)
        sys.exit(1)

    sub = cfg.subscriptions[subscription_id]
    if lookback:
        sub.schedule.lookback = lookback
    if output:
        sub.output.html_path = output
    if no_telegram:
        sub.output.send_telegram = False
    if no_email:
        sub.output.send_email = False

    daemon_instance = EveningTelegramDaemon(cfg)
    await daemon_instance.initialize()
    await daemon_instance.run_subscription(subscription_id, sub, dry_run=dry_run)


async def _run_all(config_path: Optional[Path], dry_run: bool, verbose: int) -> None:
    cfg = _load(config_path, verbose)
    if not cfg.subscriptions:
        logger.error("No subscriptions configured")
        sys.exit(1)

    daemon_instance = EveningTelegramDaemon(cfg)
    await daemon_instance.initialize()
    for sub_id, sub in cfg.subscriptions.items():
        logger.info("Running subscription", subscription_id=sub_id, name=sub.name)
        try:
            await daemon_instance.run_subscription(sub_id, sub, dry_run=dry_run)
        except Exception as e:
            logger.error(
                "Failed to run subscription", subscription_id=sub_id, error=str(e), exc_info=True
            )


def _load(config_path: Optional[Path], verbose: int) -> Config:
    """Configure logging then load the configuration."""
    configure_logging(verbose)
    logger.info("Loading configuration")
    cfg = load_config(config_path, {})
    set_logging_level(cfg, verbose)
    return cfg


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def configure_logging(verbose: int) -> None:
    """Configure structlog with initial (warning-level) settings."""
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )


def set_logging_level(cfg: Config, verbose: int) -> None:
    """Set the log level from CLI flags (taking precedence) or config."""
    if verbose == 1:
        log_level = logging.INFO
    elif verbose >= 2:
        log_level = logging.DEBUG
    elif cfg.logging:
        log_level = {
            "DEBUG": logging.DEBUG,
            "INFO": logging.INFO,
            "WARNING": logging.WARNING,
            "ERROR": logging.ERROR,
        }.get(cfg.logging.level.upper(), logging.INFO)
    else:
        log_level = logging.WARNING

    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.dev.ConsoleRenderer()
            if log_level <= logging.INFO
            else structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


def main():
    """Entry point for the CLI."""
    cli()


if __name__ == "__main__":
    main()
