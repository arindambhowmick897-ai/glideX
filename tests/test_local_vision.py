"""Tests for GPU auto-detection and local Ollama Tier-2 vision models (mocked; nothing installed)."""

from __future__ import annotations

from glide_mcp.config import GlideConfig
from glide_mcp.models import BoundingBox, WindowInfo
from glide_mcp.perception.local_vision import (
    GPUInfo,
    LocalVisionAnalyzer,
    parse_nvidia_smi_output,
    pick_installed_vision_model,
)
from glide_mcp.server import GlideSessionController


def test_54_gpu_detection_parses_nvidia_smi_and_handles_cpu_only() -> None:
    gpu = parse_nvidia_smi_output("NVIDIA GeForce RTX 4060 Laptop GPU, 8188\n")
    assert gpu.has_gpu is True
    assert "4060" in gpu.name
    assert gpu.vram_mb == 8188

    none_gpu = parse_nvidia_smi_output("")
    assert none_gpu.has_gpu is False
    assert none_gpu.vram_mb == 0


def test_55_local_vision_auto_disabled_on_cpu_only_system() -> None:
    analyzer = LocalVisionAnalyzer(
        config=GlideConfig(vision_backend="auto"),
        gpu_detect_fn=lambda: GPUInfo(has_gpu=False, vram_mb=0),
        model_list_fn=lambda: ["qwen2.5:0.5b", "qwen2.5vl:3b"],
    )
    status = analyzer.get_status()
    assert status["available"] is False
    assert "CPU-only" in status["reason"]

    res = analyzer.analyze_region(BoundingBox(left=0, top=0, right=800, bottom=600), "What popup is this?")
    assert res["success"] is False
    assert res["available"] is False


def test_56_local_vision_analyzes_screen_on_gpu_system_with_qwen25vl() -> None:
    analyzer = LocalVisionAnalyzer(
        config=GlideConfig(vision_backend="auto", ollama_vision_model="qwen2.5vl:3b"),
        gpu_detect_fn=lambda: GPUInfo(has_gpu=True, name="RTX 4070", vram_mb=12288),
        model_list_fn=lambda: ["qwen2.5:0.5b", "qwen2.5vl:3b"],
        capture_fn=lambda _r, _mw, _q: ("ZmFrZV9qcGVn", 1024, 576, 8.5),
        generate_fn=lambda model, prompt, img, max_t: "A dialog says 'Save changes?' with Save and Cancel buttons.",
    )
    status = analyzer.get_status()
    assert status["available"] is True
    assert status["model"] == "qwen2.5vl:3b"

    res = analyzer.analyze_region(BoundingBox(left=100, top=100, right=1100, bottom=700), "What dialog appeared?")
    assert res["success"] is True
    assert res["model"] == "qwen2.5vl:3b"
    assert "Save changes" in res["analysis"]


def test_57_local_vision_locates_element_and_maps_normalized_coords_to_screen() -> None:
    analyzer = LocalVisionAnalyzer(
        config=GlideConfig(vision_backend="auto", ollama_vision_model="qwen2.5vl:3b"),
        gpu_detect_fn=lambda: GPUInfo(has_gpu=True, name="RTX 4060", vram_mb=8192),
        model_list_fn=lambda: ["qwen2.5vl:3b"],
        capture_fn=lambda _r, _mw, _q: ("ZmFrZV9qcGVn", 1024, 576, 7.0),
        generate_fn=lambda m, p, i, mt: '{"found": true, "x": 500, "y": 250, "label": "Export Icon"}',
    )
    rect = BoundingBox(left=200, top=100, right=1200, bottom=900)  # width=1000, height=800
    res = analyzer.locate_element(rect, "Export Icon")
    assert res["success"] is True
    assert res["found"] is True
    # 200 + 0.5*1000 = 700; 100 + 0.25*800 = 300
    assert res["x"] == 700
    assert res["y"] == 300


def test_58_local_vision_blocks_banking_and_whatsapp_screens() -> None:
    wa_win = WindowInfo(
        hwnd=5050,
        title="WhatsApp",
        process_name="WhatsApp.exe",
        rect=BoundingBox(left=100, top=100, right=900, bottom=700),
    )
    analyzer = LocalVisionAnalyzer(
        gpu_detect_fn=lambda: GPUInfo(has_gpu=True, name="RTX 4090", vram_mb=24576),
        model_list_fn=lambda: ["qwen2.5vl:3b"],
    )
    ctrl = GlideSessionController(
        config=GlideConfig(llm_backend="deterministic", auto_launch_bar=False, auto_start_ollama=False),
        foreground_fn=lambda: wa_win,
        vision_analyzer=analyzer,
    )
    res_a = ctrl.analyze_screen_local("Read messages")
    assert res_a["allowed"] is False and res_a["ask_user_first"] is True

    res_l = ctrl.locate_visual_element("Send button")
    assert res_l["allowed"] is False and res_l["ask_user_first"] is True


def test_59_local_vision_selects_installed_tier2_fallback_moondream_or_gemma3() -> None:
    assert pick_installed_vision_model(["qwen2.5:0.5b", "moondream:latest"], "qwen2.5vl:3b") == "moondream:latest"
    assert pick_installed_vision_model(["gemma3:4b", "qwen2.5:0.5b"], "qwen2.5vl:3b") == "gemma3:4b"
    assert pick_installed_vision_model(["qwen2.5:0.5b"], "qwen2.5vl:3b") is None
