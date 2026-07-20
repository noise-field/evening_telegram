"""Processing pipeline: filter -> cluster -> generate articles -> assemble newspaper."""

import re
import uuid
from datetime import datetime, timezone

import structlog

from . import prompts
from .config import SubscriptionConfig
from .llm import LLMClient
from .models import (
    Article,
    ArticleResponse,
    ArticleType,
    ClusteringResponse,
    ContentFilterResponse,
    MergeResponse,
    MessageCluster,
    Newspaper,
    NewspaperSection,
    SourceMessage,
)

logger = structlog.get_logger(__name__)


async def build_newspaper(
    messages: list[SourceMessage],
    subscription: SubscriptionConfig,
    llm: LLMClient,
    period_start: datetime,
    period_end: datetime,
) -> Newspaper:
    """Run the full pipeline and assemble a :class:`Newspaper`.

    Token totals are read from ``llm.token_tracker`` after generation completes.
    """
    processing = subscription.processing or _default_processing()
    output = subscription.output

    legitimate, _trash = await filter_messages(messages, llm, processing.clustering_batch_size)
    if not legitimate:
        logger.warning("No legitimate messages after filtering")

    clusters = await deduplicate_and_cluster(
        legitimate, llm, processing.clustering_batch_size, output.sections
    )

    significant = [c for c in clusters if c.source_count >= processing.min_sources_for_article]
    briefs = [c for c in clusters if c.source_count < processing.min_sources_for_article]
    logger.info("Filtered clusters", significant=len(significant), brief=len(briefs))

    articles: list[Article] = []
    for cluster in significant:
        if article := await generate_article(cluster, output.language, output.newspaper_name, llm):
            articles.append(article)
    for cluster in briefs:
        cluster.suggested_type = ArticleType.BRIEF
        cluster.suggested_section = "In Brief"
        if article := await generate_article(cluster, output.language, output.newspaper_name, llm):
            articles.append(article)
    logger.info("Generated articles", count=len(articles))

    sections = _assemble_sections(articles, output.sections)

    return Newspaper(
        edition_id=str(uuid.uuid4()),
        title=output.newspaper_name,
        tagline=output.tagline,
        edition_date=datetime.now(timezone.utc),
        period_start=period_start,
        period_end=period_end,
        language=output.language,
        sections=sections,
        total_messages_processed=len(messages),
        total_channels=len(set(m.channel_id for m in messages)),
        token_usage=llm.token_tracker.to_dict(),
    )


def _default_processing():
    from .config import ProcessingConfig

    return ProcessingConfig()


def _assemble_sections(articles: list[Article], section_order: list[str]) -> list[NewspaperSection]:
    """Group articles into sections, honoring the configured section order."""
    grouped: dict[str, list[Article]] = {}
    for article in articles:
        grouped.setdefault(article.section, []).append(article)

    sections: list[NewspaperSection] = []
    for idx, name in enumerate(section_order):
        if name in grouped:
            sections.append(NewspaperSection(name=name, articles=grouped[name], order=idx))

    # Append any sections the LLM invented that aren't in the configured order.
    for name, section_articles in grouped.items():
        if name not in section_order:
            sections.append(
                NewspaperSection(name=name, articles=section_articles, order=len(sections))
            )
    return sections


# ---------------------------------------------------------------------------
# Content filtering
# ---------------------------------------------------------------------------


async def filter_messages(
    messages: list[SourceMessage],
    llm: LLMClient,
    batch_size: int = 100,
) -> tuple[list[SourceMessage], list[SourceMessage]]:
    """Split messages into (legitimate, trash) using the LLM content filter."""
    if not messages:
        return [], []

    logger.info("Filtering messages", count=len(messages))
    legitimate: list[SourceMessage] = []
    trash: list[SourceMessage] = []

    for batch in _batched(messages, batch_size):
        try:
            batch_legit, batch_trash = await _filter_batch(batch, llm)
            legitimate.extend(batch_legit)
            trash.extend(batch_trash)
        except Exception as e:
            logger.error("Failed to filter batch, keeping all messages", error=str(e))
            legitimate.extend(batch)  # On error, keep content rather than lose it.

    logger.info(
        "Filtering complete",
        legitimate=len(legitimate),
        trash=len(trash),
        trash_percentage=round(len(trash) / len(messages) * 100, 1) if messages else 0,
    )
    return legitimate, trash


async def _filter_batch(
    messages: list[SourceMessage], llm: LLMClient
) -> tuple[list[SourceMessage], list[SourceMessage]]:
    response = await llm.complete_json(prompts.filter_prompt(messages), ContentFilterResponse)
    legitimate_ids = set(response.legitimate)
    trash_ids = set(response.trash)

    legitimate: list[SourceMessage] = []
    trash: list[SourceMessage] = []
    for idx, msg in enumerate(messages, 1):
        if idx in trash_ids:
            trash.append(msg)
        else:
            # Unclassified messages default to legitimate to avoid dropping content.
            if idx not in legitimate_ids:
                logger.warning(
                    "Message not classified by LLM, keeping as legitimate",
                    message_id=msg.message_id,
                    channel=msg.channel_title,
                )
            legitimate.append(msg)
    return legitimate, trash


# ---------------------------------------------------------------------------
# Deduplication and clustering
# ---------------------------------------------------------------------------


