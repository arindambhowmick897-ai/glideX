"""Configuration for Glide MCP (CPU-friendly defaults, pluggable local LLM)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass
class GlideConfig:
    # Local LLM backend: "auto" | "deterministic" | "ollama" | "openai_compat" | "llama_cpp"
    llm_backend: str = field(
        default_factory=lambda: os.getenv("GLIDE_LLM_BACKEND", "auto").strip().lower()
    )
    ollama_url: str = field(
        default_factory=lambda: os.getenv("GLIDE_OLLAMA_URL", "http://127.0.0.1:11434")
    )
    ollama_model: str = field(
        default_factory=lambda: os.getenv("GLIDE_OLLAMA_MODEL", "qwen2.5:0.5b")
    )
    auto_start_ollama: bool = field(
        default_factory=lambda: os.getenv("GLIDE_AUTO_START_OLLAMA", "true").lower() == "true"
    )
    auto_pull_ollama_model: bool = field(
        default_factory=lambda: os.getenv("GLIDE_AUTO_PULL_OLLAMA", "true").lower() == "true"
    )
    openai_compat_url: str = field(
        default_factory=lambda: os.getenv("GLIDE_OPENAI_COMPAT_URL", "http://127.0.0.1:8080/v1")
    )
    openai_compat_model: str = field(
        default_factory=lambda: os.getenv("GLIDE_OPENAI_COMPAT_MODEL", "local-model")
    )
    llama_cpp_model_path: str = field(
        default_factory=lambda: os.getenv("GLIDE_LLAMA_MODEL_PATH", "")
    )
    llm_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("GLIDE_LLM_TIMEOUT", "4.0"))
    )

    # Optional Local GPU Vision backend (Tier-2 Ollama VLMs: qwen2.5vl:3b / moondream / gemma3:4b)
    # "auto" = only enables on dedicated GPU (>= 4 GB VRAM); stays off on CPU-only PCs!
    vision_backend: str = field(
        default_factory=lambda: os.getenv("GLIDE_VISION_BACKEND", "auto").strip().lower()
    )
    ollama_vision_model: str = field(
        default_factory=lambda: os.getenv("GLIDE_OLLAMA_VISION_MODEL", "qwen2.5vl:3b")
    )
    min_gpu_vram_mb: int = field(
        default_factory=lambda: int(os.getenv("GLIDE_MIN_GPU_VRAM_MB", "4096"))
    )
    vision_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("GLIDE_VISION_TIMEOUT", "8.0"))
    )

    # Perception & Token Budgeting
    max_ui_elements: int = field(
        default_factory=lambda: int(os.getenv("GLIDE_MAX_UI_ELEMENTS", "80"))
    )
    max_uia_depth: int = field(
        default_factory=lambda: int(os.getenv("GLIDE_MAX_UIA_DEPTH", "8"))
    )
    max_summary_history: int = field(
        default_factory=lambda: int(os.getenv("GLIDE_MAX_SUMMARY_HISTORY", "12"))
    )
    diff_threshold: float = field(
        default_factory=lambda: float(os.getenv("GLIDE_DIFF_THRESHOLD", "0.008"))
    )

    # Security defaults
    unlock_shells: bool = field(
        default_factory=lambda: os.getenv("GLIDE_UNLOCK_SHELLS", "false").lower() == "true"
    )
    enable_corner_failsafe: bool = field(
        default_factory=lambda: os.getenv("GLIDE_CORNER_FAILSAFE", "true").lower() == "true"
    )
    lock_user_input_during_batch: bool = field(
        default_factory=lambda: os.getenv("GLIDE_LOCK_USER_INPUT", "true").lower() == "true"
    )
    task_lock_watchdog_seconds: float = field(
        default_factory=lambda: float(os.getenv("GLIDE_TASK_LOCK_WATCHDOG", "45.0"))
    )
    require_human_confirm_for_restricted: bool = field(
        default_factory=lambda: os.getenv("GLIDE_HUMAN_CONFIRM_RESTRICTED", "true").lower() == "true"
    )
    corner_failsafe_px: int = 8

    # Floating bar IPC
    ipc_host: str = "127.0.0.1"
    ipc_port: int = field(
        default_factory=lambda: int(os.getenv("GLIDE_IPC_PORT", "0"))  # 0 = dynamic ephemeral port
    )
    auto_launch_bar: bool = field(
        default_factory=lambda: os.getenv("GLIDE_AUTO_LAUNCH_BAR", "true").lower() == "true"
    )
