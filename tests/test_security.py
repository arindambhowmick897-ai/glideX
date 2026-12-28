"""Security & policy tests: open desktop access EXCEPT Banking & WhatsApp (ask first)."""

from __future__ import annotations

from glide_mcp.models import ActionStep, ActionType, BoundingBox, SessionMode, UIElement, WindowInfo
from glide_mcp.security import SecurityPolicyEngine, redact_secrets


def _make_window(
    hwnd: int = 1001,
    title: str = "Quarterly Report - Notepad",
    process_name: str = "notepad.exe",
    rect: BoundingBox | None = None,
) -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd,
        title=title,
        process_name=process_name,
        pid=4242,
        rect=rect or BoundingBox(left=100, top=100, right=900, bottom=700),
    )


def test_01_open_desktop_access_without_upfront_window_approval() -> None:
    policy = SecurityPolicyEngine()
    assert policy.mode == SessionMode.ACT
    # Agent can immediately inspect and act anywhere on screen without manual approval
    assert policy.check_perception_allowed(target_window=_make_window()).allowed is True
    step = ActionStep(action=ActionType.CLICK, x=200, y=200)
    assert policy.check_action_allowed(step, resolved_xy=(200, 200), active_window=_make_window()).allowed is True


def test_02_block_whatsapp_and_ask_first() -> None:
    policy = SecurityPolicyEngine()
    wa_proc = _make_window(hwnd=2001, title="Chat", process_name="WhatsApp.exe")
    wa_web = _make_window(hwnd=2002, title="WhatsApp Web - Google Chrome", process_name="chrome.exe")

    for w in (wa_proc, wa_web):
        dec = policy.check_perception_allowed(target_window=w)
        assert dec.allowed is False
        assert dec.ask_user_first is True
        act = policy.check_action_allowed(
            ActionStep(action=ActionType.CLICK, x=300, y=300),
            resolved_xy=(300, 300),
            active_window=w,
        )
        assert act.allowed is False
        assert act.ask_user_first is True


def test_03_block_banking_and_payment_windows_until_user_confirms() -> None:
    policy = SecurityPolicyEngine()
    for bad_title in (
        "HDFC Bank NetBanking - Chrome",
        "ICICI Bank Internet Banking - Edge",
        "PayPal Checkout - Pay Now",
        "OnlineSBI - Personal Banking",
        "UPI Payment Gateway",
    ):
        win = _make_window(hwnd=3001, title=bad_title, process_name="chrome.exe")
        dec = policy.check_perception_allowed(target_window=win)
        assert dec.allowed is False, f"Banking/payment title '{bad_title}' must ask user first"
        assert dec.ask_user_first is True

    # LLM alone cannot bypass Banking via allow_restricted=True (prompt-injection defense)
    bank_win = _make_window(hwnd=3009, title="HDFC Bank NetBanking - Chrome", process_name="chrome.exe")
    assert policy.approve_window(bank_win, allow_restricted=True, human_verified=False).allowed is False

    # Once the HUMAN explicitly clicks Allow on the orb (human_verified=True), access unlocks!
    assert policy.approve_window(bank_win, allow_restricted=True, human_verified=True).allowed is True
    assert policy.check_perception_allowed(target_window=bank_win).allowed is True


def test_04_normal_apps_browsers_and_terminals_are_allowed() -> None:
    policy = SecurityPolicyEngine()
    for title, proc in (
        ("Google Chrome", "chrome.exe"),
        ("Visual Studio Code", "Code.exe"),
        ("File Explorer", "explorer.exe"),
        ("Calculator", "ApplicationFrameHost.exe"),
        ("Spotify", "Spotify.exe"),
        ("Windows PowerShell", "powershell.exe"),
    ):
        win = _make_window(title=title, process_name=proc)
        assert policy.check_perception_allowed(target_window=win).allowed is True


def test_05_full_screen_navigation_allows_taskbar_and_start_menu_coordinates() -> None:
    policy = SecurityPolicyEngine()
    win = _make_window(rect=BoundingBox(left=200, top=200, right=800, bottom=600))
    # Clicking taskbar at bottom of screen (outside the active window rect) is ALLOWED!
    for screen_xy in ((25, 1060), (960, 1060), (1850, 20), (50, 50)):
        res = policy.check_action_allowed(
            ActionStep(action=ActionType.CLICK, x=screen_xy[0], y=screen_xy[1]),
            resolved_xy=screen_xy,
            active_window=win,
        )
        assert res.allowed is True, f"Full-screen coord {screen_xy} should be allowed"


