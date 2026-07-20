"""Output rendering (HTML/email) and the delivery dispatcher."""

from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import aiosmtplib
import structlog
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .config import EmailConfig, SubscriptionConfig
from .models import Newspaper
from .telegram import send_telegram_report

logger = structlog.get_logger(__name__)

_TEMPLATE_DIR = Path(__file__).parent / "templates"


def _resolve_template(template: str) -> tuple[list[Path], str]:
    """Resolve a template name/path to (loader search paths, template filename).

    Accepts a builtin name (``"newspaper"`` -> ``newspaper.html`` in the package
    templates dir) or a path to an external ``.html`` file (its directory is
    searched first, with the package dir as fallback for includes/inheritance).
    """
    candidate = Path(template).expanduser()
    if candidate.suffix and candidate.exists():
        return [candidate.parent, _TEMPLATE_DIR], candidate.name
    name = template if template.endswith(".html") else f"{template}.html"
    return [_TEMPLATE_DIR], name


def render_html(
    newspaper: Newspaper,
    channels: list[dict[str, str]],
    timezone: str = "local",
    template: str = "newspaper",
) -> str:
    """Render the newspaper HTML from the selected Jinja template."""
    search_paths, template_name = _resolve_template(template)
    env = Environment(
        loader=FileSystemLoader(search_paths),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["to_tz"] = lambda dt: _to_timezone(dt, timezone)
    env.filters["strftime"] = lambda dt, fmt: dt.strftime(fmt)

    return env.get_template(template_name).render(
        newspaper=newspaper,
        language=newspaper.language,
        channels=channels,
        timezone=timezone,
    )


def save_html(
    newspaper: Newspaper,
    output_path: Path,
    channels: list[dict[str, str]],
    timezone: str = "local",
    template: str = "newspaper",
) -> tuple[str, str]:
    """Render and write the newspaper HTML. Returns ``(path, html_content)``."""
    html_content = render_html(newspaper, channels, timezone, template)

    output_path = Path(output_path).expanduser()
    if "%" in str(output_path):
        output_path = Path(newspaper.edition_date.strftime(str(output_path)))
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html_content)

    logger.info("Generated HTML report", path=str(output_path))
    return str(output_path), html_content


def _to_timezone(dt: datetime, tz: str) -> datetime:
    return dt.astimezone() if tz == "local" else dt.astimezone(ZoneInfo(tz))


async def deliver(
    newspaper: Newspaper,
    subscription: SubscriptionConfig,
    global_email: Optional[EmailConfig],
) -> None:
    """Deliver a newspaper via the channels enabled in the subscription output."""
    output = subscription.output
    channel_info = [{"username": ch, "title": ch} for ch in subscription.channels]

    html_path = ""
    html_content = ""
    if output.save_html:
        html_path, html_content = save_html(
            newspaper, output.html_path, channel_info, output.timezone, output.template
        )

    if (
        output.send_telegram
        and output.telegram
        and output.telegram.bot_token
        and output.telegram.chat_id
    ):
        logger.info("Sending to Telegram")
        await send_telegram_report(
            newspaper=newspaper,
            bot_token=output.telegram.bot_token,
            chat_id=output.telegram.chat_id,
            html_path=html_path or None,
        )

    if output.send_email:
        email_config = _resolve_email_config(subscription, global_email)
        if email_config:
            if not html_content:
                html_content = render_html(
                    newspaper, channel_info, output.timezone, output.template
                )
            logger.info("Sending email")
            await send_email_report(newspaper, html_content, email_config)


def _resolve_email_config(
    subscription: SubscriptionConfig, global_email: Optional[EmailConfig]
) -> Optional[EmailConfig]:
    """Merge subscription-level email overrides onto the global SMTP config."""
    sub_email = subscription.output.email
    if sub_email and global_email:
        return EmailConfig(
            smtp_host=global_email.smtp_host,
            smtp_port=global_email.smtp_port,
            smtp_user=global_email.smtp_user,
            smtp_password=global_email.smtp_password,
            use_tls=global_email.use_tls,
            to=sub_email.to,
            from_address=sub_email.from_address or global_email.from_address,
            from_name=sub_email.from_name or global_email.from_name,
        )
    return global_email


async def send_email_report(newspaper: Newspaper, html_content: str, config: EmailConfig) -> None:
    """Send the newspaper as a multipart (text + HTML) email."""
    subject = f"{newspaper.title} - {newspaper.edition_date.strftime('%B %d, %Y')}"

    message = MIMEMultipart("alternative")
    message["Subject"] = subject
    message["From"] = f"{config.from_name} <{config.from_address}>"
    message["To"] = ", ".join(config.to)
    message.attach(MIMEText(_text_version(newspaper), "plain", "utf-8"))
    message.attach(MIMEText(html_content, "html", "utf-8"))

    try:
        await aiosmtplib.send(
            message,
            hostname=config.smtp_host,
            port=config.smtp_port,
            username=config.smtp_user,
            password=config.smtp_password,
            start_tls=config.use_tls,
        )
        logger.info("Successfully sent email report", recipients=config.to)
    except Exception as e:
        logger.error("Failed to send email report", error=str(e), error_type=type(e).__name__)
        raise


def _text_version(newspaper: Newspaper) -> str:
    """Plain-text fallback body for the email."""
    lines = [
        newspaper.title,
        newspaper.tagline,
        newspaper.edition_date.strftime("%B %d, %Y"),
        "",
        "=" * 60,
        "",
    ]
    for section in newspaper.sections:
        lines += [f"\n{section.name}", "-" * len(section.name), ""]
        for article in section.articles:
            lines.append(f"• {article.headline}")
            if article.subheadline:
                lines.append(f"  {article.subheadline}")
            lines.append("")
    lines += [
        "=" * 60,
        "",
        f"{newspaper.total_articles} articles from {newspaper.total_channels} channels",
        "",
        "This is a plain text version. View the HTML version for the complete experience.",
    ]
    return "\n".join(lines)
