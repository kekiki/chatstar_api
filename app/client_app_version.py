"""Account-level snapshot of the app version last reported by a client."""

import re
from time import time

from app.models import User
from app.schemas import UserAgent

_VERSION_PART = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+\-]{0,63}')


def record_client_app_version(owner: User, user_agent: str) -> None:
    # Ignore missing or non-app User-Agents without clearing the last report.
    agent = UserAgent(user_agent)
    version, build = agent.app_version.strip(), agent.build_number.strip()
    if not agent.app_name.strip() or not _VERSION_PART.fullmatch(version):
        return
    if build and not _VERSION_PART.fullmatch(build):
        return

    owner.last_app_version = version
    owner.last_app_build_number = build or None
    owner.last_app_version_reported_at = int(time())
