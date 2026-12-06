"""Which code paths this build contains, keyed by the release version baked into the image.

Every image is built from the same source tree; the SERVICE_VERSION build arg (the release
tag) selects the changes that shipped in that release. A service declares its release notes
as {version: {change, ...}} and asks `release.includes(NOTES, "change")`.
"""

import os

VERSION = os.environ.get("SERVICE_VERSION", "dev")


def includes(notes: dict[str, set[str]], change: str) -> bool:
    return change in notes.get(VERSION, set())