def test_06_teach_mode_allows_safe_explore_and_blocks_typing_hotkeys() -> None:
    policy = SecurityPolicyEngine()
    policy.set_mode(SessionMode.TEACH)
    win = _make_window()

    for step in (
        ActionStep(action=ActionType.CLICK, x=300, y=300),
        ActionStep(action=ActionType.SCROLL, x=300, y=300, scroll_delta=-3),
    ):
        res = policy.check_action_allowed(step, resolved_xy=(300, 300), active_window=win)
        assert res.allowed is True

    for step in (
        ActionStep(action=ActionType.TYPE_TEXT, text="hello"),
        ActionStep(action=ActionType.HOTKEY, keys=["win"]),
        ActionStep(action=ActionType.RIGHT_CLICK, x=300, y=300),
    ):
        res = policy.check_action_allowed(step, resolved_xy=(300, 300), active_window=win)
        assert res.allowed is False
        assert "TEACH" in res.reason


def test_07_win_key_and_app_opening_hotkeys_allowed_in_act_mode() -> None:
    policy = SecurityPolicyEngine()
    policy.set_mode(SessionMode.ACT)
    win = _make_window()
    for keys in (["win"], ["win", "s"], ["alt", "tab"], ["ctrl", "l"], ["enter"]):
        res = policy.check_action_allowed(
            ActionStep(action=ActionType.HOTKEY, keys=keys),
            active_window=win,
        )
        assert res.allowed is True, f"Navigation hotkey {keys} must be allowed in ACT mode"


def test_08_mid_session_switch_to_banking_or_whatsapp_blocks_next_action() -> None:
    policy = SecurityPolicyEngine()
    policy.set_mode(SessionMode.ACT)
    safe_win = _make_window(hwnd=555, title="YouTube - Chrome", process_name="chrome.exe")
    assert policy.check_action_allowed(
        ActionStep(action=ActionType.CLICK, x=400, y=400),
        resolved_xy=(400, 400),
        active_window=safe_win,
    ).allowed is True

    # Browser navigates to WhatsApp Web -> immediately blocked & asks user!
    wa_win = _make_window(hwnd=555, title="WhatsApp - Chrome", process_name="chrome.exe")
    blocked = policy.check_action_allowed(
        ActionStep(action=ActionType.CLICK, x=400, y=400),
        resolved_xy=(400, 400),
        active_window=wa_win,
    )
    assert blocked.allowed is False
    assert blocked.ask_user_first is True


def test_09_destructive_hotkeys_and_payment_buttons_ask_confirmation() -> None:
    policy = SecurityPolicyEngine()
    policy.set_mode(SessionMode.ACT)
    win = _make_window()

    for keys in (["shift", "delete"], ["ctrl", "alt", "del"]):
        blocked = policy.check_action_allowed(
            ActionStep(action=ActionType.HOTKEY, keys=keys), active_window=win
        )
        assert blocked.allowed is False
        # LLM alone cannot bypass destructive guard without human orb confirmation
        still_blocked = policy.check_action_allowed(
            ActionStep(action=ActionType.HOTKEY, keys=keys, allow_destructive=True),
            active_window=win,
        )
        assert still_blocked.allowed is False
        # Human clicks Allow Once on orb -> permitted once!
        policy.confirm_destructive_once()
        confirmed = policy.check_action_allowed(
            ActionStep(action=ActionType.HOTKEY, keys=keys),
            active_window=win,
        )
        assert confirmed.allowed is True

    pay_btn = UIElement(
        id="e9",
        role="Button",
        name="Pay Now",
        bbox=BoundingBox(left=200, top=200, right=320, bottom=240),
    )
    assert (
        policy.check_action_allowed(
            ActionStep(action=ActionType.CLICK, element_id="e9"),
            target_element=pay_btn,
            resolved_xy=pay_btn.bbox.center,
            active_window=win,
        ).allowed
        is False
    )


def test_10_mouse_corner_failsafe_and_kill_switch_halt_everything() -> None:
    policy = SecurityPolicyEngine()
    policy.set_mode(SessionMode.ACT)
    win = _make_window()

    res = policy.check_action_allowed(
        ActionStep(action=ActionType.CLICK, x=300, y=300),
        resolved_xy=(300, 300),
        cursor_xy=(2, 3),
        active_window=win,
    )
    assert res.allowed is False
    assert policy.is_killed is True
    assert policy.check_perception_allowed(target_window=win).allowed is False

    policy.reset_kill_switch()
    policy.set_mode(SessionMode.ACT)
    policy.trigger_kill_switch("Manual stop")
    assert policy.mode == SessionMode.TEACH


def test_36_redacts_inline_api_keys_from_ui_values() -> None:
    raw = "MODE=real LLM_API_KEY=sk-proj-1234567890abcdef123456 TOKEN: secret_val_99"
    cleaned = redact_secrets(raw)
    assert cleaned is not None
    assert "sk-proj-1234567890abcdef123456" not in cleaned
    assert "secret_val_99" not in cleaned
    assert "[REDACTED]" in cleaned
