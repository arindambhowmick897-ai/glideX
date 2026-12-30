# glideX

**Zero-API, CPU-first (and GPU-accelerated) Windows computer-use, Office productivity & interactive Teaching Mode MCP server** — inspired by OpenAI Skydive, with a sleek, draggable circular floating orb that works with **any** MCP-compatible AI agent (Antigravity, Claude Desktop / Claude Code, Cursor, Windsurf, VS Code Copilot, Gemini CLI, or local Ollama).

## Live Screenshots (100% Real Unedited Windows 11 Captures)

| **ACT Mode — Live MS Excel Table, Formulas & Chart (0 Screenshots)** | **TEACH Mode — Live Website Pointer Overlay (Wikipedia in Edge)** |
| :---: | :---: |
| ![ACT Mode Live Excel](docs/assets/act_excel_live.png) | ![TEACH Mode Wikipedia](docs/assets/teach_wikipedia_edge.png) |
| **TEACH Mode — Windows 11 Paint Ribbon** | **TEACH Mode — Visual Studio Code Activity Bar** |
| ![TEACH Mode Paint](docs/assets/teach_paint.png) | ![TEACH Mode VS Code](docs/assets/teach_vscode.png) |

## Key Features

- **Bottom-Right Circular Pop-Up Orb → Compact Chat Pill:** Sits unobtrusively at the bottom-right corner as a draggable `38×38` circular orb. Click to open the compact `448×46` dark chat pill; as soon as a task starts executing, it **automatically collapses back into a pulsing circular orb** out of your way.
- **100% Live On-Screen Execution + Continuous Input Lock & Pause-and-Redirect:**
  - Every task (Excel, Word, browser workflows, File Explorer, apps) runs **visibly on screen** via native Win32 `SendInput` — zero silent background shell hacks or invisible clipboard dumps.
  - **Continuous task-level input lock:** Locks physical user mouse & keyboard across **all batches and thinking gaps** so accidental bumps never disrupt execution (with a 45 s rolling watchdog).
  - **Instant Pause & Redirect (`Ctrl+Alt+Esc`):** Halts mid-step (even mid-sentence during chunked typing), immediately unlocks mouse & keyboard, and pops open the orb so you can type a correction and steer the agent without reconnecting.
  - **Banking / Payments & WhatsApp protection:** Always pauses and asks for explicit 1-click human confirmation on the orb before touching restricted apps or destructive actions (immune to prompt injection).
- **3-Tier Hybrid Perception Pipeline (Zero External APIs):**
  - **Tier 1 — Native Windows UIA `CacheRequest` (`700 ms` hard timeout):** Captures 60–80 live controls in **~60–220 ms** via 1 C++ COM call, with a `700 ms` wall-clock cap (accommodating Electron cold accessibility wakeup on VS Code/Obsidian) + slow-window cache + shallow `Save As`/`Open` dialog scanning so COM can never hang on giant Excel grids or OneDrive trees. Includes `<5 ms` pre-click hit-testing (`WindowFromPoint` + `ElementFromPoint`) to block sudden toast misclicks and auto-relocate shifted buttons.
  - **Tier 2 — Native Windows WinRT CPU OCR (0 MB extra downloads):** Automatically activates via Windows 11's built-in C++ `OcrEngine` (`winrt-Windows.Media.Ocr`) whenever UIA returns `<6` elements (Excel grids, custom canvases, PDFs, legacy apps), returning exact `(x, y)` text coordinates with **0 cloud vision tokens**.
  - **Tier 3 — On-Demand Vision (CPU JPEG / Auto GPU VLM):**
    - **CPU-only PCs:** Compact on-demand `capture_screen()` JPEG (`1024×640`, `~73 KB`, `765` OpenAI / `874` Anthropic tokens — only when visual layout/charts/icons are needed) + idle-only throttled `qwen2.5:0.5b` (`num_thread: 2`) rolling summaries.
    - **GPU PCs (`>= 4–6 GB VRAM`):** Auto-detects NVIDIA GPU and enables fast local Ollama vision models (**`qwen2.5vl:3b`**, **`moondream`**, or **`gemma3:4b`**) via `analyze_screen_local()` and `locate_visual_element()` (~180–450 ms locally, **0 cloud vision tokens**).
- **High-Speed Visible Typing (`type_text`):** Supports up to **50 actions per batch**, `\t` (Tab), `\n` (Enter), inline key tokens (`{tab}`, `{enter}`, `{f2}`, `{ctrl+b}`, `{alt+f1}`), and smooth interruptible chunked typing so full Excel tables and Word documents type visibly live with ~85% fewer LLM output tokens.
- **Interactive Software & Website Teach Mode:** Visibly scans full pages/apps (`scan_page_for_teach()`), filters out noisy browser chrome while preserving full Desktop Ribbons/Toolbars (Word, Excel, PowerPoint, Paint, Rich Notepad, VS Code, VLC), and guides you with a **60 FPS click-through curved tech-purple Bezier pointer & halo overlay** + scrollable **`‹ Prev` / `Next ›`** step navigator (auto-scrolls below-the-fold controls into view, clears sticky headers, and auto-dismisses the instant you scroll or click).
- **Zero-API Local Skill / Macro Replay Cache:** Saves verified multi-step workflows in `~/.glidex/skills.json` for instant `<350 ms` local replay with **0 cloud tokens**.

