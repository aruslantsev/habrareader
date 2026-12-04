from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from habrareader.data.model import Article, ArticleComment, Tag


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


async def save_download(
    session: AsyncSession,
    article: Article,
    comments: list[ArticleComment] | None = None,
) -> None:
    _sanitize_strings(article)
    if comments is not None:
        _sanitize_strings(comments)

    source_tags = list(article.tags)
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
