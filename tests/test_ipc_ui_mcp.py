"""IPC bridge, PySide6 Floating Bar UI, and end-to-end open-desktop MCP tests (10 tests)."""

from __future__ import annotations

import os
import sys
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication

from glide_mcp.bootstrap import OllamaBootstrapStatus
from glide_mcp.config import GlideConfig
from glide_mcp.ipc import LocalIPCClient, LocalIPCServer
from glide_mcp.models import BoundingBox, SessionMode, TeachStep, UIElement, UISnapshot, WindowInfo
from glide_mcp.perception.hittest import HitTestResult
from glide_mcp.perception.windows import list_visible_windows
from glide_mcp.security import RESTRICTED_PROCESSES, SecurityPolicyEngine
from glide_mcp.server import GlideSessionController, mcp as mcp_server
from glide_mcp.ui.floating_bar import GlideFloatingBar
from glide_mcp.ui.overlay import TeachOverlayWindow


class _MockDriver:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def move(self, x: int, y: int) -> None:
        self.calls.append(("move", x, y))

    def click(self, x: int, y: int) -> None:
        self.calls.append(("click", x, y))

    def double_click(self, x: int, y: int) -> None:
        self.calls.append(("double_click", x, y))

    def right_click(self, x: int, y: int) -> None:
        self.calls.append(("right_click", x, y))

    def type_text(self, text: str) -> None:
        self.calls.append(("type_text", text))

    def hotkey(self, keys: list[str]) -> None:
        self.calls.append(("hotkey", tuple(keys)))

    def scroll(self, x: int, y: int, delta: int) -> None:
        self.calls.append(("scroll", x, y, delta))

    def focus(self, hwnd: int) -> bool:
        self.calls.append(("focus", hwnd))
        return True


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    return app


def _make_controller() -> tuple[GlideSessionController, WindowInfo, _MockDriver]:
    win = WindowInfo(
        hwnd=7777,
        title="Slides - Figma",
        process_name="figma.exe",
        pid=5050,
        rect=BoundingBox(left=100, top=80, right=1300, bottom=820),
    )
    snap = UISnapshot(
        window=win,
        elements=[
            UIElement(
                id="e1",
                role="Button",
                name="Export",
                bbox=BoundingBox(left=1150, top=740, right=1260, bottom=780),
            ),
            UIElement(
                id="e2",
                role="ComboBox",
                name="Format",
                value="PNG",
                bbox=BoundingBox(left=1150, top=690, right=1260, bottom=725),
            ),
        ],
        perception_source="uia",
        capture_ms=3.5,
    )
    driver = _MockDriver()
    cfg = GlideConfig(
        llm_backend="deterministic",
        auto_launch_bar=False,
        auto_start_ollama=False,
        enable_corner_failsafe=False,
    )
    ctrl = GlideSessionController(
        config=cfg,
        driver=driver,
        window_lookup_fn=lambda h: win if h == 7777 else None,
        window_list_fn=lambda: [win],
        foreground_fn=lambda: win,
        snapshot_fn=lambda _w: snap,
        hittest_fn=lambda _x, _y: HitTestResult(
            root_hwnd=win.hwnd, window_title=win.title, process_name=win.process_name
        ),
    )
    return ctrl, win, driver


def test_26_ipc_rejects_unauthenticated_client_and_accepts_valid_token() -> None:
    srv = LocalIPCServer()
    port = srv.start()
    try:
        rogue = LocalIPCClient("127.0.0.1", port, token="wrong-token")
        assert rogue.connect() is False
        assert srv.connected_clients == 0

        legit = LocalIPCClient("127.0.0.1", port, token=srv.token)
        assert legit.connect() is True
        time.sleep(0.05)
        assert srv.connected_clients == 1
        legit.close()
    finally:
        srv.stop()