## Verified Live Hardware Benchmarks (`benchmarks/run_live_benchmarks.py`)

Measured live on a **0-VRAM integrated-graphics Windows 11 laptop** (Intel Core Ultra 5 225H, 15.4 GB RAM, `1920×1200 @ 125% DPI`) across **5 real on-screen workflows (`50` physical OS actions)** using exact `tiktoken` (`cl100k_base`) counts and official OpenAI / Anthropic vision-token formulas. Raw telemetry: [`benchmarks/live_benchmark_results.json`](benchmarks/live_benchmark_results.json) | Full methodology & OpenAI Skydive comparison: [`benchmarks/BENCHMARK_RESULTS.md`](benchmarks/BENCHMARK_RESULTS.md).

| Live On-Screen Workflow | Screenshots *(Classic → `glideX`)* | Classic Tokens *(OpenAI 3-img / Anthropic 3-img / 10-img)* | `glideX` Tokens | Tokens Saved | End-to-End Speed *(Std LLM)* |
|---|---:|---:|---:|---:|---:|
| **1. MS Excel Live Table + `=SUM()` Formulas** *(18 actions)* | 18 → **0** | 91,185 / 104,496 / 219,240 | **3,616** | **96.0% – 98.4%** | `67.5s` → **`9.4s` (7.18×)** |
| **2. Win11 Paint Multi-Tool Workflow** *(8 actions, Pure UIA)* | 8 → **0** | 33,085 / 38,566 / 59,056 | **3,917** | **88.2% – 93.4%** | `30.0s` → **`6.4s` (4.67×)** |
| **3. Hybrid Visual Canvas Task** *(10 actions, UIA + 1 JPEG)* | 10 → **1** | 43,585 / 50,632 / 88,880 | **5,327** | **87.8% – 94.0%** | `37.5s` → **`9.7s` (3.85×)** |
| **4. Edge Web Form Fill & CTA Click** *(6 actions)* | 6 → **0** | 23,145 / 27,060 / 35,256 | **2,708** | **88.3% – 92.3%** | `22.5s` → **`6.1s` (3.70×)** |
| **5. Full-Page Scan + 5-Step Teach Mode** *(8 steps)* | 8 → **0** | 33,085 / 38,566 / 59,056 | **2,201** | **93.3% – 96.3%** | `30.0s` → **`9.1s` (3.30×)** |
| **TOTAL (All 50 Live OS Actions)** | **50 → 1 (98% saved)** | **224,085 / 259,320 / 461,488** | **17,769** | **92.1% – 96.1%** | **`187.4s` → `40.7s` (4.60×)** |
| **Repeated Workflow (Local Skill Cache)** | 6–18 → **0 (100%)** | 23,145 – 104,496 | **0** | **100.0%** | **`~0.35s` (64×+)** |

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

### 4. Optional: Smooth Hands-Free Execution (Turbo / Auto Mode)
If you want uninterrupted floating-orb sessions without clicking **"Allow"** on every MCP tool call, enable **Turbo / Auto-Approve** (or allowlist `glideX` tools) in your host AI agent (*Turbo* in Antigravity, *Always Allow* in Claude Desktop / Claude Code, *Auto-Run* in Cursor / Windsurf) — **only if needed**. If you prefer reviewing every batch manually in chat, keep standard confirmation mode on.

Even when your host agent is in Turbo/Auto mode, `glideX` independently enforces its own local OS guardrails:
- **Banking, Payments & WhatsApp** always require a physical human click on **Allow Once** on the floating orb.
- **Destructive actions** (`Shift+Del`, `Pay Now`, `Delete Account`, etc.) remain blocked until human-confirmed.
- **Teach Mode** stays read/explore-only (blocks arbitrary typing & app hotkeys).
- **`Ctrl+Alt+Esc`** immediately halts execution mid-keystroke and returns mouse/keyboard control.

## Tests & Benchmarks
```powershell
uv sync --extra dev
uv run pytest -q
uv run python benchmarks/run_live_benchmarks.py
```

## Project Status & Contributing

`glideX` is an **actively evolving open-source project (`v0.1.x`)**—not a finished, bug-free product. Windows desktop automation spans many UI frameworks (Win32, WinUI 3, Office Ribbons, Electron, Qt, custom canvases) and DPI setups, so edge cases and occasional glitches can happen.

**Contributions, bug reports, and ideas are very welcome!** Whether you want to:
- Report an app or website where UIA perception, Teach Mode arrows, or typing behaves unexpectedly
- Improve support for specific creative/editing software, multi-monitor DPI setups, or local VLMs
- Help bring `glideX`'s local-first accessibility architecture to macOS or Linux

Feel free to open an [Issue](https://github.com/arindambhowmick897-ai/glideX/issues) or submit a Pull Request!
