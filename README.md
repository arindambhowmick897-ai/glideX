# glideX

**Zero-API, CPU-first (and GPU-accelerated) Windows computer-use, Office productivity & interactive Teaching Mode MCP server** — with a sleek, movable circular pop-up orb at the bottom of your screen that works with **any** MCP-compatible AI agent (Antigravity, Claude Desktop / Claude Code, Cursor, Windsurf, etc.).

## Key Features

- **Bottom Circular Pop-Up Orb → Compact Chat Pill:** Sits unobtrusively at bottom-center as a draggable `48×48` circular orb. Click to open the compact `448×46` dark chat pill; as soon as a task starts executing, it **automatically collapses back into a pulsing circular orb** out of your way.
- **Real-Time On-Screen Control (Zero Background Shell Hacks):** Navigates anywhere on screen, opens apps visually via Start/taskbar, clicks, types, and scrolls using native Win32 `SendInput`, with **Banking / Payments and WhatsApp protected by default** (always asks before touching them) and instant `Ctrl+Alt+Esc` / top-left corner emergency stop.
- **Native Windows UIA `CacheRequest` + `<5 ms` Pre-Click Hit-Testing:** Captures 60+ live controls across Chrome, Edge, VS Code, Office, and desktop apps in **~100 ms** via 1 single C++ COM call. Checks `WindowFromPoint` + `ElementFromPoint` right before every click — **refuses to misclick sudden notification toasts** and **auto-relocates shifted buttons** locally with 0 extra LLM turns.
- **Hybrid Vision & Auto GPU Scaling (Zero External APIs):**
  - **CPU-only PCs:** Native UIA `CacheRequest` + `qwen2.5:0.5b` async background summary + on-demand compressed `capture_screen()` JPEG (`~425` tokens, only when UIA is sparse or a visual blocker occurs).
  - **GPU PCs (`>= 4–6 GB VRAM`):** Auto-detects NVIDIA GPU and enables fast local Tier-2 Ollama vision models (**`qwen2.5vl:3b`**, **`moondream`**, or **`gemma3:4b`**) via `analyze_screen_local()` and `locate_visual_element()` (~180–450 ms locally, **0 cloud vision tokens**).
- **Interactive Software & Website Teach Mode:** Inspects live buttons/links on any desktop software or website and walks you through with clean **`‹ Prev` / `Next ›`** step cards (no messy highlight boxes over your apps).
- **Live On-Screen MS Office & File Automation:**
  - Drives **Microsoft Excel & Microsoft Word visibly on screen** via real keyboard/mouse batches (`Win` → Excel/Word → live cell entry, formulas, `Alt+F1` charts, `Ctrl+S` save) while locking physical user input so accidental mouse bumps never disrupt execution (`Ctrl+Alt+Esc` always stops immediately).
  - `organize_files` + `undo_last_file_organization`: Collision-safe, reversible folder organizer (5-step undo stack, blocks `C:\Windows` / `Program Files`).
- **Zero-API Local Skill / Macro Replay Cache:** Saves verified multi-step workflows in `~/.glidex/skills.json` for instant `<350 ms` local replay with **0 cloud tokens**.

## Measured Token Savings & Speed (`benchmarks/measure_perf.py`, `tiktoken cl100k_base`)

| Workflow Scenario | Classic Screenshot Agent | glideX | Token Savings | Typical Speed |
|---|---:|---:|---:|---:|
| **Standard 10-step desktop/web task** *(UIA + batching + local auto-relocation)* | 45,935 – 76,875 | **3,132** | **93.2% – 95.9%** | ~26.5s → **~4.7s** |
| **Visual / popup 10-step task** *(Hybrid UIA + 1 on-demand `capture_screen` JPEG)* | 45,935 – 76,875 | **4,017** | **91.3% – 94.8%** | ~26.5s → **~7.1s** |
| **Complex Excel / Word / Organize 30 files** *(25 GUI clicks vs 1 call)* | 172,310 – 451,875 | **770** | **99.55% – 99.83%** | ~66.0s → **~2.4s** |
| **Repeated task via Local Skill Cache / Fast-Path** | 22,875 | **0** | **100%** | ~15.9s → **~0.35s** |
| **Live GitHub Repo Creation (Opera, 9 actions)** *(see [BENCHMARK_RESULTS.md](benchmarks/BENCHMARK_RESULTS.md))* | 40,000 – 62,500 | **6,300 – 10,230** | **74% – 90%** | Real-time on screen |

## Quick Start

### 1. One-Command Windows Install
Installs `uv`, all Python dependencies, Ollama, `qwen2.5:0.5b` (CPU), and automatically pulls `qwen2.5vl:3b` **only** if a `>= 6 GB` NVIDIA GPU is detected:

```powershell
git clone https://github.com/arindambhowmick897-ai/glideX.git
cd glideX
.\install.ps1
```

### 2. Connect to Any AI Agent (MCP)
Add to your MCP client config (`~/.gemini/config/mcp_config.json`, Claude Desktop, Cursor, etc.):

```json
{
  "mcpServers": {
    "glideX": {
      "command": "uv",
      "args": ["--directory", "C:/path/to/glideX", "run", "glidex"],
      "env": {
        "GLIDE_LLM_BACKEND": "auto",
        "GLIDE_OLLAMA_MODEL": "qwen2.5:0.5b",
        "GLIDE_VISION_BACKEND": "auto",
        "GLIDE_OLLAMA_VISION_MODEL": "qwen2.5vl:3b"
      }
    }
  }
}
```

### 3. Explicit Opt-In Activation
**glideX never activates silently** on normal chat prompts. Explicitly mention it when you want desktop control or guidance:
- *"Use glideX and open Calculator on screen"*
- *"Use glideX in teach mode to guide me through this website"*
- *"Use glideX to build a Q4 budget Excel sheet with formulas and a bar chart"*
- *"Use glideX to organize my Downloads folder (dry run first)"*

## Tests & Benchmarks
```powershell
uv sync --extra dev
uv run pytest -q
uv run python benchmarks/measure_perf.py
```