def test_27_ipc_bidirectional_prompt_queue_and_broadcast() -> None:
    received_on_bar: list[dict] = []
    srv = LocalIPCServer()
    port = srv.start()
    client = LocalIPCClient(
        "127.0.0.1",
        port,
        token=srv.token,
        on_message=lambda msg: received_on_bar.append(msg),
    )
    try:
        assert client.connect() is True
        # Start a waiting thread first so IPC enqueues the prompt for the waiting agent
        got: dict[str, str | None] = {"prompt": None}
        import threading

        t = threading.Thread(target=lambda: got.__setitem__("prompt", srv.wait_for_prompt(timeout=2.0)))
        t.start()
        time.sleep(0.05)
        assert client.send({"type": "user_prompt", "text": "Open Chrome and search weather"}) is True
        t.join(timeout=2.0)
        assert got["prompt"] == "Open Chrome and search weather"

        sent_cnt = srv.broadcast({"type": "show_reply", "message": "Opening Chrome on screen..."})
        assert sent_cnt == 1
        time.sleep(0.08)
        assert any(m.get("type") == "show_reply" for m in received_on_bar)
    finally:
        client.close()
        srv.stop()


def test_28_mcp_controller_immediate_act_mode_no_approval_needed() -> None:
    ctrl, _win, driver = _make_controller()
    try:
        # 1. Start session — defaults to ACT mode, NO window approval step required!
        started = ctrl.start_session(mode="act", goal="Open Calculator and click Export")
        assert started["status"] == "started"
        assert started["mode"] == "act"

        # 2. Immediately inspect active screen window without calling approve_window
        state = ctrl.get_session_state()
        assert state["allowed"] is True
        assert 'e1|Button|"Export"' in state["ui_tree_compact"]

        # 3. Execute visible on-screen batch (Win key -> type app -> Enter -> click)
        batch = ctrl.run_action_batch(
            [
                {"action": "hotkey", "keys": ["win"], "wait_ms": 0},
                {"action": "type_text", "text": "Calculator", "wait_ms": 0},
                {"action": "hotkey", "keys": ["enter"], "wait_ms": 0},
                {"action": "click", "element_id": "e1", "wait_ms": 0},
            ]
        )
        assert batch["success"] is True
        assert batch["steps_executed"] == 4
        assert driver.calls == [
            ("hotkey", ("win",)),
            ("type_text", "Calculator"),
            ("hotkey", ("enter",)),
            ("click", 1205, 760),
        ]
    finally:
        ctrl.end_session()


def test_29_mcp_controller_blocks_banking_and_whatsapp_and_asks_user() -> None:
    wa_win = WindowInfo(
        hwnd=8888,
        title="WhatsApp",
        process_name="WhatsApp.exe",
        pid=999,
        rect=BoundingBox(left=100, top=100, right=900, bottom=700),
    )
    cfg = GlideConfig(
        llm_backend="deterministic",
        auto_launch_bar=False,
        auto_start_ollama=False,
        enable_corner_failsafe=False,
    )
    ctrl = GlideSessionController(
        config=cfg,
        driver=_MockDriver(),
        window_lookup_fn=lambda h: wa_win if h == 8888 else None,
        window_list_fn=lambda: [],
        foreground_fn=lambda: wa_win,
    )
    try:
        ctrl.start_session(mode="act")
        state = ctrl.get_session_state()
        assert state["allowed"] is False
        assert state["ask_user_first"] is True

        blocked = ctrl.run_action_batch([{"action": "click", "x": 300, "y": 300, "wait_ms": 0}])
        assert blocked["success"] is False
        assert "Restricted" in (blocked["aborted_reason"] or "")
    finally:
        ctrl.end_session()


def test_30_mcp_controller_teach_mode_and_bar_prompt_flow() -> None:
    ctrl, _win, driver = _make_controller()
    try:
        ctrl.start_session(mode="teach")
        bar_msgs: list[dict] = []
        bar_client = LocalIPCClient("127.0.0.1", ctrl.ipc.port, ctrl.ipc.token, on_message=bar_msgs.append)
        assert bar_client.connect() is True

        import threading

        waited_box: dict = {}
        wt = threading.Thread(
            target=lambda: waited_box.__setitem__("res", ctrl.wait_for_bar_prompt(timeout_seconds=2.0))
        )
        wt.start()
        time.sleep(0.05)
        bar_client.send({"type": "user_prompt", "text": "How do I export as SVG?"})
        wt.join(timeout=2.0)
        waited = waited_box["res"]
        assert waited["received"] is True
        assert waited["state"]["allowed"] is True

        shown = ctrl.show_teach_overlay(
            steps=[{"step_number": 1, "title": "Export", "instruction": "Click Export at bottom-right"}],
            reply_message="Follow these steps:",
        )
        assert shown["shown"] is True
        assert shown["steps_rendered"] == 1

        # Teach mode allows safe scroll/click exploration but blocks typing & hotkeys
        blocked = ctrl.run_action_batch([{"action": "type_text", "text": "hello", "wait_ms": 0}])
        assert blocked["success"] is False
        assert driver.calls == []

        # User toggles bar to ACT mode -> input now works; then kill switch halts it
        bar_client.send({"type": "mode_changed", "mode": "act"})
        time.sleep(0.08)
        assert ctrl.policy.mode == SessionMode.ACT
        ok = ctrl.run_action_batch([{"action": "click", "element_id": "e1", "wait_ms": 0}])
        assert ok["success"] is True

        bar_client.send({"type": "kill_switch", "reason": "Stop now"})
        time.sleep(0.08)
        assert ctrl.policy.is_killed is True
        bar_client.close()
    finally:
        ctrl.end_session()


