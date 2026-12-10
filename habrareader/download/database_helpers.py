import datetime
import json

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from habrareader.data.model import (
    Article,
    ArticleComment,
    ArticleRevision,
    ArticleState,
    ArticleStatisticsRevision,
    Tag,
)


def _sanitize_text(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return value.encode("utf-8", "replace").decode("utf-8")
    return value


def _sanitize_strings(value, seen: set[int] | None = None) -> None:
    if seen is None:
        seen = set()

    if isinstance(value, str):
        return

    if isinstance(value, (list, tuple, set)):
        identity = id(value)
        if identity in seen:
            return
        seen.add(identity)
        for item in value:
            _sanitize_strings(item, seen)
        return

    if isinstance(value, dict):
        identity = id(value)
        if identity in seen:
            return
        seen.add(identity)
        for key, item in value.items():
            _sanitize_strings(item, seen)
        return

    if value is None or isinstance(value, (int, float, bool)):
        return

    identity = id(value)
    if identity in seen:
        return
    seen.add(identity)

    for name, item in list(vars(value).items())[:]:
        if name == "_sa_instance_state":
            continue
        if isinstance(item, str):
            setattr(value, name, _sanitize_text(item))
        else:
            _sanitize_strings(item, seen)


def _article_snapshot(article: Article) -> str:
    author = article.author
    snapshot = {
        "language": article.language,
        "title": article.title,
        "text_html": article.text_html,
        "lead_data": article.lead_data,
        "is_corporative": article.is_corporative,
        "is_translation": article.is_translation,
        "original_url": article.original_url,
        "author": None if author is None else {
            "id": author.id,
            "alias": author.alias,
            "full_name": author.full_name,
        },
        "hubs": sorted([
            {
                "id": hub.id,
                "alias": hub.alias,
                "type": hub.type,
                "title": hub.title,
                "title_html": hub.title_html,
            }
            for hub in article.hubs
        ], key=lambda item: item["id"]),
        "flows": sorted([
            {
                "id": flow.id,
                "alias": flow.alias,
                "title": flow.title,
                "title_html": flow.title_html,
            }
            for flow in article.flows
        ], key=lambda item: item["id"]),
        "tags": sorted({tag.title_html for tag in article.tags}),
    }
    return json.dumps(snapshot, ensure_ascii=False, sort_keys=True)


async def save_download(
    session: AsyncSession,
    article: Article,
    comments: list[ArticleComment] | None = None,
) -> None:
    _sanitize_strings(article)
    if comments is not None:
        _sanitize_strings(comments)

    state = article.state
    if state is not None and not state.is_success:
        merged_article = await session.get(Article, article.id)
        if merged_article is None:
            merged_article = Article(id=article.id)
            session.add(merged_article)
            await session.flush()

        merged_state = await session.get(ArticleState, article.id)
        if merged_state is None:
            merged_state = ArticleState(
                id=article.id,
                published_at=(state.published_at if state else None),
                updated_at=(state.updated_at if state else 0),
                is_success=False,
                status=(state.status if state else "fetch_failed"),
            )
            session.add(merged_state)
        else:
            merged_state.updated_at = (
                state.updated_at
                if state
                else merged_state.updated_at
            )
            merged_state.is_success = False
            merged_state.status = state.status if state else "fetch_failed"
            if state is not None and state.published_at is not None:
                merged_state.published_at = state.published_at

        await session.commit()
        return

    source_tags = list(article.tags)
    snapshot = _article_snapshot(article)
    source_statistics = article.statistics

    article.tags = []
    merged = await session.merge(article)

    merged_tags = []
    seen_titles = set()
    for tag in source_tags:
        if tag.title_html in seen_titles:
            continue
        seen_titles.add(tag.title_html)

        result = await session.execute(
            select(Tag).where(Tag.title_html == tag.title_html)
        )
        existing = result.scalar_one_or_none()
        merged_tags.append(existing or Tag(title_html=tag.title_html))
    merged.tags = merged_tags

    captured_at = (
        state.updated_at
        if state is not None
        else int(datetime.datetime.now().timestamp())
    )

    latest_revision = await session.execute(
        select(ArticleRevision)
        .where(ArticleRevision.article_id == merged.id)
        .order_by(ArticleRevision.id.desc())
        .limit(1)
    )
    latest = latest_revision.scalar_one_or_none()
    if latest is None or latest.snapshot != snapshot:
        session.add(ArticleRevision(
            article_id=merged.id,
            captured_at=captured_at,
            snapshot=snapshot,
        ))

    if source_statistics is not None:
        latest_statistics = await session.execute(
            select(ArticleStatisticsRevision)
            .where(ArticleStatisticsRevision.article_id == merged.id)
            .order_by(ArticleStatisticsRevision.id.desc())
            .limit(1)
        )
        previous = latest_statistics.scalar_one_or_none()
        values = (
            source_statistics.num_comments,
            source_statistics.num_readings,
            source_statistics.score,
            source_statistics.votes,
            source_statistics.votes_positive,
            source_statistics.votes_negative,
        )
        previous_values = None if previous is None else (
            previous.num_comments,
            previous.num_readings,
            previous.score,
            previous.votes,
            previous.votes_positive,
            previous.votes_negative,
        )
        if previous_values != values:
            session.add(ArticleStatisticsRevision(
                article_id=merged.id,
                captured_at=captured_at,
                num_comments=source_statistics.num_comments,
                num_readings=source_statistics.num_readings,
                score=source_statistics.score,
                votes=source_statistics.votes,
                votes_positive=source_statistics.votes_positive,
                votes_negative=source_statistics.votes_negative,
            ))

    if comments is not None:
        delete_statement = delete(ArticleComment).where(
            ArticleComment.article_id == merged.id
        )
        await session.execute(delete_statement)
        await session.flush()

        for comment in comments:
            comment.article_id = merged.id
            await session.merge(comment)

    await session.commit()
