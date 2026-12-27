"""Live on-screen test of Glide MCP on Windows (Calculator + real Floating Bar + real Teach Overlay + Ollama).

Run:
    uv run --no-sync python examples/live_demo.py
"""

from __future__ import annotations

import json
import subprocess
import time

from glide_mcp.config import GlideConfig
from glide_mcp.perception.windows import focus_window, list_visible_windows
from glide_mcp.server import GlideSessionController


def main() -> None:
    # 1. Start Windows Calculator as a clean, safe target window
    subprocess.Popen(["calc.exe"])
    time.sleep(1.5)

    # 2. Start Glide MCP session in TEACH mode (auto-starts Ollama + spawns visible Floating Bar)
    cfg = GlideConfig(
        llm_backend="auto",
        ollama_model="qwen2.5:0.5b",
        llm_timeout_seconds=12.0,
        auto_start_ollama=True,
        auto_launch_bar=True,
    )
    ctrl = GlideSessionController(config=cfg)
    started = ctrl.start_session(mode="teach", goal="Live Teach Mode verification on Calculator")
    print("[1] Session started:", json.dumps(started["ollama"], indent=2))

    # Give the Floating Bar time to connect over authenticated IPC
    deadline = time.monotonic() + 8.0
    while ctrl.ipc.connected_clients == 0 and time.monotonic() < deadline:
        time.sleep(0.2)
    print(f"[2] Floating Bar connected clients: {ctrl.ipc.connected_clients}")

    # 3. Locate Calculator window and grant scoped access to ONLY Calculator
    windows = list_visible_windows(policy=ctrl.policy, include_blocked=False)
    calc_win = next(
        (
            w
            for w in windows
            if "calculator" in w.title.lower() or "calc" in w.process_name.lower()
        ),
        None,
    )
    if calc_win is None:
        print("ERROR: Calculator window not found! Visible windows:", [(w.title, w.process_name) for w in windows[:6]])
        ctrl.end_session()
        return

    focus_window(calc_win.hwnd)
    time.sleep(0.3)

    approved = ctrl.approve_window(calc_win.hwnd)
    print(f"[3] Approved ONLY Calculator: allowed={approved['allowed']} title='{calc_win.title}'")

    # 4. Run live Windows UI Automation inspection + live Ollama rolling summary
    state = ctrl.get_session_state(include_ui_tree=True)
    print(
        f"[4] Live UIA capture: {state['capture_ms']} ms | "
        f"kept={state['ui_element_count']} elements (pruned {state['ui_pruned_nodes']} raw nodes) | "
        f"summary_backend={state['summary_backend']} ({state['summary_tokens']} tokens)"
    )
    print("    Compact UI elements preview:")
    for line in state["ui_tree_compact"].splitlines()[:8]:
        print("      ", line)
    print(f"    Live Rolling Summary ({state['summary_backend']}):")
    for line in state["rolling_summary"].splitlines():
        print("      ", line)

    # 5. Draw live click-through Teaching Mode highlights on real buttons inside Calculator
    teach_targets = []
    if ctrl._last_snapshot and ctrl._last_snapshot.elements:
        preferred = [
            e
            for e in ctrl._last_snapshot.elements
            if e.role == "Button" and e.name in ("Seven", "Plus", "Five", "Equals", "Clear")
        ]
        chosen = (preferred or ctrl._last_snapshot.elements)[:3]
        for idx, el in enumerate(chosen, start=1):
            teach_targets.append(
                {
                    "step_number": idx,
                    "element_id": el.id,
                    "title": f"Press {el.name or el.id}",
                    "instruction": "Click right through this highlight — Teach Mode is read-only!",
                }
            )

    overlay_res = ctrl.show_teach_overlay(
        steps=teach_targets,
        reply_message=(
            f"Live Teach Mode on {calc_win.title} | "
            f"{state['ui_element_count']} controls in {state['capture_ms']}ms | "
            f"Local LLM: {state['summary_backend']}"
        ),
    )
    print(f"[5] Live Teach Overlay shown: {overlay_res['steps_rendered']} highlight(s)")
    print("[6] Keeping Floating Bar + Teach Overlay visible on your screen for 8 seconds...")
    time.sleep(8.0)

    # 6. Cleanly close session
    ctrl.end_session()
    print("[7] Live test complete and cleaned up cleanly.")


if __name__ == "__main__":
    main()