def test_31_floating_bar_qt_widget_defaults_act_mode_movable_and_clean_teach_card() -> None:
    app = _get_qapp()
    bar = GlideFloatingBar(initial_mode=SessionMode.ACT, start_collapsed=True)
    try:
        bar.show()
        app.processEvents()

        flags = bar.windowFlags()
        assert bool(flags & Qt.WindowType.FramelessWindowHint)
        assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)
        assert bar.mode == SessionMode.ACT
        assert bar.is_collapsed is True  # Starts as compact circular orb at bottom!

        # Click/expand into compact pill chat box (448px wide)
        bar.expand()
        app.processEvents()
        assert bar.is_collapsed is False
        assert bar.pill_frame.width() == 448

        # Verify movable around the screen
        orig_pos = bar.pos()
        bar.move(orig_pos + QPoint(120, -80))
        app.processEvents()
        assert bar.pos() == orig_pos + QPoint(120, -80)

        # Toggle ACT -> TEACH
        bar.toggle_mode()
        assert bar.mode == SessionMode.TEACH
        assert bar.mode_badge.text() == "TEACH"

        # Submitting a prompt auto-collapses back into the circular orb while executing!
        bar.prompt_input.setText("open calculator")
        bar.ipc_client = None  # prevent real OS input by switching back to teach mode
        submitted = bar.submit_prompt()
        assert submitted == "open calculator"
        assert bar.is_collapsed is True
        assert bar.is_executing is True

        # Clean Teach Mode steps render with interactive Prev/Next stepper inside the reply card
        bar.show_teach_steps(
            [
                TeachStep(step_number=1, title="File Menu", instruction="Click File at top-left"),
                TeachStep(step_number=2, title="Export", instruction="Select Export as PDF"),
            ]
        )
        assert bar.is_executing is False
        assert "1. File Menu: Click File at top-left" in bar.reply_label.text()
        assert "Teach Step 1 of 2" in bar.teach_progress_lbl.text()
        bar.next_teach_step()
        assert "2. Export: Select Export as PDF" in bar.reply_label.text()
        assert "Teach Step 2 of 2" in bar.teach_progress_lbl.text()
        bar.prev_teach_step()
        assert "1. File Menu: Click File at top-left" in bar.reply_label.text()
    finally:
        bar.close()


def test_32_teach_overlay_widget_remains_click_through_if_used() -> None:
    app = _get_qapp()
    overlay = TeachOverlayWindow()
    try:
        assert bool(overlay.windowFlags() & Qt.WindowType.WindowTransparentForInput)
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
        overlay.clear_steps()
    finally:
        overlay.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only live Win32 smoke test")
def test_33_real_windows_enumeration_filters_restricted_processes() -> None:
    policy = SecurityPolicyEngine()
    windows = list_visible_windows(policy=policy, include_blocked=False)
    for w in windows:
        assert w.process_name.lower() not in RESTRICTED_PROCESSES
        assert w.is_blocked is False


def test_34_ollama_auto_bootstrap_on_start_session() -> None:
    called = {"count": 0}

    def _fake_bootstrap(**kwargs) -> OllamaBootstrapStatus:
        called["count"] += 1
        return OllamaBootstrapStatus(
            installed=True,
            running=True,
            auto_started=True,
            model_ready=True,
            active_model="qwen2.5:0.5b",
            detail="Auto-started Ollama with qwen2.5:0.5b",
        )

    cfg = GlideConfig(
        llm_backend="auto",
        auto_launch_bar=False,
        auto_start_ollama=True,
    )
    ctrl = GlideSessionController(config=cfg, ollama_bootstrap_fn=_fake_bootstrap)
    try:
        res = ctrl.start_session(mode="act", goal="Auto-start Ollama check")
        assert called["count"] == 1
        assert res["ollama"]["running"] is True
        assert res["ollama"]["active_model"] == "qwen2.5:0.5b"
    finally:
        ctrl.end_session()


