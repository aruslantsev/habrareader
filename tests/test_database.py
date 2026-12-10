import pytest

from sqlalchemy import select

from habrareader.data.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from habrareader.data.model import (
    Article,
    ArticleComment,
    ArticleState,
    ArticleRevision,
    ArticleStatistics,
    ArticleStatisticsRevision,
    CommentContents,
    Tag,
    article_tag_table,
)


@pytest.mark.asyncio
async def test_failed_article_is_saved():
    engine = create_database_engine("sqlite+aiosqlite:///:memory:")
    await initialize_database(engine)
    factory = create_session_factory(engine)

    article = Article(id=123)
    article.state = ArticleState(
        id=123,
        published_at=None,
        updated_at=100,
        is_success=False,
    )

    async with factory() as session:
        from habrareader.download.database_helpers import save_download

        await save_download(session, article)

    async with factory() as session:
        stored_article = await session.get(Article, 123)
        state = await session.get(ArticleState, 123)
        assert stored_article is not None
        assert state is not None
        assert state.is_success is False

    await engine.dispose()


@pytest.mark.asyncio
async def test_fresh_schema_contains_canonical_tables():
    engine = create_database_engine("sqlite+aiosqlite:///:memory:")
    await initialize_database(engine)

    async with engine.connect() as connection:
        def table_names(sync_connection):
            return sorted(
                sync_connection.dialect.get_table_names(sync_connection)
            )

        rows = await connection.run_sync(table_names)

    assert "article" in rows
    assert "article_comment" in rows
    assert "article_flow" in rows
    assert "article_hub" in rows
    assert "article_tag" in rows
    await engine.dispose()


@pytest.mark.asyncio
async def test_comment_graph_is_saved():
    engine = create_database_engine("sqlite+aiosqlite:///:memory:")
    await initialize_database(engine)
    factory = create_session_factory(engine)

    article = Article(id=321)
    article.state = ArticleState(
        id=321,
        published_at=100,
        updated_at=100,
        is_success=True,
    )
    comment = ArticleComment(
        id=654,
        article_id=321,
        time_published=100,
    )
    comment.contents = CommentContents(
        comment_id=654,
        score=1,
        votes_count=2,
        message="Test comment",
        author_id=0,
    )

    async with factory() as session:
        from habrareader.download.database_helpers import save_download

        await save_download(session, article, [comment])

    async with factory() as session:
        result = await session.execute(
            select(ArticleComment).where(ArticleComment.article_id == 321)
        )
        stored = result.scalar_one()
        assert stored.id == 654

    await engine.dispose()


@pytest.mark.asyncio
async def test_existing_tag_is_reused():
    engine = create_database_engine("sqlite+aiosqlite:///:memory:")
    await initialize_database(engine)
    factory = create_session_factory(engine)

    article = Article(id=322)
    article.state = ArticleState(
        id=322,
        published_at=100,
        updated_at=100,
        is_success=True,
    )

    async with factory() as session:
        existing = Tag(title_html="Python")
        session.add(existing)
        await session.commit()

    article.tags = [Tag(title_html="Python")]

    async with factory() as session:
        from habrareader.download.database_helpers import save_download

        await save_download(session, article)

    async with factory() as session:
        result = await session.execute(
            select(Tag).where(Tag.title_html == "Python")
        )
        assert result.scalar_one().id is not None

    await engine.dispose()


@pytest.mark.asyncio
async def test_lone_surrogates_are_sanitized():
    engine = create_database_engine("sqlite+aiosqlite:///:memory:")
    await initialize_database(engine)
    factory = create_session_factory(engine)

    article = Article(
        id=323,
        title="valid \ud800 title",
        text_html="valid \ud800 text",
    )
    article.tags = [Tag(title_html="tag \ud800 value")]

    async with factory() as session:
        from habrareader.download.database_helpers import save_download

        await save_download(session, article)

    async with factory() as session:
        stored = await session.get(Article, 323)
        assert stored is not None
        assert stored.title == "valid ? title"
        assert stored.text_html == "valid ? text"

        result = await session.execute(
            select(Tag).where(Tag.title_html == "tag ? value")
        )
        assert result.scalar_one_or_none() is not None

    await engine.dispose()


