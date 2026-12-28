# glideX

**Zero-API, CPU-first (and GPU-accelerated) Windows computer-use, Office productivity & interactive Teaching Mode MCP server** — with a sleek, movable circular pop-up orb at the bottom of your screen that works with **any** MCP-compatible AI agent (Antigravity, Claude Desktop / Claude Code, Cursor, Windsurf, etc.).

## Key Features

- **Bottom-Right Circular Pop-Up Orb → Compact Chat Pill:** Sits unobtrusively at the bottom-right corner as a draggable `38×38` circular orb. Click to open the compact `448×46` dark chat pill; as soon as a task starts executing, it **automatically collapses back into a pulsing circular orb** out of your way.
- **100% Live On-Screen Execution + Continuous Input Lock & Pause-and-Redirect:**
  - Every task (Excel, Word, browser workflows, File Explorer, apps) runs **visibly on screen** via native Win32 `SendInput` — zero silent background shell hacks or invisible clipboard dumps.
  - **Continuous task-level input lock:** Locks physical user mouse & keyboard across **all batches and thinking gaps** so accidental bumps never disrupt execution (with a 45 s rolling watchdog).
  - **Instant Pause & Redirect (`Ctrl+Alt+Esc`):** Halts mid-step (even mid-sentence during chunked typing), immediately unlocks mouse & keyboard, and pops open the orb so you can type a correction and steer the agent without reconnecting.
  - **Banking / Payments & WhatsApp protection:** Always pauses and asks for explicit 1-click human confirmation on the orb before touching restricted apps or destructive actions (immune to prompt injection).
- **3-Tier Hybrid Perception Pipeline (Zero External APIs):**
  - **Tier 1 — Native Windows UIA `CacheRequest` (`450 ms` hard timeout):** Captures 60+ live controls in **~15–100 ms** via 1 C++ COM call, with a hard `450 ms` wall-clock cap + slow-window cache + shallow `Save As`/`Open` dialog scanning so COM can never hang on giant Excel grids or OneDrive trees. Includes `<5 ms` pre-click hit-testing (`WindowFromPoint` + `ElementFromPoint`) to block sudden toast misclicks and auto-relocate shifted buttons.
  - **Tier 2 — Native Windows WinRT CPU OCR (0 MB extra downloads):** Automatically activates via Windows 11's built-in C++ `OcrEngine` (`winrt-Windows.Media.Ocr`) whenever UIA returns `<3` elements (Excel grids, Word canvases, PDFs, custom apps), returning exact `(x, y)` text coordinates with **0 cloud vision tokens**.
  - **Tier 3 — On-Demand Vision (CPU JPEG / Auto GPU VLM):**
    - **CPU-only PCs:** Compact on-demand `capture_screen()` JPEG (`~425` tokens, only when visual layout/charts/icons are needed) + idle-only throttled `qwen2.5:0.5b` (`num_thread: 2`) rolling summaries.
    - **GPU PCs (`>= 4–6 GB VRAM`):** Auto-detects NVIDIA GPU and enables fast local Ollama vision models (**`qwen2.5vl:3b`**, **`moondream`**, or **`gemma3:4b`**) via `analyze_screen_local()` and `locate_visual_element()` (~180–450 ms locally, **0 cloud vision tokens**).
- **High-Speed Visible Typing (`type_text`):** Supports up to **50 actions per batch**, `\t` (Tab), `\n` (Enter), inline key tokens (`{tab}`, `{enter}`, `{f2}`, `{ctrl+b}`, `{alt+f1}`), and smooth interruptible chunked typing so full Excel tables and Word documents type visibly live with ~85% fewer LLM output tokens.
- **Interactive Software & Website Teach Mode:** Inspects live buttons/links on any desktop software or website and walks you through with clean **`‹ Prev` / `Next ›`** step cards (no messy highlight boxes over your apps).
- **Zero-API Local Skill / Macro Replay Cache:** Saves verified multi-step workflows in `~/.glidex/skills.json` for instant `<350 ms` local replay with **0 cloud tokens**.

## Measured Token Savings & Speed (`benchmarks/measure_perf.py`, `tiktoken cl100k_base`)

| Workflow Scenario | Classic Screenshot Agent | glideX | Token Savings | Typical Speed |
|---|---:|---:|---:|---:|
| **Standard 10-step desktop/web task** *(UIA + batching + local auto-relocation)* | 45,935 – 76,875 | **3,132** | **93.2% – 95.9%** | ~26.5s → **~4.7s** |
| **Visual / popup 10-step task** *(Hybrid UIA + 1 on-demand `capture_screen` JPEG)* | 45,935 – 76,875 | **4,017** | **91.3% – 94.8%** | ~26.5s → **~7.1s** |
| **Live Excel Monthly Budget Workbook** *(106 live actions, 2 sheets, formulas, chart, Desktop save — 0 screenshots)* | 40,000 – 65,000 | **~4,500** | **~89% – 93%** | **~12.9s** execution (0 screenshots) |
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

### 2. Connect to Any AI Agent (Universal MCP)
`glideX` uses standard **MCP over `stdio`** with **45 s timeout-safe polling** (never trips Claude Desktop / Cursor / Windsurf's 60 s tool timeout), **strict JSON-RPC stdout hygiene**, and **friendly action schema aliases** so it works seamlessly with every MCP client:

- **Antigravity** (`~/.gemini/config/mcp_config.json`), **Claude Desktop** (`%APPDATA%\Claude\claude_desktop_config.json`), **Cursor** (`~/.cursor/mcp.json`), **Windsurf** (`~/.codeium/windsurf/mcp_config.json`), **Gemini CLI** (`~/.gemini/settings.json`):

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

- **Claude Code (CLI):**
```powershell
claude mcp add glideX -- uv --directory "C:/path/to/glideX" run glidex
```

- **VS Code Copilot (`.vscode/mcp.json`):**
```json
{
  "servers": {
    "glideX": {
      "type": "stdio",
      "command": "uv",
      "args": ["--directory", "C:/path/to/glideX", "run", "glidex"]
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
