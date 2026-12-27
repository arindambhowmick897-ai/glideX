"""Automatic Ollama lifecycle management & one-command environment setup for Glide MCP.

When a user prompts their AI agent to start Glide MCP, `ensure_ollama_ready()` will:
1. Check if Ollama is already running on localhost:11434.
2. If not running (but installed), automatically launch `ollama serve` silently in background.
3. Verify the tiny CPU model (default: qwen2.5:0.5b) is available (or trigger non-blocking pull).
4. Fall back cleanly to zero-RAM deterministic summarization if Ollama isn't installed yet.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass

import httpx

IS_WINDOWS = sys.platform == "win32"


@dataclass
class OllamaBootstrapStatus:
    installed: bool
    running: bool
    auto_started: bool
    model_ready: bool
    active_model: str | None
    pull_started: bool = False
    detail: str = ""


def find_ollama_executable() -> str | None:
    """Locate the Ollama binary on PATH or standard Windows install location."""
    found = shutil.which("ollama")
    if found:
        return found
    if IS_WINDOWS:
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidate = os.path.join(local_app, "Programs", "Ollama", "ollama.exe")
        if os.path.isfile(candidate):
            return candidate
    return None


def list_ollama_models(base_url: str = "http://127.0.0.1:11434", timeout: float = 1.5) -> list[str] | None:
    """Return list of installed model tags, or None if Ollama server is not reachable."""
    try:
        resp = httpx.get(f"{base_url.rstrip('/')}/api/tags", timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        return [str(m.get("name", "")) for m in (data.get("models") or []) if m.get("name")]
    except Exception:
        return None


def _model_matches(installed: list[str], target: str) -> str | None:
    t = target.strip().lower()
    for name in installed:
        n = name.strip().lower()
        if n == t or n.startswith(f"{t}:") or (":" in t and n == t):
            return name
    return None


def start_ollama_daemon(ollama_bin: str) -> bool:
    """Start `ollama serve` silently in the background without blocking or opening a console."""
    kwargs: dict = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if IS_WINDOWS:
        # CREATE_NO_WINDOW (do NOT combine with DETACHED_PROCESS on Windows)
        kwargs["creationflags"] = 0x08000000 | 0x00000200
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen([ollama_bin, "serve"], **kwargs)
        return True
    except Exception:
        return False


def trigger_background_pull(ollama_bin: str, model: str) -> bool:
    """Start a non-blocking `ollama pull <model>` in the background."""
    kwargs: dict = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = 0x08000000 | 0x00000200
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen([ollama_bin, "pull", model], **kwargs)
        return True
    except Exception:
        return False


def ensure_ollama_ready(
    base_url: str = "http://127.0.0.1:11434",
    preferred_model: str = "qwen2.5:0.5b",
    auto_start: bool = True,
    auto_pull: bool = True,
    wait_seconds: float = 6.0,
) -> OllamaBootstrapStatus:
    """Ensure local Ollama server is running and check/prepare the tiny CPU model."""
    models = list_ollama_models(base_url=base_url, timeout=1.0)
    auto_started = False
    ollama_bin = find_ollama_executable()

    if models is None:
        if ollama_bin is None:
            return OllamaBootstrapStatus(
                installed=False,
                running=False,
                auto_started=False,
                model_ready=False,
                active_model=None,
                detail="Ollama not installed; using zero-RAM deterministic summarizer. Run install.ps1 or glide-setup to install Ollama.",
            )
        if not auto_start:
            return OllamaBootstrapStatus(
                installed=True,
                running=False,
                auto_started=False,
                model_ready=False,
                active_model=None,
                detail="Ollama installed but not running (auto_start disabled); using deterministic fallback.",
            )

        if start_ollama_daemon(ollama_bin):
            auto_started = True
            deadline = time.monotonic() + wait_seconds
            while time.monotonic() < deadline:
                time.sleep(0.35)
                models = list_ollama_models(base_url=base_url, timeout=1.0)
                if models is not None:
                    break

    if models is None:
        return OllamaBootstrapStatus(
            installed=ollama_bin is not None,
            running=False,
            auto_started=auto_started,
            model_ready=False,
            active_model=None,
            detail="Ollama daemon did not become ready in time; using deterministic fallback.",
        )

    matched = _model_matches(models, preferred_model)
    if matched:
        return OllamaBootstrapStatus(
            installed=True,
            running=True,
            auto_started=auto_started,
            model_ready=True,
            active_model=matched,
            detail=f"Ollama ready with CPU model '{matched}'"
            + (" (auto-started)" if auto_started else ""),
        )

    pull_started = False
    if auto_pull and ollama_bin is not None:
        pull_started = trigger_background_pull(ollama_bin, preferred_model)

    # If user already has another local model installed, report it while preferred pulls
    fallback_model = models[0] if models else None
    return OllamaBootstrapStatus(
        installed=True,
        running=True,
        auto_started=auto_started,
        model_ready=fallback_model is not None,
        active_model=fallback_model,
        pull_started=pull_started,
        detail=(
            f"Ollama running; pulling '{preferred_model}' in background"
            + (f" (using '{fallback_model}' meanwhile)" if fallback_model else " (using deterministic summary meanwhile)")
        ),
    )


def install_all_cli() -> None:
    """Interactive/CLI setup helper (`glide-setup`): installs Ollama if missing & pulls tiny CPU model."""
    print("=== glideX Setup ===")
    ollama_bin = find_ollama_executable()
    if ollama_bin is None:
        print("Ollama not found. Attempting installation via winget...")
        if IS_WINDOWS and shutil.which("winget"):
            subprocess.run(
                [
                    "winget",
                    "install",
                    "-e",
                    "--id",
                    "Ollama.Ollama",
                    "--accept-package-agreements",
                    "--accept-source-agreements",
                ],
                check=False,
            )
            ollama_bin = find_ollama_executable()
        if ollama_bin is None:
            print("Please install Ollama from https://ollama.com/download and re-run `glide-setup`.")
            return

    print(f"Found Ollama: {ollama_bin}")
    status = ensure_ollama_ready(
        preferred_model=os.getenv("GLIDE_OLLAMA_MODEL", "qwen2.5:0.5b"),
        auto_start=True,
        auto_pull=False,
        wait_seconds=10.0,
    )
    if not status.running:
        print(f"Could not start Ollama automatically: {status.detail}")
        return

    target_model = os.getenv("GLIDE_OLLAMA_MODEL", "qwen2.5:0.5b")
    if not status.model_ready or (status.active_model and not status.active_model.startswith(target_model)):
        print(f"Pulling lightweight CPU model '{target_model}'...")
        subprocess.run([ollama_bin, "pull", target_model], check=False)

    print(f"\nglideX is ready! Ollama running with model '{target_model}'.")
    print("Remember: Only mention 'use glideX in teach mode' (or act mode) when you want an agent to activate it.")
