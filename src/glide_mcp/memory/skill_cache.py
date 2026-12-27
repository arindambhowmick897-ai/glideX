"""Zero-API local skill/macro replay cache for instant (<200ms) repeated workflows.

Learns verified multi-step action batches executed by the connected AI agent (or user)
and replays them directly on screen next time with ZERO LLM turns and ZERO API keys.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from glide_mcp.models import ActionStep


def _normalize_trigger(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower()).rstrip(".!?")


class LocalSkillCache:
    """Stores verified on-screen action macros in a local JSON file (~/.glide-mcp/skills.json)."""

    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            base = Path(os.path.expanduser("~")) / ".glidex"
            self.path = base / "skills.json"
        else:
            self.path = Path(path)
        self._skills: dict[str, list[dict[str, Any]]] = {}
        self._load()

    def _load(self) -> None:
        try:
            if self.path.is_file():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._skills = {
                        str(k): v for k, v in data.items() if isinstance(v, list)
                    }
        except Exception:
            self._skills = {}

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._skills, indent=2), encoding="utf-8")
        except Exception:
            pass

    @property
    def count(self) -> int:
        return len(self._skills)

    def save_skill(self, trigger: str, steps: list[ActionStep]) -> bool:
        """Persist a verified action sequence (skips element_id-only steps that are ephemeral)."""
        key = _normalize_trigger(trigger)
        if not key or not steps or len(key) < 3:
            return False
        # Only cache replayable steps (hotkeys, type_text, coordinates, scroll, wait)
        if any(s.element_id is not None for s in steps):
            return False
        self._skills[key] = [s.model_dump(mode="json") for s in steps]
        self._save()
        return True

    def lookup(self, command: str) -> list[ActionStep] | None:
        """Match an incoming command against saved local macros (0ms, zero API)."""
        key = _normalize_trigger(command)
        raw = self._skills.get(key)
        if not raw:
            return None
        try:
            return [ActionStep(**item) for item in raw]
        except Exception:
            return None

    def list_triggers(self) -> list[str]:
        return sorted(self._skills.keys())
