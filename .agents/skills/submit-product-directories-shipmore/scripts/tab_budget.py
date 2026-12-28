#!/usr/bin/env python3
"""Active tab quota and helper-tab reclamation policy for Shipmore workers."""

from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Any, Iterable, Sequence


DEFAULT_MAX_ACTIVE_TABS = 10
MIN_ACTIVE_TABS = 1
MAX_ACTIVE_TABS_CEILING = 10
DEFAULT_KEEP_LABELS = ("directory",)
HELPER_LABEL_PREFIXES = ("gmail", "mail", "oauth", "login", "auth", "search", "helper", "verify")


class TabBudgetError(RuntimeError):
    """Raised when an active browser session exceeds its tab quota."""


@dataclass(frozen=True)
class TabEntry:
    """Normalized representation of a browser tab."""

    tab_id: str
    label: str = ""
    url: str = ""
    active: bool = False

    @property
    def close_target(self) -> str:
        return self.label or self.tab_id


def resolve_max_active_tabs(explicit: int | None = None, env: dict[str, str] | None = None) -> int:
    """Resolve and validate the tab limit (1..10)."""
    if explicit is not None:
        return _validate_limit(explicit)
    source = env if env is not None else os.environ
    raw = (source.get("SHIPMORE_MAX_ACTIVE_TABS") or "").strip()
    if not raw:
        return DEFAULT_MAX_ACTIVE_TABS
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise TabBudgetError(
            f"SHIPMORE_MAX_ACTIVE_TABS must be an integer between {MIN_ACTIVE_TABS} and {MAX_ACTIVE_TABS_CEILING}"
        ) from exc
    return _validate_limit(parsed)


def _validate_limit(limit: int) -> int:
    if isinstance(limit, bool) or not MIN_ACTIVE_TABS <= limit <= MAX_ACTIVE_TABS_CEILING:
        raise TabBudgetError(
            f"active tab limit must be between {MIN_ACTIVE_TABS} and {MAX_ACTIVE_TABS_CEILING}"
        )
    return limit


def _extract_raw_tabs(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("tabs", "pages", "items"):
                value = data.get(key)
                if isinstance(value, list):
                    return value
        for key in ("tabs", "pages", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def _normalize_tab(raw: Any, fallback_index: int) -> TabEntry | None:
    if isinstance(raw, TabEntry):
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip()
        return TabEntry(tab_id=cleaned, label=cleaned) if cleaned else None
    if not isinstance(raw, dict):
        return None
    tab_id = str(
        raw.get("id")
        or raw.get("tabId")
        or raw.get("index")
        or raw.get("label")
        or fallback_index
    ).strip()
    if not tab_id:
        return None
    label = str(raw.get("label") or raw.get("name") or "").strip()
    url = str(raw.get("url") or "").strip()
    active = bool(raw.get("active") or raw.get("isActive") or raw.get("current"))
    return TabEntry(tab_id=tab_id, label=label, url=url, active=active)


def parse_tab_list(payload: Any) -> list[TabEntry]:
    """Parse agent-browser or generic tab listings into normalized TabEntry objects."""
    tabs: list[TabEntry] = []
    for idx, item in enumerate(_extract_raw_tabs(payload)):
        entry = _normalize_tab(item, idx)
        if entry is not None:
            tabs.append(entry)
    return tabs


def _is_helper_tab(tab: TabEntry) -> bool:
    label_lower = tab.label.lower()
    if any(label_lower == prefix or label_lower.startswith(f"{prefix}-") or label_lower.startswith(f"{prefix}_")
           for prefix in HELPER_LABEL_PREFIXES):
        return True
    url_lower = tab.url.lower()
    return url_lower in {"about:blank", ""} or "mail.google.com" in url_lower


class TabBudgetPolicy:
    """Enforces active tab limits and selects safe helper tabs for reclamation."""

    def __init__(self, max_tabs: int | None = None, env: dict[str, str] | None = None) -> None:
        self.max_tabs = resolve_max_active_tabs(max_tabs, env=env)

    def summarize(
        self,
        tabs: Sequence[TabEntry],
        *,
        keep_labels: Iterable[str] = DEFAULT_KEEP_LABELS,
        protected_labels: Iterable[str] = (),
    ) -> dict[str, Any]:
        reclaimable = self.select_reclaimable(
            tabs,
            keep_labels=keep_labels,
            protected_labels=protected_labels,
        )
        return {
            "activeCount": len(tabs),
            "maxTabs": self.max_tabs,
            "hasRoom": len(tabs) < self.max_tabs,
            "overLimit": len(tabs) > self.max_tabs,
            "reclaimableTargets": [tab.close_target for tab in reclaimable],
        }

    def assert_room(self, tabs: Sequence[TabEntry]) -> None:
        if len(tabs) >= self.max_tabs:
            raise TabBudgetError(
                f"active tab quota reached ({len(tabs)}/{self.max_tabs}); "
                "close finished helper tabs before opening another page"
            )

    def select_reclaimable(
        self,
        tabs: Sequence[TabEntry],
        *,
        keep_labels: Iterable[str] = DEFAULT_KEEP_LABELS,
        protected_labels: Iterable[str] = (),
        include_non_helper: bool = False,
    ) -> list[TabEntry]:
        """Select tabs safe to close while preserving primary directory and protected tabs."""
        keep = {label.strip().lower() for label in keep_labels if label and label.strip()}
        protected = {label.strip().lower() for label in protected_labels if label and label.strip()}
        protected |= keep

        candidates: list[TabEntry] = []
        for tab in tabs:
            label_key = tab.label.lower()
            id_key = tab.tab_id.lower()
            if label_key in protected or id_key in protected:
                continue
            if include_non_helper or _is_helper_tab(tab):
                candidates.append(tab)
        return candidates