def test_35_mcp_instructions_enforce_opt_in_and_on_screen_no_shell_rule() -> None:
    instructions = (mcp_server.instructions or "").lower()
    assert "opt-in" in instructions or "explicitly" in instructions
    assert "never auto-invoke" in instructions
    assert "no background shell" in instructions
    assert "banking" in instructions and "whatsapp" in instructions


def test_37_floating_bar_chat_box_executes_immediately_when_agent_idle() -> None:
    ctrl, _win, driver = _make_controller()
    try:
        ctrl.start_session(mode="act")
        bar_msgs: list[dict] = []
        bar_client = LocalIPCClient(
            "127.0.0.1", ctrl.ipc.port, ctrl.ipc.token, on_message=bar_msgs.append
        )
        assert bar_client.connect() is True

        # Nobody is calling wait_for_bar_prompt() — user types directly in the Floating Bar!
        bar_client.send({"type": "user_prompt", "text": "click Export"})

        # Wait briefly for DirectOnScreenAgent thread to execute the command on screen
        deadline = time.monotonic() + 2.0
        while not driver.calls and time.monotonic() < deadline:
            time.sleep(0.03)

        assert ("click", 1205, 760) in driver.calls
        time.sleep(0.08)
        assert any(m.get("type") == "task_state" and m.get("running") is True for m in bar_msgs)
        assert any(m.get("type") == "task_state" and m.get("running") is False for m in bar_msgs)
        bar_client.close()
    finally:
        ctrl.end_session()


def test_38_async_rolling_summary_never_blocks_hot_path() -> None:
    from glide_mcp.memory.summary import RollingStateMemory

    class _SlowOllama:
        name = "ollama:slow-cpu"

        def summarize(self, prompt: str, max_tokens: int = 160) -> str | None:
            time.sleep(1.5)
            return "Compressed in background"

    mem = RollingStateMemory(llm_backend=_SlowOllama(), async_llm=True)
    for i in range(6):
        mem.record_step(f"Step {i}")

    t0 = time.perf_counter()
    summary = mem.build_summary()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"Hot path blocked for {elapsed_ms:.1f}ms!"
    assert "fast-path" in summary.backend_used


def test_39_fast_command_parser_opens_apps_visibly_via_win_key() -> None:
    from glide_mcp.executor.direct_agent import _parse_fast_command
    from glide_mcp.models import ActionType

    steps = _parse_fast_command("open chrome and search weather today", None)
    assert steps is not None
    assert steps[0].action == ActionType.HOTKEY and steps[0].keys == ["win"]
    assert steps[1].action == ActionType.TYPE_TEXT and steps[1].text == "chrome"
    assert steps[2].action == ActionType.HOTKEY and steps[2].keys == ["enter"]
    assert steps[3].action == ActionType.HOTKEY and steps[3].keys == ["ctrl", "l"]
    assert steps[4].action == ActionType.TYPE_TEXT and steps[4].text == "weather today"
    assert steps[5].action == ActionType.HOTKEY and steps[5].keys == ["enter"]


def test_40_local_skill_cache_saves_and_replays_zero_api(tmp_path) -> None:
    from glide_mcp.memory.skill_cache import LocalSkillCache

    cache_file = tmp_path / "skills.json"
    cache = LocalSkillCache(path=cache_file)
    ctrl, _win, driver = _make_controller()
    ctrl.skill_cache = cache
    ctrl.direct_agent.skill_cache = cache
    try:
        ctrl.start_session(mode="act", include_initial_state=False)
        res = ctrl.run_action_batch(
            [
                {"action": "hotkey", "keys": ["ctrl", "t"], "wait_ms": 0},
                {"action": "type_text", "text": "github.com", "wait_ms": 0},
                {"action": "hotkey", "keys": ["enter"], "wait_ms": 0},
            ],
            save_as_skill="open github tab",
        )
        assert res["success"] is True
        assert cache.count == 1

        driver.calls.clear()
        reply, replay_res = ctrl.direct_agent.handle_command("open github tab")
        assert replay_res is not None and replay_res.success is True
        assert "Replayed saved macro" in reply
        assert driver.calls == [
            ("hotkey", ("ctrl", "t")),
            ("type_text", "github.com"),
            ("hotkey", ("enter",)),
        ]
    finally:
        ctrl.end_session()