@pytest.mark.asyncio
async def test_duplicate_tags_are_saved_once():
    engine = create_database_engine("sqlite+aiosqlite:///:memory:")
    await initialize_database(engine)
    factory = create_session_factory(engine)

    article = Article(id=324)
    article.tags = [
        Tag(title_html="Python"),
        Tag(title_html="Python"),
    ]

    async with factory() as session:
        from habrareader.download.database_helpers import save_download

        await save_download(session, article)

    async with factory() as session:
        result = await session.execute(
            select(Tag)
            .join(article_tag_table)
            .where(article_tag_table.c.article_id == 324)
        )
        tags = result.scalars().all()
        assert len(tags) == 1
        assert tags[0].title_html == "Python"

    await engine.dispose()


@pytest.mark.asyncio
async def test_unchanged_article_creates_no_duplicate_revision():
    engine = create_database_engine("sqlite+aiosqlite:///:memory:")
    await initialize_database(engine)
    factory = create_session_factory(engine)

    article = Article(
        id=325,
        title="Title",
        text_html="<p>Text</p>",
    )
    article.state = ArticleState(
        id=325,
        published_at=100,
        updated_at=100,
        is_success=True,
        status="success",
    )

    async with factory() as session:
        from habrareader.download.database_helpers import save_download

        await save_download(session, article)

    async with factory() as session:
        await save_download(session, article)

    async with factory() as session:
        result = await session.execute(
            select(ArticleRevision).where(
                ArticleRevision.article_id == 325
            )
        )
        assert len(result.scalars().all()) == 1

    await engine.dispose()


@pytest.mark.asyncio
async def test_changed_article_and_statistics_create_revisions():
    engine = create_database_engine("sqlite+aiosqlite:///:memory:")
    await initialize_database(engine)
    factory = create_session_factory(engine)

    article = Article(id=326, title="Old", text_html="<p>Old</p>")
    article.state = ArticleState(
        id=326,
        published_at=100,
        updated_at=100,
        is_success=True,
        status="success",
    )
    article.statistics = ArticleStatistics(
        id=326,
        num_comments=1,
        num_readings=10,
        score=5,
        votes=7,
        votes_positive=6,
        votes_negative=1,
    )

    async with factory() as session:
        from habrareader.download.database_helpers import save_download

        await save_download(session, article)

    article.title = "New"
    article.text_html = "<p>New</p>"
    assert article.state is not None
    assert article.statistics is not None
    article.state.updated_at = 200
    article.statistics.num_readings = 20

    async with factory() as session:
        await save_download(session, article)

    async with factory() as session:
        revisions = await session.execute(
            select(ArticleRevision).where(ArticleRevision.article_id == 326)
        )
        assert len(revisions.scalars().all()) == 2

        statistics = await session.execute(
            select(ArticleStatisticsRevision).where(
                ArticleStatisticsRevision.article_id == 326
            )
        )
        assert len(statistics.scalars().all()) == 2

    await engine.dispose()


@pytest.mark.asyncio
async def test_unavailable_refresh_preserves_article_content():
    engine = create_database_engine("sqlite+aiosqlite:///:memory:")
    await initialize_database(engine)
    factory = create_session_factory(engine)

    article = Article(id=327, title="Kept", text_html="<p>Original</p>")
    article.state = ArticleState(
        id=327,
        published_at=100,
        updated_at=100,
        is_success=True,
        status="success",
    )

    async with factory() as session:
        from habrareader.download.database_helpers import save_download

        await save_download(session, article)

    unavailable = Article(id=327)
    unavailable.state = ArticleState(
        id=327,
        published_at=None,
        updated_at=200,
        is_success=False,
        status="hidden",
    )

    async with factory() as session:
        await save_download(session, unavailable)

    async with factory() as session:
        stored = await session.get(Article, 327)
        state = await session.get(ArticleState, 327)
        assert stored is not None
        assert state is not None
        assert stored.title == "Kept"
        assert stored.text_html == "<p>Original</p>"
        assert state.status == "hidden"

    await engine.dispose()
