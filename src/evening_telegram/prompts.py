"""Prompt construction.

All instructional prompt text lives in the Jinja templates under ``prompts/``.
Each builder renders the system prompt from a template and pairs it with a user
message containing the (data-only) serialized messages, returning the
``[{system}, {user}]`` list the LLM API expects.
"""

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .models import ArticleType, SourceMessage

CANDIDATE_SECTIONS = [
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

_env = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "prompts"),
    autoescape=select_autoescape(enabled_extensions=(), default=False),
    trim_blocks=True,
    lstrip_blocks=True,
)


def _render(template: str, **context) -> str:
    return _env.get_template(template).render(**context).strip()


def _numbered_messages(messages: list[SourceMessage]) -> str:
    """Serialize messages as ``[i] channel: text`` (truncated to 500 chars)."""
    lines = []
    for i, msg in enumerate(messages, 1):
        suffix = "..." if len(msg.text) > 500 else ""
        lines.append(f"[{i}] {msg.channel_title}: {msg.text[:500]}{suffix}")
    return "\n\n".join(lines)


def filter_prompt(messages: list[SourceMessage]) -> list[dict[str, str]]:
    """Content-filter prompt: classify each message as legitimate or trash."""
    return [
        {"role": "system", "content": _render("filter.jinja")},
        {"role": "user", "content": f"Messages to classify:\n\n{_numbered_messages(messages)}"},
    ]


def cluster_prompt(
    messages: list[SourceMessage], sections: list[str] | None = None
) -> list[dict[str, str]]:
    """Deduplication and clustering prompt."""
    system = _render("cluster.jinja", sections=sections or CANDIDATE_SECTIONS)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": f"News items to cluster:\n\n{_numbered_messages(messages)}"},
    ]


def merge_prompt(cluster_summaries: list[dict[str, str]]) -> list[dict[str, str]]:
    """Cross-batch cluster-merging prompt."""
    summaries_text = "\n\n".join(
        f"[{cs['cluster_id']}] Section: {cs['section']}, Type: {cs['type']}\n"
        f"Summary: {cs['summary']}"
        for cs in cluster_summaries
    )
    return [
        {"role": "system", "content": _render("merge.jinja")},
        {"role": "user", "content": f"Topic summaries:\n\n{summaries_text}"},
    ]


def article_prompt(
    cluster_messages: list[SourceMessage],
    article_type: ArticleType,
    section: str,
    language: str,
    newspaper_name: str,
    topic_summary: str,
) -> list[dict[str, str]]:
    """Article generation prompt, varying by article type."""
    sources_text = "\n\n".join(
        f"[Source {i}] {msg.channel_title} ({msg.timestamp.strftime('%Y-%m-%d %H:%M')}): {msg.text}"
        for i, msg in enumerate(cluster_messages, 1)
    )
    system = _render(
        "article.jinja",
        article_type=article_type.name,
        section=section,
        language=language,
        newspaper_name=newspaper_name,
        topic_summary=topic_summary,
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": f"SOURCE MATERIAL:\n\n{sources_text}"},
    ]