def test_41_start_session_returns_initial_ui_state_in_single_turn() -> None:
    ctrl, _win, _driver = _make_controller()
    try:
        res = ctrl.start_session(mode="act", goal="Quick export", include_initial_state=True)
        assert res["initial_state"] is not None
        assert res["initial_state"]["allowed"] is True
        assert 'e1|Button|"Export"' in res["initial_state"]["ui_tree_compact"]
    finally:
        ctrl.end_session()


def test_45_capture_screen_downscales_jpeg_and_blocks_banking_whatsapp() -> None:
    import base64

    ctrl, _win, _driver = _make_controller()
    try:
        shot = ctrl.capture_screen(full_screen=False, max_width=640)
        assert shot["allowed"] is True
        assert shot["mime_type"] == "image/jpeg"
        assert shot["width"] <= 640
        raw_bytes = base64.b64decode(shot["image_base64"])
        assert raw_bytes[:2] == b"\xff\xd8"  # Valid JPEG header
    finally:
        ctrl.end_session()

    # Must strictly block screenshots on Banking / WhatsApp!
    bank_win = WindowInfo(
        hwnd=9090,
        title="HDFC Bank NetBanking - Chrome",
        process_name="chrome.exe",
        rect=BoundingBox(left=100, top=100, right=900, bottom=700),
    )
    bank_ctrl = GlideSessionController(
        config=GlideConfig(llm_backend="deterministic", auto_launch_bar=False, auto_start_ollama=False),
        foreground_fn=lambda: bank_win,
    )
    blocked = bank_ctrl.capture_screen()
    assert blocked["allowed"] is False
    assert blocked["ask_user_first"] is True


def test_60_act_mode_see_this_page_always_replies_to_bar() -> None:
    ctrl, _win, _driver = _make_controller()
    try:
        ctrl.start_session(mode="act", include_initial_state=False)
        bar_msgs: list[dict] = []
        bar_client = LocalIPCClient(
            "127.0.0.1", ctrl.ipc.port, ctrl.ipc.token, on_message=bar_msgs.append
        )
        assert bar_client.connect() is True

        # User types "see this page" in ACT mode -> MUST reply visibly to the bar!
        bar_client.send({"type": "user_prompt", "text": "see this page"})
        deadline = time.monotonic() + 2.0
        while not any(m.get("type") == "show_reply" for m in bar_msgs) and time.monotonic() < deadline:
            time.sleep(0.03)

        replies = [m.get("message", "") for m in bar_msgs if m.get("type") == "show_reply"]
        assert replies, "Expected visible show_reply for 'see this page' in ACT mode"
        assert "Slides - Figma" in replies[-1] or "Export" in replies[-1]
        bar_client.close()
    finally:
        ctrl.end_session()


def test_61_auto_window_watcher_reads_new_tab_and_skips_blocked_sites() -> None:
    tab1 = WindowInfo(
        hwnd=501,
        title="GitHub - Microsoft Edge",
        process_name="msedge.exe",
        rect=BoundingBox(left=0, top=0, right=1280, bottom=800),
    )
    tab2_bank = WindowInfo(
        hwnd=501,
        title="HDFC Bank NetBanking - Microsoft Edge",
        process_name="msedge.exe",
        rect=BoundingBox(left=0, top=0, right=1280, bottom=800),
    )
    tab3_docs = WindowInfo(
        hwnd=501,
        title="Python Docs - Microsoft Edge",
        process_name="msedge.exe",
        rect=BoundingBox(left=0, top=0, right=1280, bottom=800),
    )
    current = {"win": tab1}
    read_titles: list[str] = []

    def _snap(w: WindowInfo) -> UISnapshot:
        read_titles.append(w.title)
        return UISnapshot(
            window=w,
            elements=[
                UIElement(
                    id="e1",
                    role="Button",
                    name="New",
                    bbox=BoundingBox(left=100, top=100, right=160, bottom=130),
                )
            ],
        )

    ctrl = GlideSessionController(
        config=GlideConfig(llm_backend="deterministic", auto_launch_bar=False, auto_start_ollama=False),
        foreground_fn=lambda: current["win"],
        snapshot_fn=_snap,
    )
    try:
        ctrl.start_session(mode="act", include_initial_state=False)
        # 1. Opens GitHub tab -> auto-read!
        assert ctrl._poll_window_watcher_once() is True
        # Same tab unchanged -> no duplicate read!
        assert ctrl._poll_window_watcher_once() is False
        # 2. Switches to HDFC Bank NetBanking -> SKIPPED automatically!
        current["win"] = tab2_bank
        assert ctrl._poll_window_watcher_once() is False
        # 3. Switches to Python Docs tab -> auto-read immediately!
        current["win"] = tab3_docs
        assert ctrl._poll_window_watcher_once() is True

        assert read_titles == ["GitHub - Microsoft Edge", "Python Docs - Microsoft Edge"]
        assert ctrl._auto_read_count == 2
    finally:
        ctrl.end_session()


