import asyncio
from argparse import ArgumentParser
from datetime import datetime, timezone

from sqlalchemy import select

from habrareader.data.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from habrareader.data.model import Article, ArticleState
from habrareader.download.article import get_article, get_latest_id
from habrareader.download.client import HabrClient
from habrareader.download.comment import get_article_comments
from habrareader.download.database_helpers import save_download


async def fetch_one(
    article_id: int,
    client: HabrClient,
):
    article = await get_article(article_id, client)
    comments = None
    if article.state is not None and article.state.is_success:
        comments = await get_article_comments(article_id, client)
    return article, comments


async def run(
    only_missing: bool,
    start_id: int | None,
    end_id: int | None,
    reverse: bool,
    *,
    refresh: bool = False,
    published_after: str | None = None,
    published_before: str | None = None,
    requests_per_second: float = 5.0,
    concurrency: int = 10,
):
    if requests_per_second <= 0:
        raise ValueError("requests_per_second must be positive")
    if concurrency <= 0:
        raise ValueError("concurrency must be positive")
    if refresh and only_missing:
        raise ValueError("refresh and only_missing are mutually exclusive")
    if start_id is not None and start_id < 1:
        raise ValueError("start_id must be positive")
    if end_id is not None and end_id < 1:
        raise ValueError("end_id must be positive")
    if start_id is not None and end_id is not None:
        if start_id > end_id:
            raise ValueError("start_id must not exceed end_id")

    after_timestamp = None
    before_timestamp = None
    if published_after:
        after_timestamp = int(datetime.strptime(
            published_after,
            "%Y%m%d",
        ).replace(tzinfo=timezone.utc).timestamp())
    if published_before:
        before_date = datetime.strptime(published_before, "%Y%m%d")
        before_timestamp = int(before_date.replace(
            tzinfo=timezone.utc,
        ).timestamp()) + 86400

    engine = create_database_engine()
    await initialize_database(engine)
    session_factory = create_session_factory(engine)

    async with session_factory() as session:
        all_articles = await session.execute(select(Article.id))
        existing_ids = {row[0] for row in all_articles.all()}

        successful_result = await session.execute(
            select(Article.id)
            .join(ArticleState)
            .where(ArticleState.is_success.is_(True))
        )
        successful_ids = {row[0] for row in successful_result.all()}

        processed_result = await session.execute(
            select(Article.id, ArticleState.published_at)
            .join(ArticleState)
            .where(ArticleState.published_at.is_not(None))
        )
        processed_ids = set()
        for article_id, published_at in processed_result.all():
            if start_id is not None and article_id < start_id:
                continue
            if end_id is not None and article_id > end_id:
                continue
            if published_at is None:
                continue
            if (
                after_timestamp is not None
                and published_at < after_timestamp
            ):
                continue
            if (
                before_timestamp is not None
                and published_at >= before_timestamp
            ):
                continue
            processed_ids.add(article_id)

        client = HabrClient(
            requests_per_second=requests_per_second,
            concurrency=concurrency,
        )
        try:
            ids: set[int] = set()

            if published_after or published_before:
                ids.update(processed_ids)

                if published_after and not published_before:
                    if start_id is not None:
                        scan_start = start_id
                    else:
                        latest_processed = max(existing_ids, default=0)
                        scan_start = latest_processed + 1
                    scan_end = end_id
                    if scan_end is None:
                        scan_end = await get_latest_id(client)
                    if scan_end >= scan_start:
                        ids.update(range(scan_start, scan_end + 1))
            else:
                if start_id is None:
                    if only_missing:
                        start_id = 1
                    elif refresh:
                        start_id = 1
                    else:
                        latest = max(existing_ids, default=0)
                        start_id = latest + 1

                if end_id is None:
                    if only_missing:
                        result = await session.execute(
                            select(Article.id)
                            .order_by(Article.id.desc())
                            .limit(1)
                        )
                        end_id = result.scalar_one_or_none() or 0
                    else:
                        end_id = await get_latest_id(client)

                if end_id >= start_id:
                    ids.update(range(start_id, end_id + 1))

            if end_id is not None:
                ids = {
                    article_id
                    for article_id in ids
                    if start_id is None or article_id >= start_id
                }
                ids = {
                    article_id
                    for article_id in ids
                    if article_id <= end_id
                }

            if not refresh:
                if only_missing:
                    ids = {
                        article_id
                        for article_id in ids
                        if article_id not in successful_ids
                    }
                else:
                    ids = {
                        article_id
                        for article_id in ids
                        if article_id not in existing_ids
                    }

            if not ids:
                print("No articles to process")
                await client.close()
                await engine.dispose()
                return

            ordered_ids = sorted(ids, reverse=reverse)
            print(f"Processing {len(ordered_ids)} article IDs")

            batch_size = max(concurrency * 2, 1)
            for offset in range(0, len(ordered_ids), batch_size):
                batch = ordered_ids[offset:offset + batch_size]
                labels = ", ".join(f"#{article_id}" for article_id in batch)
                print("Downloading:", labels)
                tasks = (
                    fetch_one(article_id, client)
                    for article_id in batch
                )
                results = await asyncio.gather(*tasks)

                for article, comments in results:
                    article_id = article.id
                    if (
                        (published_after or published_before)
                        and article_id not in processed_ids
                    ):
                        if (
                            article.state is None
                            or not article.state.is_success
                        ):
                            continue
                        published_at = article.state.published_at
                        if published_at is None:
                            continue
                        if (
                            after_timestamp is not None
                            and published_at < after_timestamp
                        ):
                            continue
                        if (
                            before_timestamp is not None
                            and published_at >= before_timestamp
                        ):
                            continue
                    if (
                        article.state is not None
                        and article.state.is_success
                    ):
                        print(f"#{article_id}: Success")
                    else:
                        print(f"#{article_id}: Failed")
                    async with session_factory() as write_session:
                        await save_download(
                            write_session,
                            article,
                            comments,
                        )
        finally:
            await client.close()

    await engine.dispose()


def main():
    parser = ArgumentParser()
    parser.add_argument("--start-id", type=int, default=None)
    parser.add_argument("--end-id", type=int, default=None)
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument("--only-missing", action="store_true")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--published-after", default=None)
    parser.add_argument("--published-before", default=None)
    parser.add_argument("--requests-per-second", type=float, default=5.0)
    parser.add_argument("--concurrency", type=int, default=10)
    args = parser.parse_args()

    if args.refresh and args.only_missing:
        parser.error("--refresh and --only-missing are mutually exclusive")
    if args.requests_per_second <= 0:
        parser.error("--requests-per-second must be positive")
    if args.concurrency <= 0:
        parser.error("--concurrency must be positive")
    if args.start_id is not None and args.start_id < 1:
        parser.error("--start-id must be positive")
    if args.end_id is not None and args.end_id < 1:
        parser.error("--end-id must be positive")
    if (
        args.start_id is not None
        and args.end_id is not None
        and args.start_id > args.end_id
    ):
        parser.error("--start-id must not exceed --end-id")

    for name, value in (
        ("--published-after", args.published_after),
        ("--published-before", args.published_before),
    ):
        if value:
            try:
                datetime.strptime(value, "%Y%m%d")
            except ValueError:
                parser.error(f"{name} must use YYYYMMDD format")

    asyncio.run(run(
        only_missing=args.only_missing,
        start_id=args.start_id,
        end_id=args.end_id,
        reverse=args.reverse,
        refresh=args.refresh,
        published_after=args.published_after,
        published_before=args.published_before,
        requests_per_second=args.requests_per_second,
        concurrency=args.concurrency,
    ))


if __name__ == "__main__":
    main()
