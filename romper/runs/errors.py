"""One answer per run error code, for every transport that reports one."""

from collections.abc import Mapping

# Filled by D1. Empty here, so the test that reads romper's own source for
# codes fails on the row it cannot find.
HTTP_STATUS: Mapping[str, int] = {}
LOCAL_ONLY: frozenset[str] = frozenset()
