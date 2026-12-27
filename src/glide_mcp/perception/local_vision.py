"""Auto-detecting local GPU vision adapter for Glide MCP (zero external APIs).

Designed for Tier-2 lightweight local VLMs via Ollama on GPU systems:
- Primary default: `qwen2.5vl:3b` (~180-450 ms on RTX 3060/4060, ~80-200 ms on 4080/4090)
- Supported alternatives: `moondream` (1.8B), `gemma3:4b`

Behavior by hardware:
- CPU-only PC (no dedicated GPU or <4 GB VRAM): automatically stays disabled in `auto`
  mode so weak systems never stall for 5-10 seconds on CPU vision inference.
- GPU PC with an installed Ollama vision model: provides fast local visual analysis
  (`analyze_screen_local`) and visual element grounding (`locate_visual_element`),
  sending only tiny ~80-150 token text/coordinate summaries to the connected MCP agent
  (0 cloud vision tokens, 100% local privacy).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from glide_mcp.bootstrap import list_ollama_models
from glide_mcp.config import GlideConfig
from glide_mcp.models import BoundingBox
from glide_mcp.perception.screen import capture_compact_jpeg_base64

PREFERRED_VISION_MODELS: tuple[str, ...] = (
    "qwen2.5vl:3b",
    "moondream",
    "gemma3:4b",
    "qwen2.5vl:7b",
)


@dataclass
class GPUInfo:
    has_gpu: bool
    name: str = ""
    vram_mb: int = 0


def parse_nvidia_smi_output(raw: str) -> GPUInfo:
    """Parse `nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits`."""
    best = GPUInfo(has_gpu=False)
    for line in (raw or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            vram = int(float(parts[1]))
        except ValueError:
            continue
        if vram > best.vram_mb:
            best = GPUInfo(has_gpu=True, name=parts[0], vram_mb=vram)
    return best


def detect_gpu() -> GPUInfo:
    """Detect dedicated NVIDIA GPU & VRAM without requiring PyTorch or CUDA packages."""
    smi = shutil.which("nvidia-smi")
    if not smi:
        return GPUInfo(has_gpu=False)
    try:
        proc = subprocess.run(
            [smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0:
            return GPUInfo(has_gpu=False)
        return parse_nvidia_smi_output(proc.stdout)
    except Exception:
        return GPUInfo(has_gpu=False)


def pick_installed_vision_model(
    installed_models: list[str],
    preferred: str = "qwen2.5vl:3b",
) -> str | None:
    """Choose the preferred installed Ollama vision model, or a supported Tier-2 alternative."""
    if not installed_models:
        return None
    candidates = [preferred] + [m for m in PREFERRED_VISION_MODELS if m != preferred]
    lower_map = {m.strip().lower(): m for m in installed_models}

    for cand in candidates:
        c = cand.strip().lower()
        if c in lower_map:
            return lower_map[c]
        for low_name, orig in lower_map.items():
            if low_name.startswith(f"{c}:") or low_name == c:
                return orig
    return None


class LocalVisionAnalyzer:
    """Local GPU Ollama Vision Analyzer & Visual Element Grounder."""

    def __init__(
        self,
        config: GlideConfig | None = None,
        gpu_detect_fn: Callable[[], GPUInfo] | None = None,
        model_list_fn: Callable[[], list[str] | None] | None = None,
        capture_fn: Callable[[BoundingBox, int, int], tuple[str, int, int, float]] | None = None,
        generate_fn: Callable[[str, str, str, int], str | None] | None = None,
    ) -> None:
        self.config = config or GlideConfig()
        self._gpu_detect_fn = gpu_detect_fn or detect_gpu
        self._model_list_fn = model_list_fn or (
            lambda: list_ollama_models(base_url=self.config.ollama_url, timeout=1.5)
        )
        self._capture_fn = capture_fn or capture_compact_jpeg_base64
        self._generate_fn = generate_fn or self._ollama_vision_generate
        self._cached_gpu: GPUInfo | None = None

    def get_gpu_info(self) -> GPUInfo:
        if self._cached_gpu is None:
            self._cached_gpu = self._gpu_detect_fn()
        return self._cached_gpu

    def get_status(self) -> dict[str, Any]:
        """Check whether local GPU vision is enabled and ready (never auto-pulls models)."""
        backend = (self.config.vision_backend or "auto").lower()
        gpu = self.get_gpu_info()

        if backend == "disabled":
            return {
                "available": False,
                "reason": "Local GPU vision disabled (GLIDE_VISION_BACKEND=disabled).",
                "gpu": {"has_gpu": gpu.has_gpu, "name": gpu.name, "vram_mb": gpu.vram_mb},
                "model": None,
            }

        if backend == "auto" and (not gpu.has_gpu or gpu.vram_mb < self.config.min_gpu_vram_mb):
            return {
                "available": False,
                "reason": (
                    f"CPU-only system detected (GPU VRAM={gpu.vram_mb} MB < {self.config.min_gpu_vram_mb} MB). "
                    "Using native UIA CacheRequest + on-demand capture_screen() instead."
                ),
                "gpu": {"has_gpu": gpu.has_gpu, "name": gpu.name, "vram_mb": gpu.vram_mb},
                "model": None,
            }

        installed = self._model_list_fn()
        if installed is None:
            return {
                "available": False,
                "reason": "Ollama is not running; local GPU vision unavailable.",
                "gpu": {"has_gpu": gpu.has_gpu, "name": gpu.name, "vram_mb": gpu.vram_mb},
                "model": None,
            }

        chosen = pick_installed_vision_model(installed, preferred=self.config.ollama_vision_model)
        if chosen is None:
            return {
                "available": False,
                "reason": (
                    f"GPU detected ({gpu.name}, {gpu.vram_mb} MB), but no local vision model "
                    f"installed. Run `ollama pull {self.config.ollama_vision_model}` (or `moondream` / `gemma3:4b`)."
                ),
                "gpu": {"has_gpu": gpu.has_gpu, "name": gpu.name, "vram_mb": gpu.vram_mb},
                "model": None,
            }

        return {
            "available": True,
            "reason": f"GPU vision ready ({gpu.name or 'forced'} -> {chosen})",
            "gpu": {"has_gpu": gpu.has_gpu, "name": gpu.name, "vram_mb": gpu.vram_mb},
            "model": chosen,
        }

    def _ollama_vision_generate(
        self,
        model: str,
        prompt: str,
        image_b64: str,
        max_tokens: int = 180,
    ) -> str | None:
        try:
            resp = httpx.post(
                f"{self.config.ollama_url.rstrip('/')}/api/generate",
                json={
                    "model": model,
                    "prompt": prompt,
                    "images": [image_b64],
                    "stream": False,
                    "options": {
                        "num_predict": max_tokens,
                        "temperature": 0.1,
                    },
                },
                timeout=self.config.vision_timeout_seconds,
            )
            resp.raise_for_status()
            text = (resp.json().get("response") or "").strip()
            return text or None
        except Exception:
            return None

    def analyze_region(
        self,
        rect: BoundingBox,
        question: str,
        max_width: int = 1024,
    ) -> dict[str, Any]:
        """Analyze a screen/window region locally on GPU and return compact text (~80-150 tokens)."""
        status = self.get_status()
        if not status["available"]:
            return {
                "success": False,
                "available": False,
                "reason": status["reason"],
                "fallback_hint": "Use get_session_state() UIA tree or capture_screen() instead.",
            }

        t0 = time.perf_counter()
        b64, w, h, cap_ms = self._capture_fn(rect, max_width, 72)
        prompt = (
            "You are a fast local desktop screen observer. Answer concisely in 2-5 plain lines "
            "(under 120 words). Mention exact visible button labels, dialog messages, or errors.\n\n"
            f"Question: {question}\nAnswer:"
        )
        answer = self._generate_fn(status["model"], prompt, b64, 180)
        total_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        if not answer:
            return {
                "success": False,
                "available": True,
                "model": status["model"],
                "reason": "Local GPU vision model returned empty response or timed out.",
                "total_ms": total_ms,
            }

        return {
            "success": True,
            "available": True,
            "model": status["model"],
            "gpu": status["gpu"],
            "image_size": [w, h],
            "capture_ms": cap_ms,
            "total_ms": total_ms,
            "analysis": answer,
        }

    def locate_element(
        self,
        rect: BoundingBox,
        description: str,
        max_width: int = 1024,
    ) -> dict[str, Any]:
        """Locate a visual element on screen via local GPU VLM and map back to global OS (x, y)."""
        status = self.get_status()
        if not status["available"]:
            return {
                "success": False,
                "available": False,
                "reason": status["reason"],
            }

        t0 = time.perf_counter()
        b64, w, h, cap_ms = self._capture_fn(rect, max_width, 75)
        prompt = (
            "Locate the requested UI element in this image. Return ONLY valid JSON with "
            "normalized 0-1000 coordinates: "
            '{"found": true, "x": 500, "y": 300, "label": "..."} '
            'or {"found": false, "reason": "..."}.\n'
            f"Target element: {description}\nJSON:"
        )
        raw = self._generate_fn(status["model"], prompt, b64, 100)
        total_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        if not raw:
            return {
                "success": False,
                "available": True,
                "model": status["model"],
                "reason": "Local GPU vision model returned no output.",
                "total_ms": total_ms,
            }

        # Extract JSON object from model output
        match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
        if not match:
            return {
                "success": False,
                "available": True,
                "model": status["model"],
                "reason": f"Could not parse coordinates from vision response: {raw[:120]}",
                "total_ms": total_ms,
            }
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return {
                "success": False,
                "available": True,
                "model": status["model"],
                "reason": f"Invalid JSON from vision response: {raw[:120]}",
                "total_ms": total_ms,
            }

        if not data.get("found"):
            return {
                "success": False,
                "available": True,
                "found": False,
                "model": status["model"],
                "reason": str(data.get("reason") or f"Element '{description}' not visible"),
                "total_ms": total_ms,
            }

        nx = max(0.0, min(1000.0, float(data.get("x", 0))))
        ny = max(0.0, min(1000.0, float(data.get("y", 0))))
        screen_x = int(round(rect.left + (nx / 1000.0) * rect.width))
        screen_y = int(round(rect.top + (ny / 1000.0) * rect.height))

        return {
            "success": True,
            "available": True,
            "found": True,
            "model": status["model"],
            "x": screen_x,
            "y": screen_y,
            "normalized_xy": [nx, ny],
            "label": str(data.get("label") or description),
            "capture_ms": cap_ms,
            "total_ms": total_ms,
        }