async def deduplicate_and_cluster(
    messages: list[SourceMessage],
    llm: LLMClient,
    batch_size: int = 50,
    sections: list[str] | None = None,
) -> list[MessageCluster]:
    """Cluster messages into topics; batches large volumes and merges across batches."""
    if not messages:
        return []

    logger.info("Clustering messages", count=len(messages))
    batches = _batched(messages, batch_size)

    if len(batches) == 1:
        clusters = await _cluster_batch(messages, llm, sections)
    else:
        logger.info("Processing batches", batch_count=len(batches), batch_size=batch_size)
        clusters = []
        for batch_idx, batch in enumerate(batches):
            batch_clusters = await _cluster_batch(batch, llm, sections)
            for cluster in batch_clusters:
                cluster.cluster_id = f"batch{batch_idx}_{cluster.cluster_id}"
            clusters.extend(batch_clusters)
        logger.info("Merging clusters across batches...")
        clusters = await _merge_clusters(clusters, llm)

    logger.info("Created clusters", count=len(clusters))
    return clusters


async def _cluster_batch(
    messages: list[SourceMessage], llm: LLMClient, sections: list[str] | None
) -> list[MessageCluster]:
    try:
        response = await llm.complete_json(
            prompts.cluster_prompt(messages, sections), ClusteringResponse
        )
    except Exception as e:
        logger.error("Failed to cluster messages", error=str(e))
        return _fallback_clusters(messages)

    clusters = []
    for topic in response.topics:
        if cluster := _cluster_from_topic(topic, messages):
            clusters.append(cluster)
    return clusters


async def _merge_clusters(clusters: list[MessageCluster], llm: LLMClient) -> list[MessageCluster]:
    summaries = [
        {
            "cluster_id": c.cluster_id,
            "summary": c.topic_summary,
            "section": c.suggested_section,
            "type": c.suggested_type.value,
        }
        for c in clusters
    ]

    try:
        response = await llm.complete_json(prompts.merge_prompt(summaries), MergeResponse)
    except Exception as e:
        logger.warning("Failed to merge clusters, using unmerged clusters", error=str(e))
        return clusters

    cluster_map = {c.cluster_id: c for c in clusters}
    result: list[MessageCluster] = []

    for merge in response.merges:
        if merge.keep not in cluster_map:
            continue
        main = cluster_map[merge.keep]
        for merge_id in merge.merge_into_it:
            if merge_id in cluster_map:
                main.messages.extend(cluster_map[merge_id].messages)
        main.topic_summary = merge.combined_summary or main.topic_summary
        result.append(main)

    for cluster_id in response.unchanged:
        if cluster_id in cluster_map:
            result.append(cluster_map[cluster_id])

    return result


def _cluster_from_topic(topic, messages: list[SourceMessage]) -> MessageCluster | None:
    """Build a MessageCluster from a clustering-response topic (1-indexed ids)."""
    cluster_messages = [messages[i - 1] for i in topic.message_ids if 1 <= i <= len(messages)]
    if not cluster_messages:
        return None

    try:
        article_type = ArticleType[topic.article_type.upper()]
    except KeyError:
        article_type = ArticleType.HARD_NEWS

    return MessageCluster(
        cluster_id=topic.topic_id or f"topic_{id(topic)}",
        messages=cluster_messages,
        topic_summary=topic.summary,
        suggested_section=topic.section or "In Brief",
        suggested_type=article_type,
    )


def _fallback_clusters(messages: list[SourceMessage]) -> list[MessageCluster]:
    """One-cluster-per-message fallback when LLM clustering fails."""
    logger.warning("Creating fallback clusters (one per message)")
    return [
        MessageCluster(
            cluster_id=f"fallback_{idx}",
            messages=[message],
            topic_summary=message.text[:100],
            suggested_section="In Brief",
            suggested_type=ArticleType.BRIEF,
        )
        for idx, message in enumerate(messages)
    ]


# ---------------------------------------------------------------------------
# Article generation
# ---------------------------------------------------------------------------


async def generate_article(
    cluster: MessageCluster,
    language: str,
    newspaper_name: str,
    llm: LLMClient,
) -> Article | None:
    """Generate a newspaper article from a message cluster."""
    logger.info(
        "Generating article",
        article_type=cluster.suggested_type.value,
        topic=cluster.topic_summary,
    )

    prompt = prompts.article_prompt(
        cluster_messages=cluster.messages,
        article_type=cluster.suggested_type,
        section=cluster.suggested_section,
        language=language,
        newspaper_name=newspaper_name,
        topic_summary=cluster.topic_summary,
    )

    try:
        response = await llm.complete_json(prompt, ArticleResponse)
    except Exception as e:
        logger.error("Failed to generate article", cluster_id=cluster.cluster_id, error=str(e))
        return None

    if not response.body:
        logger.warning("Empty article body", cluster_id=cluster.cluster_id)
        return None

    body = _make_sources_clickable(response.body, cluster.messages)

    article = Article(
        article_id=str(uuid.uuid4()),
        headline=response.headline,
        subheadline=response.subheadline,
        body=body,
        article_type=cluster.suggested_type,
        section=cluster.suggested_section,
        source_clusters=[cluster],
        stance_summary=response.stance_summary,
        generated_at=datetime.now(),
    )
    logger.info("Generated article", headline=response.headline)
    return article


def _make_sources_clickable(body: str, sources: list[SourceMessage]) -> str:
    """Turn ``[Source: Channel Name]`` citations into links to the source message."""
    channel_links: dict[str, str] = {}
    for source in sources:
        channel_links.setdefault(source.channel_title, source.telegram_link)

    for channel_title, message_url in channel_links.items():
        pattern = rf"\[Source:\s*{re.escape(channel_title)}\]"
        replacement = (
            f'<a href="{message_url}" target="_blank" rel="noopener" '
            f'style="color: #326891; text-decoration: none; '
            f'border-bottom: 1px dotted #326891;">[Source: {channel_title}]</a>'
        )
        body = re.sub(pattern, replacement, body, flags=re.IGNORECASE)
    return body


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _batched(items: list, size: int) -> list[list]:
    return [items[i : i + size] for i in range(0, len(items), size)]
