"""Backfill R2 playback keys for recorded call/live media, with a dry run by default."""
import argparse
import asyncio
from pathlib import Path
import sys

from sqlalchemy import select, update

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.database import engine
from app.media_playback import managed_object_key
from app.models.media import Media


async def backfill(db_engine, *, apply=False, batch_size=500):
    counts = dict(convertible=0, updated=0, unmatched=0, changed=0)
    last_id = None
    async with db_engine.connect() as conn:
        while True:
            async with conn.begin():
                query = select(Media.id, Media.url).where(
                    Media.is_video.is_(True), Media.video_type.in_((1, 2)),
                    Media.object_key.is_(None), Media.url != '',
                ).order_by(Media.id).limit(batch_size)
                if last_id is not None:
                    query = query.where(Media.id > last_id)
                rows = (await conn.execute(query)).all()
                if not rows:
                    return counts
                for record_id, url in rows:
                    key = managed_object_key(url)
                    if not key:
                        counts['unmatched'] += 1
                        continue
                    counts['convertible'] += 1
                    if apply:
                        result = await conn.execute(update(Media).where(
                            Media.id == record_id, Media.object_key.is_(None), Media.url == url,
                            Media.is_video.is_(True), Media.video_type.in_((1, 2)),
                        ).values(object_key=key, url=''))
                        counts['updated' if result.rowcount == 1 else 'changed'] += 1
                last_id = rows[-1].id


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Write changes; omit to preview counts only.')
    args = parser.parse_args()
    try:
        stats = await backfill(engine, apply=args.apply)
        print('apply' if args.apply else 'dry-run', *(f'{k}={v}' for k, v in stats.items()))
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
