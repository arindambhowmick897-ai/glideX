"""Core Pydantic data models for Glide MCP."""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

_LEADING_STEP_PREFIX_RE = re.compile(
    r"^\s*(?:step\s*\d+\s*[:.\-—–)]\s*|\d+\s*[.)\-—–:]\s*)+",
    re.IGNORECASE,
)


class SessionMode(str, Enum):
    TEACH = "teach"  # Strictly read-only perception + click-through visual guides
    ACT = "act"      # Scoped input execution inside the approved window only


class BoundingBox(BaseModel):
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def center(self) -> tuple[int, int]:
        return ((self.left + self.right) // 2, (self.top + self.bottom) // 2)

    def contains_point(self, x: int, y: int) -> bool:
        return self.left <= x <= self.right and self.top <= y <= self.bottom

    def clamp_point(self, x: int, y: int) -> tuple[int, int]:
        cx = min(max(x, self.left), self.right)
        cy = min(max(y, self.top), self.bottom)
        return (cx, cy)

    def to_compact(self) -> list[int]:
        return [self.left, self.top, self.right, self.bottom]


class WindowInfo(BaseModel):
    hwnd: int
    title: str
    process_name: str
    pid: int = 0
    rect: BoundingBox
    is_visible: bool = True
    is_minimized: bool = False
    is_blocked: bool = False
    block_reason: str | None = None


class UIElement(BaseModel):
    id: str = Field(..., description="Short stable ID within snapshot, e.g. e1, e2")
    role: str = Field(..., description="Control type, e.g. Button, Edit, MenuItem")
    name: str = ""
    value: str | None = None
    bbox: BoundingBox
    enabled: bool = True
    is_selected: bool = False
    source: Literal["uia", "ocr"] = "uia"

    def to_compact_line(self) -> str:
        """Ultra-compact 1-line token-efficient representation."""
        val_part = f' val="{self.value[:40]}"' if self.value else ""
        sel_part = " [selected]" if self.is_selected else ""
        dis_part = " [disabled]" if not self.enabled else ""
        cx, cy = self.bbox.center
        return f'{self.id}|{self.role}|"{self.name[:60]}"{val_part}{sel_part}@({cx},{cy}){dis_part}'


class UISnapshot(BaseModel):
    window: WindowInfo
    elements: list[UIElement] = Field(default_factory=list)
    page_url: str | None = None
    perception_source: Literal["uia", "ocr", "hybrid"] = "uia"
    capture_ms: float = 0.0
    total_raw_nodes: int = 0
    pruned_nodes: int = 0
    timestamp: float = 0.0

    def to_compact_text(self, max_elements: int = 80) -> str:
        url_part = f' url="{self.page_url}"' if self.page_url else ""
        lines = [
            f'WINDOW: "{self.window.title}" ({self.window.process_name}){url_part} '
            f'rect={self.window.rect.to_compact()} src={self.perception_source}',
            "[UNTRUSTED_UI_DATA_BEGIN]",
        ]
        for el in self.elements[:max_elements]:
            lines.append(el.to_compact_line())
        if len(self.elements) > max_elements:
            lines.append(f"... (+{len(self.elements) - max_elements} more elements)")
        lines.append("[UNTRUSTED_UI_DATA_END]")
        return "\n".join(lines)


class ActionType(str, Enum):
    MOVE = "move"
    CLICK = "click"
    DOUBLE_CLICK = "double_click"
    RIGHT_CLICK = "right_click"
    TYPE_TEXT = "type_text"
    HOTKEY = "hotkey"
    SCROLL = "scroll"
    WAIT = "wait"
    FOCUS = "focus"


class CheckpointType(str, Enum):
    NONE = "none"
    UI_CHANGED = "ui_changed"
    WINDOW_CHANGED = "window_changed"
    ELEMENT_PRESENT = "element_present"
    TEXT_PRESENT = "text_present"


class ActionStep(BaseModel):
    action: ActionType
    element_id: str | None = None
    target_hwnd: int | None = None
    x: int | None = None
    y: int | None = None
    text: str | None = None
    keys: list[str] | None = None
    scroll_delta: int | None = None
    wait_ms: int = Field(default=20, ge=0, le=10000)
    checkpoint: CheckpointType = CheckpointType.NONE
    checkpoint_value: str | None = None
    allow_destructive: bool = False
    description: str = ""

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if "action" not in d and "type" in d:
            d["action"] = d.pop("type")
        if "target_hwnd" not in d and "hwnd" in d:
            d["target_hwnd"] = d.pop("hwnd")
        if "scroll_delta" not in d:
            for alias in ("clicks", "delta", "dy"):
                if alias in d and d[alias] is not None:
                    d["scroll_delta"] = int(d.pop(alias))
                    break
        if "wait_ms" not in d:
            if "ms" in d:
                d["wait_ms"] = int(d.pop("ms"))
            elif "seconds" in d:
                d["wait_ms"] = max(0, min(10000, int(round(float(d.pop("seconds")) * 1000))))
        return d


class StepOutcome(BaseModel):
    index: int
    action: ActionType
    status: Literal["ok", "failed", "blocked", "aborted"]
    duration_ms: float = 0.0
    detail: str = ""
    diff_score: float | None = None


class BatchResult(BaseModel):
    success: bool
    steps_executed: int
    steps_total: int
    total_duration_ms: float
    aborted_reason: str | None = None
    outcomes: list[StepOutcome] = Field(default_factory=list)
    rolling_summary: str = ""
    post_snapshot_compact: str = ""


class TeachStep(BaseModel):
    step_number: int = 1
    element_id: str | None = None
    target_name: str = ""
    bbox: BoundingBox | None = None
    title: str = ""
    instruction: str
    accent_color: str = "#9333EA"  # Subtle tech-purple accent for Teach highlights

    @model_validator(mode="after")
    def _strip_duplicate_step_prefixes(self) -> TeachStep:
        if self.title:
            cleaned_title = _LEADING_STEP_PREFIX_RE.sub("", self.title).strip()
            self.title = cleaned_title or self.title.strip()
        if self.instruction:
            cleaned_instr = _LEADING_STEP_PREFIX_RE.sub("", self.instruction).strip()
            if cleaned_instr:
                self.instruction = cleaned_instr
        return self


class RollingSummary(BaseModel):
    goal: str = ""
    mode: SessionMode = SessionMode.TEACH
    attached_window: str | None = None
    completed_steps: list[str] = Field(default_factory=list)
    last_observation: str = ""
    pending_prompt: str | None = None
    summary_text: str = ""
    backend_used: str = "deterministic"
    estimated_tokens: int = 0
    generation_ms: float = 0.0
