"""Explicit release step; verifies the deployed public copy before enabling an agreement."""
import argparse
import asyncio
from pathlib import Path
import re
import sys
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.database import AsyncSessionLocal
from app.host_agreement import VERSION_PATTERN, public_url, publish_agreement


async def publish(version, body):
    async with AsyncSessionLocal.begin() as db:
        return await publish_agreement(db, version, body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('version')
    parser.add_argument('source', type=Path, help='Approved agreement.txt for this version')
    args = parser.parse_args()
    if not re.fullmatch(VERSION_PATTERN, args.version):
        parser.error('invalid agreement version')
    source = args.source.read_bytes()
    with urlopen(public_url(args.version), timeout=15):
        pass  # The human-readable page must also be reachable.
    with urlopen(public_url(args.version) + 'agreement.txt', timeout=15) as deployed:
        if deployed.read(100_001) != source:
            parser.error('Deployed text differs from the approved source')
    print(f'Published {args.version} · SHA-256 {asyncio.run(publish(args.version, source))}')


if __name__ == '__main__':
    main()
