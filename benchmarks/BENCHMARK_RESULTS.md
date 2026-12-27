# glideX Real-World & Component Benchmark Results

All measurements below were recorded on a **CPU-only Windows 11 laptop (0 MB dedicated GPU VRAM)** using `tiktoken` (`cl100k_base`) for text token counts and OpenAI's standard high-detail tile formula for vision tokens (`1280×720` = 1,105 tokens; downscaled `1024×622` JPEG = 425 tokens).

---

## 1. Live End-to-End Desktop Test (Creating `arindambhowmick897-ai/glideX` on GitHub in Opera)

**Task (9 real OS actions):** Focus Opera → click `+` (`Create new...`) → click `New repository` → click `Repository name *` → type `glideX` → click `Description` → type description → scroll down → click `Create repository`.

| Method | Turns | Screenshots Sent | Input Tokens | Token Reduction |
|---|---:|---:|---:|---:|
| **Classic screenshot-per-step agent** *(3-image sliding window)* | 9 | 9 full screenshots | ~40,000 | — |
| **Classic screenshot-per-step agent** *(full unpruned history)* | 9 | 9 full screenshots | ~62,500 | — |
| **`glideX` live run (pre-tab-priority fix)** *(5-step batch + rolling summary + 2 on-demand JPEGs)* | 6 | 2 small JPEGs *(425 tok each)* | **~10,230** | **74% – 84% saved** *(~30k–52k tokens)* |
| **`glideX` with webpage `Document`-first UIA fix** *(browser tabs deprioritized)* | 4 | **0** | **~6,300** | **84% – 90% saved** *(~34k–56k tokens)* |

### Live Telemetry Observed During That Run
- **Native UIA `CacheRequest` (`FindAllBuildCache`) live capture times:**
  - `GitHub - Microsoft Edge` (80 controls, 14 pruned): **58.2 ms**
  - `New tab - Microsoft Edge` (76 controls, 2 pruned): **67.36 ms**
  - `GitHub - Opera` (80 controls, 99 pruned): **88.1 ms**
  - `Windows Settings`: **17.6 ms**
- **On-demand `capture_screen` (`1024×622` JPEG):** **74.34 – 90.64 ms**
- **Pre-Click Auto-Relocation:** Fired live on `New repository`, automatically self-healing an 8px shift (`(1512, 222) -> (1512, 230)`) with **0 extra LLM turns**.
- **Async Background Rolling Summary (`ollama:qwen2.5:0.5b`):** Compressed session history down to **49 tokens** with **0 ms hot-path lag**.

---

## 2. Reproducible Component & Multi-Scenario Benchmark (`benchmarks/measure_perf.py`)

Run locally with:
```powershell
uv run python benchmarks/measure_perf.py
```

### Measured Local CPU Latency
- UIA tree pruning (300 raw nodes → 60 interactive controls): **1.05 ms** median
- 10-click speculative batch with pre-click hit-test verification: **0.14 ms** local dispatch overhead
- Hot-path rolling summary generation: **0.03 – 1.4 ms** (110 tokens)

### 4-Scenario `tiktoken` (`cl100k_base`) Summary

| Workflow Scenario | Classic Screenshot Agent | glideX | Token Savings | Typical Speed |
|---|---:|---:|---:|---:|
| **1. Standard 10-step desktop/web task** *(UIA + batching + local auto-relocation)* | 45,935 – 76,875 | **3,132** | **93.2% – 95.9%** | ~26.5s → **~4.7s** |
| **2. Visual / popup 10-step task** *(Hybrid UIA + 1 on-demand `capture_screen` JPEG)* | 45,935 – 76,875 | **4,017** | **91.3% – 94.8%** | ~26.5s → **~7.1s** |
| **3. Complex Excel / Word / Organize 30 files** *(25 GUI clicks vs 1 structured call)* | 172,310 – 451,875 | **770** | **99.55% – 99.83%** | ~66.0s → **~2.4s** |
| **4. Repeated task via Local Skill Cache / Fast-Path** *(6-step workflow)* | 22,875 | **0** | **100%** | ~15.9s → **~0.35s** |