def test_62_persistent_wait_stays_connected_until_explicit_disconnect() -> None:
    ctrl, _win, _driver = _make_controller()
    try:
        ctrl.start_session(mode="act", include_initial_state=False)
        # Normal short timeout while active -> disconnected MUST be False (stay connected!)
        idle = ctrl.wait_for_bar_prompt(timeout_seconds=0.12)
        assert idle["received"] is False
        assert idle["disconnected"] is False
        assert idle["session_active"] is True

        # User types "disconnect" in the orb while agent is waiting -> cleanly disconnects!
        bar_client = LocalIPCClient("127.0.0.1", ctrl.ipc.port, ctrl.ipc.token)
        assert bar_client.connect() is True
        import threading

        disc_box: dict = {}
        dt = threading.Thread(
            target=lambda: disc_box.__setitem__("res", ctrl.wait_for_bar_prompt(timeout_seconds=2.0))
        )
        dt.start()
        time.sleep(0.05)
        bar_client.send({"type": "user_prompt", "text": "disconnect"})
        dt.join(timeout=2.0)
        disc = disc_box["res"]
        assert disc["disconnected"] is True
        assert ctrl.is_active is False
        bar_client.close()
    finally:
        ctrl.end_session()


def test_63_local_llm_json_mode_plans_clean_steps() -> None:
    from glide_mcp.executor.direct_agent import _plan_with_local_llm
    from glide_mcp.models import ActionType

    class _FakeJsonLLM:
        name = "ollama:qwen3.5:4b"

        def summarize(self, prompt: str, max_tokens: int = 220, format_json: bool = False) -> str | None:
            assert format_json is True
            return '{"steps": [{"action": "click", "element_id": "e1"}], "done": false}'

    ctrl, win, _ = _make_controller()
    snap = ctrl._capture_snapshot_internal(win)
    steps = _plan_with_local_llm("click export button", snap, _FakeJsonLLM())
    assert len(steps) == 1
    assert steps[0].action == ActionType.CLICK
    assert steps[0].element_id == "e1"


def test_64_teach_mode_persists_until_user_changes_mode() -> None:
    import threading

    ctrl, _win, _driver = _make_controller()
    try:
        ctrl.start_session(mode="act", include_initial_state=False)
        bar_client = LocalIPCClient("127.0.0.1", ctrl.ipc.port, ctrl.ipc.token)
        assert bar_client.connect() is True

        # User submits a prompt while in TEACH mode -> server syncs & locks TEACH mode
        res_box: dict = {}
        t = threading.Thread(
            target=lambda: res_box.__setitem__("res", ctrl.wait_for_bar_prompt(timeout_seconds=2.0))
        )
        t.start()
        time.sleep(0.05)
        bar_client.send({"type": "user_prompt", "text": "teach me this page", "mode": "teach"})
        t.join(timeout=2.0)

        got = res_box["res"]
        assert got["received"] is True
        assert got["mode"] == "teach"
        assert got["state"]["mode"] == "teach"
        assert "mode_note" in got
        assert ctrl.policy.mode == SessionMode.TEACH

        # Calling start_session(mode="act") while session is active must NOT override user's TEACH mode
        restarted = ctrl.start_session(mode="act", include_initial_state=False)
        assert restarted["mode"] == "teach"
        assert ctrl.policy.mode == SessionMode.TEACH

        # Only when the user explicitly switches mode in the orb does it change to ACT
        bar_client.send({"type": "mode_changed", "mode": "act"})
        deadline = time.monotonic() + 1.0
        while ctrl.policy.mode != SessionMode.ACT and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ctrl.policy.mode == SessionMode.ACT

        bar_client.close()
    finally:
        ctrl.end_session()


