"""Rolling state summary & pluggable local CPU LLM adapter tests (6 tests)."""

from __future__ import annotations

from glide_mcp.config import GlideConfig
from glide_mcp.memory.local_llm import (
    DeterministicBackend,
    LlamaCppBackend,
    OllamaBackend,
    OpenAICompatBackend,
    create_local_llm,
)
from glide_mcp.memory.summary import RollingStateMemory, estimate_tokens
from glide_mcp.models import BoundingBox, SessionMode, UIElement, UISnapshot, WindowInfo


class _FakeGoodLocalLLM:
    name = "ollama:qwen2.5:1.5b"

    def summarize(self, prompt: str, max_tokens: int = 160) -> str | None:
        return "MODE: TEACH | WINDOW: Excel\nGOAL: Create pivot table\nPROGRESS: Opened Insert tab"


class _FakeFailingLocalLLM:
    name = "ollama:offline-model"

    def summarize(self, prompt: str, max_tokens: int = 160) -> str | None:
        return None


class _FakeRamblingLocalLLM:
    name = "ollama:rambling-model"

    def summarize(self, prompt: str, max_tokens: int = 160) -> str | None:
        return "word " * 800  # Way too bloated!


def _win() -> WindowInfo:
    return WindowInfo(
        hwnd=1,
        title="Budget.xlsx - Excel",
        process_name="excel.exe",
        rect=BoundingBox(left=0, top=0, right=1280, bottom=800),
    )


def test_20_rolling_summary_deterministic_compression_and_history_cap() -> None:
    mem = RollingStateMemory(GlideConfig(llm_backend="deterministic", max_summary_history=6))
    mem.reset(mode=SessionMode.ACT, goal="Format quarterly budget table")
    mem.set_window("Budget.xlsx - Excel")

    for i in range(30):
        mem.record_step(f"Executed automated formatting action #{i + 1} on column A")

    assert len(mem.completed_steps) <= 6
    summary = mem.build_summary(max_tokens=200)
    assert summary.backend_used == "deterministic"
    assert summary.estimated_tokens <= 200
    assert "Budget.xlsx - Excel" in summary.summary_text
    assert "Format quarterly budget table" in summary.summary_text


def test_21_rolling_summary_tracks_ui_added_and_removed_diffs() -> None:
    mem = RollingStateMemory()
    win = _win()
    snap1 = UISnapshot(
        window=win,
        elements=[
            UIElement(id="e1", role="Button", name="Insert", bbox=BoundingBox(left=10, top=10, right=60, bottom=30)),
            UIElement(id="e2", role="Button", name="Home", bbox=BoundingBox(left=70, top=10, right=120, bottom=30)),
        ],
    )
    mem.record_snapshot(snap1)

    snap2 = UISnapshot(
        window=win,
        elements=[
            UIElement(id="e1", role="Button", name="Insert", bbox=BoundingBox(left=10, top=10, right=60, bottom=30)),
            UIElement(id="e2", role="Button", name="PivotTable", bbox=BoundingBox(left=70, top=50, right=160, bottom=80)),
        ],
    )
    mem.record_snapshot(snap2)
    assert "+1 UI items" in mem.last_observation
    assert "PivotTable" in mem.last_observation
    assert "-1 UI items" in mem.last_observation


def test_22_local_llm_ollama_backend_used_when_available() -> None:
    mem = RollingStateMemory(llm_backend=_FakeGoodLocalLLM())
    mem.reset(mode=SessionMode.TEACH, goal="Create pivot table")
    summary = mem.build_summary()
    assert summary.backend_used == "ollama:qwen2.5:1.5b"
    assert "Pivot" in summary.summary_text or "pivot" in summary.summary_text


def test_23_local_llm_graceful_fallback_on_timeout_or_error() -> None:
    mem = RollingStateMemory(llm_backend=_FakeFailingLocalLLM())
    mem.reset(mode=SessionMode.TEACH, goal="Explain formula bar")
    summary = mem.build_summary()
    assert summary.backend_used.startswith("deterministic(fallback")
    assert "Explain formula bar" in summary.summary_text


def test_24_local_llm_rejects_bloated_hallucinated_output_and_enforces_token_cap() -> None:
    mem = RollingStateMemory(llm_backend=_FakeRamblingLocalLLM())
    mem.reset(mode=SessionMode.TEACH, goal="Short goal")
    summary = mem.build_summary(max_tokens=90)
    assert summary.backend_used.startswith("deterministic(fallback")
    assert summary.estimated_tokens <= 90
    assert estimate_tokens(summary.summary_text) <= 90


def test_25_local_llm_factory_selects_all_backends() -> None:
    assert isinstance(create_local_llm(GlideConfig(llm_backend="deterministic")), DeterministicBackend)
    assert isinstance(create_local_llm(GlideConfig(llm_backend="auto")), OllamaBackend)
    assert isinstance(create_local_llm(GlideConfig(llm_backend="ollama")), OllamaBackend)
    assert isinstance(create_local_llm(GlideConfig(llm_backend="openai_compat")), OpenAICompatBackend)
    assert isinstance(create_local_llm(GlideConfig(llm_backend="llama_cpp")), LlamaCppBackend)
