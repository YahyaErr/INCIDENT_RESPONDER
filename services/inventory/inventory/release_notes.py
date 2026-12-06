"""Release notes: which changes each release of inventory shipped (see common/release.py)."""

RELEASES: dict[str, set[str]] = {
    "1.0.1": {"related_stock_prefetch"},
    "1.0.2": {"recent_keys_always_on"},
    "1.0.3": {"dependency_bumps"},
}