def test_65_floating_bar_ignores_server_mode_override_after_user_toggle() -> None:
    _get_qapp()
    bar = GlideFloatingBar(initial_mode=SessionMode.ACT)
    try:
        # User manually switches to TEACH mode
        bar.toggle_mode()
        assert bar.mode == SessionMode.TEACH

        # Server broadcasts session_update with mode="act" -> MUST NOT override user's choice!
        bar._handle_ipc_message({"type": "session_update", "mode": "act"})
        assert bar.mode == SessionMode.TEACH
    finally:
        bar.close()


def test_66_scan_page_for_teach_scrolls_deduplicates_and_returns_to_top() -> None:
    from glide_mcp.models import BoundingBox, UIElement, UISnapshot, WindowInfo

    win = WindowInfo(
        hwnd=999,
        title="Demo Web App - Edge",
        process_name="msedge.exe",
        rect=BoundingBox(left=0, top=0, right=1280, bottom=800),
    )

    pages = [
        [
            UIElement(id="e1", role="Text", name="Hero Title", bbox=BoundingBox(left=100, top=100, right=400, bottom=140)),
            UIElement(id="e2", role="Button", name="Get Started", bbox=BoundingBox(left=100, top=200, right=240, bottom=240)),
        ],
        [
            UIElement(id="e1", role="Text", name="Features Section", bbox=BoundingBox(left=100, top=100, right=400, bottom=140)),
            UIElement(id="e2", role="Link", name="Pricing", bbox=BoundingBox(left=100, top=200, right=240, bottom=240)),
        ],
        [
            UIElement(id="e1", role="Text", name="Footer Privacy", bbox=BoundingBox(left=100, top=100, right=400, bottom=140)),
            UIElement(id="e2", role="Link", name="GitHub", bbox=BoundingBox(left=100, top=200, right=240, bottom=240)),
        ],
    ]
    scroll_pos = {"idx": 0}

    class _ScrollDriver:
        def __init__(self) -> None:
            self.scrolls: list[int] = []

        def move(self, x: int, y: int) -> None: ...
        def click(self, x: int, y: int, double: bool = False, right: bool = False) -> None: ...
        def type_text(self, text: str) -> None: ...
        def hotkey(self, keys: list[str]) -> None: ...
        def focus(self, hwnd: int) -> bool:
            return True

        def scroll(self, x: int, y: int, delta: int) -> None:
            self.scrolls.append(delta)
            if delta < 0:
                scroll_pos["idx"] = min(len(pages) - 1, scroll_pos["idx"] + 1)
            else:
                scroll_pos["idx"] = max(0, scroll_pos["idx"] - 1)

    driver = _ScrollDriver()
    cfg = GlideConfig(auto_launch_bar=False, auto_start_ollama=False)
    ctrl = GlideSessionController(
        config=cfg,
        driver=driver,
        window_lookup_fn=lambda _h: win,
        window_list_fn=lambda: [win],
        foreground_fn=lambda: win,
        snapshot_fn=lambda w: UISnapshot(window=w, elements=list(pages[scroll_pos["idx"]])),
    )
    try:
        ctrl.start_session(mode="teach", include_initial_state=False)
        res = ctrl.scan_page_for_teach(max_scrolls=6, scroll_delta=-6, return_to_top=True)
        assert res["ok"] is True
        assert res["mode"] == "teach"
        assert ctrl.policy.mode == SessionMode.TEACH
        assert res["returned_to_top"] is True
        assert scroll_pos["idx"] == 0
        assert res["total_unique_items"] == 6
        names = [c["name"] for c in res["interactive_controls"]]
        assert "Get Started" in names
        assert "Pricing" in names
        assert "GitHub" in names
        # Stopped early once bottom was reached (2 scrolls down to page 2 + 1 confirming bottom = 3, < max_scrolls=6)
        assert res["scrolls_performed"] == 3
    finally:
        ctrl.end_session()
