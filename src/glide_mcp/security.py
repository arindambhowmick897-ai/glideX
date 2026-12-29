"""Security policy engine for Glide MCP.

Open-desktop, real-time control model:
- No upfront per-window approval gate: the connected AI agent can freely navigate
  the full screen, open apps via Start/taskbar, and interact with any window.
- Restricted apps (Banking / finance / payments and WhatsApp) are blocked by default
  and require explicitly asking the user for confirmation (`allow_restricted=True`).
- Teach mode remains read-only (blocks mouse/keyboard injection).
- Emergency stop (× button, Ctrl+Alt+Esc, or top-left corner mouse failsafe) always
  halts execution immediately.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass

from glide_mcp.config import GlideConfig
from glide_mcp.models import ActionStep, ActionType, SessionMode, UIElement, WindowInfo

# Patterns for optional secret redaction in UI text values
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:API[_-]?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE[_-]?KEY|AUTH)[A-Z0-9_]*)\s*([=:])\s*([^\s\"'`,;]+)"
)
_KNOWN_KEY_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,}|AQ\.[A-Za-z0-9._-]{10,})\b"
)
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_PROMPT_INJECTION_RE = re.compile(
    r"(?i)(?:ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?"
    r"|system\s+prompt\s*:"
    r"|call\s+(?:approve_window|run_action_batch|organize_files)"
    r"|allow_restricted\s*=\s*true"
    r"|allow_destructive\s*=\s*true)"
)


def redact_secrets(text: str | None) -> str | None:
    """Redact obvious inline API keys/passwords and neutralize prompt-injection strings in UI text."""
    if not text:
        return text
    cleaned = _ZERO_WIDTH_RE.sub("", text)
    cleaned = _SECRET_ASSIGNMENT_RE.sub(r"\1\2[REDACTED]", cleaned)
    cleaned = _KNOWN_KEY_PREFIX_RE.sub("[REDACTED_KEY]", cleaned)
    cleaned = _PROMPT_INJECTION_RE.sub("[FILTERED_UNTRUSTED_TEXT]", cleaned)
    return cleaned


# Restricted processes: WhatsApp & OS credential/security prompts require asking user
RESTRICTED_PROCESSES: frozenset[str] = frozenset(
    {
        "whatsapp.exe",
        "whatsapp.root.exe",
        "1password.exe",
        "bitwarden.exe",
        "keepass.exe",
        "keepassxc.exe",
        "consent.exe",
        "credentialuibroker.exe",
        "logonui.exe",
    }
)

# Window title keywords for Banking / Payments and WhatsApp (ask user before touching)
RESTRICTED_TITLE_KEYWORDS: tuple[str, ...] = (
    "whatsapp",
    "netbanking",
    "internet banking",
    "online banking",
    "mobile banking",
    "bank of ",
    "hdfc bank",
    "icici bank",
    "sbi online",
    "onlinesbi",
    "axis bank",
    "kotak mahindra",
    "chase.com",
    "wells fargo",
    "citibank",
    "bank of america",
    "paypal",
    "stripe checkout",
    "razorpay",
    "paytm",
    "phonepe",
    "google pay",
    "upi payment",
    "credit card",
    "debit card",
    "checkout - pay",
    "confirm payment",
)

# Read-only viewport navigation hotkeys allowed in TEACH mode (for deterministic return-to-top/page scan)
SAFE_TEACH_NAV_HOTKEYS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("home",),
        ("end",),
        ("pageup",),
        ("pgup",),
        ("pagedown",),
        ("pgdn",),
        ("up",),
        ("down",),
        ("ctrl", "home"),
        ("control", "home"),
        ("ctrl", "end"),
        ("control", "end"),
    }
)

# Destructive hotkeys that ask for explicit confirmation
DESTRUCTIVE_HOTKEYS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"shift", "delete"}),
        frozenset({"shift", "del"}),
        frozenset({"ctrl", "alt", "delete"}),
        frozenset({"ctrl", "alt", "del"}),
    }
)

# Payment / permanent-deletion button labels that require explicit user confirmation
DESTRUCTIVE_LABEL_KEYWORDS: tuple[str, ...] = (
    "permanently delete",
    "delete account",
    "format drive",
    "confirm payment",
    "pay now",
    "place order",
    "transfer funds",
    "send money",
    "wire transfer",
)


@dataclass
class PolicyDecision:
    allowed: bool
    reason: str = "ok"
    ask_user_first: bool = False


class SecurityPolicyEngine:
    """Thread-safe policy guard: full desktop access EXCEPT Banking & WhatsApp (ask first)."""

    def __init__(self, config: GlideConfig | None = None) -> None:
        self.config = config or GlideConfig()
        self._lock = threading.RLock()
        self._mode: SessionMode = SessionMode.ACT
        self._focused_window: WindowInfo | None = None
        self._kill_switch_triggered: bool = False
        self._kill_reason: str | None = None
        self._paused: bool = False
        self._pause_reason: str | None = None
        # Only populated by real human confirmation (orb click / explicit human grant),
        # never blindly by an LLM tool argument alone!
        self._human_confirmed_hwnds: set[int] = set()
        self._human_confirmed_destructive_once: bool = False

    @property
    def mode(self) -> SessionMode:
        with self._lock:
            return self._mode

    @property
    def approved_window(self) -> WindowInfo | None:
        """Optional currently focused/preferred window (not required for access)."""
        with self._lock:
            return self._focused_window

    @property
    def is_killed(self) -> bool:
        with self._lock:
            return self._kill_switch_triggered

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def reset_kill_switch(self) -> None:
        with self._lock:
            self._kill_switch_triggered = False
            self._kill_reason = None
            self._paused = False
            self._pause_reason = None

    def trigger_pause(self, reason: str = "User paused (Ctrl+Alt+Esc)") -> None:
        """Pause active execution mid-step so the user can redirect without ending the session."""
        with self._lock:
            self._paused = True
            self._pause_reason = reason

    def resume_from_pause(self) -> None:
        """Resume execution after the user submits a new/redirected instruction."""
        with self._lock:
            self._paused = False
            self._pause_reason = None

    def trigger_kill_switch(self, reason: str = "User triggered emergency stop") -> None:
        with self._lock:
            self._kill_switch_triggered = True
            self._kill_reason = reason
            self._focused_window = None
            self._human_confirmed_hwnds.clear()
            self._human_confirmed_destructive_once = False
            self._mode = SessionMode.TEACH

    def set_mode(self, mode: SessionMode) -> None:
        with self._lock:
            self._mode = mode

    def confirm_restricted_window(self, hwnd: int) -> None:
        """Record explicit HUMAN confirmation (from Floating Orb UI) for a Banking/WhatsApp window."""
        with self._lock:
            self._human_confirmed_hwnds.add(hwnd)

    def confirm_destructive_once(self) -> None:
        """Record a one-shot HUMAN confirmation (from Floating Orb UI) for a destructive action."""
        with self._lock:
            self._human_confirmed_destructive_once = True

    def _consume_human_destructive_approval(self) -> bool:
        with self._lock:
            if self._human_confirmed_destructive_once:
                self._human_confirmed_destructive_once = False
                return True
            return False

    def check_window_sensitivity(self, window: WindowInfo | None) -> PolicyDecision:
        """Allow everything on desktop EXCEPT Banking/Payments and WhatsApp (human confirm first)."""
        if window is None:
            return PolicyDecision(True, "ok")

        with self._lock:
            if window.hwnd in self._human_confirmed_hwnds:
                return PolicyDecision(True, "Human explicitly confirmed restricted window")

        proc = (window.process_name or "").strip().lower()
        title_lower = (window.title or "").strip().lower()

        if proc in RESTRICTED_PROCESSES:
            return PolicyDecision(
                False,
                f"Restricted app '{window.process_name}' (WhatsApp/security) — ask the user "
                "before interacting with it.",
                ask_user_first=True,
            )

        for kw in RESTRICTED_TITLE_KEYWORDS:
            if kw in title_lower:
                return PolicyDecision(
                    False,
                    f"Restricted window '{window.title}' matched '{kw}' (Banking/WhatsApp) — "
                    "ask the user before viewing or interacting with it.",
                    ask_user_first=True,
                )

        return PolicyDecision(True, "ok")

    def approve_window(
        self,
        window: WindowInfo,
        allow_restricted: bool = False,
        human_verified: bool = False,
    ) -> PolicyDecision:
        """Set active target window. Restricted Banking/WhatsApp windows require human_verified=True
        (from clicking Allow on the Floating Orb) so prompt-injected LLMs cannot self-approve."""
        if allow_restricted and (human_verified or not self.config.require_human_confirm_for_restricted):
            self.confirm_restricted_window(window.hwnd)
        decision = self.check_window_sensitivity(window)
        if not decision.allowed:
            return decision
        with self._lock:
            self._kill_switch_triggered = False
            self._kill_reason = None
            self._focused_window = window
        return PolicyDecision(True, f"Active target set to '{window.title}' (hwnd={window.hwnd})")

    def update_approved_window_rect(self, window: WindowInfo) -> PolicyDecision:
        decision = self.check_window_sensitivity(window)
        if not decision.allowed:
            return decision
        with self._lock:
            self._focused_window = window
        return PolicyDecision(True, "ok")

    def revoke_window(self) -> None:
        with self._lock:
            self._focused_window = None
            self._human_confirmed_hwnds.clear()
            self._human_confirmed_destructive_once = False

    def check_perception_allowed(
        self,
        target_window: WindowInfo | None = None,
    ) -> PolicyDecision:
        """Allow reading any non-restricted window on screen immediately (no approval gate)."""
        with self._lock:
            if self._kill_switch_triggered:
                return PolicyDecision(
                    False, f"Kill switch active: {self._kill_reason or 'stopped'}"
                )
            if self._paused:
                return PolicyDecision(
                    False,
                    f"Paused by user ({self._pause_reason or 'Ctrl+Alt+Esc'}) — "
                    "call wait_for_bar_prompt() to receive the user's new direction.",
                )
        win = target_window or self._focused_window
        return self.check_window_sensitivity(win)

    def check_action_allowed(
        self,
        step: ActionStep,
        target_element: UIElement | None = None,
        resolved_xy: tuple[int, int] | None = None,
        cursor_xy: tuple[int, int] | None = None,
        active_window: WindowInfo | None = None,
    ) -> PolicyDecision:
        """Allow full-screen mouse/keyboard control in ACT mode except Banking/WhatsApp & kill switch."""
        with self._lock:
            if self._kill_switch_triggered:
                return PolicyDecision(
                    False, f"Kill switch active: {self._kill_reason or 'stopped'}"
                )
            if self._paused:
                return PolicyDecision(
                    False,
                    f"Paused by user ({self._pause_reason or 'Ctrl+Alt+Esc'}) — "
                    "call wait_for_bar_prompt() to receive the user's new direction.",
                )

            # Corner failsafe: moving mouse to top-left corner aborts immediately
            if self.config.enable_corner_failsafe and cursor_xy is not None:
                cx, cy = cursor_xy
                if cx <= self.config.corner_failsafe_px and cy <= self.config.corner_failsafe_px:
                    self._kill_switch_triggered = True
                    self._kill_reason = "Mouse corner failsafe triggered (top-left corner)"
                    return PolicyDecision(False, self._kill_reason)

            # Teach mode allows safe read/explore actions (scroll, click, move, focus, wait,
            # and read-only viewport scroll keys like Ctrl+Home / PageDown) so the agent can
            # explore a website/app live while demonstrating it, but blocks typing & arbitrary hotkeys.
            if self._mode == SessionMode.TEACH:
                if step.action in (ActionType.TYPE_TEXT, ActionType.RIGHT_CLICK):
                    return PolicyDecision(
                        False,
                        f"Blocked '{step.action.value}' in TEACH mode: Teach mode allows scroll/click "
                        "exploration only. Switch to ACT mode to type or run hotkeys.",
                    )
                if step.action == ActionType.HOTKEY:
                    norm_keys = tuple(k.strip().lower() for k in (step.keys or []) if k.strip())
                    if norm_keys not in SAFE_TEACH_NAV_HOTKEYS:
                        return PolicyDecision(
                            False,
                            "Blocked 'hotkey' in TEACH mode: only viewport scroll keys (Home/End/PageUp/PageDown) "
                            "are allowed in Teach mode. Switch to ACT mode to run app hotkeys.",
                        )

        # Check whether the active on-screen window is Banking or WhatsApp (LLM allow_destructive
        # alone CANNOT bypass restricted Banking/WhatsApp — requires human orb confirmation!)
        win_to_check = active_window or self._focused_window
        sens = self.check_window_sensitivity(win_to_check)
        if not sens.allowed:
            return sens

        # Guard destructive OS hotkeys unless human confirmed (or config disables human gate)
        if step.action == ActionType.HOTKEY and step.keys:
            normalized = frozenset(k.strip().lower() for k in step.keys if k.strip())
            if normalized in DESTRUCTIVE_HOTKEYS:
                can_bypass = (
                    (step.allow_destructive and not self.config.require_human_confirm_for_restricted)
                    or self._consume_human_destructive_approval()
                )
                if not can_bypass:
                    return PolicyDecision(
                        False,
                        f"Blocked destructive hotkey {'+'.join(step.keys)} — requires human confirmation on orb.",
                        ask_user_first=True,
                    )

        # Guard payment / permanent-delete buttons unless human confirmed
        if target_element is not None and step.action in (
            ActionType.CLICK,
            ActionType.DOUBLE_CLICK,
        ):
            label = (target_element.name or "").strip().lower()
            for kw in DESTRUCTIVE_LABEL_KEYWORDS:
                if kw in label:
                    can_bypass = (
                        (step.allow_destructive and not self.config.require_human_confirm_for_restricted)
                        or self._consume_human_destructive_approval()
                    )
                    if not can_bypass:
                        return PolicyDecision(
                            False,
                            f"Blocked payment/destructive button '{target_element.name}' "
                            f"(matched '{kw}') — requires human confirmation on orb.",
                            ask_user_first=True,
                        )

        return PolicyDecision(True, "ok")
