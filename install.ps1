<#
.SYNOPSIS
    One-command Windows installer for glideX.
    Installs uv (if missing), all Python dependencies, Ollama, and the tiny CPU model (qwen2.5:0.5b).
#>
param(
    [string]$Model = "qwen2.5:0.5b",
    [string]$VisionModel = "qwen2.5vl:3b",
    [switch]$SkipVision
)

$ErrorActionPreference = "Stop"
Write-Host "=== Installing glideX (CPU-First & GPU-Ready Windows Computer-Use & Teach Mode) ===" -ForegroundColor Cyan

# 1. Ensure uv is installed
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "[1/4] Installing uv..." -ForegroundColor Yellow
    powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
} else {
    Write-Host "[1/4] uv already installed: $(uv --version)" -ForegroundColor Green
}

# 2. Install all Python requirements
Write-Host "[2/4] Installing glideX Python dependencies via uv sync..." -ForegroundColor Yellow
Set-Location $PSScriptRoot
uv sync

# 3. Ensure Ollama is installed
$ollamaExe = (Get-Command ollama -ErrorAction SilentlyContinue).Source
if (-not $ollamaExe) {
    $candidate = "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe"
    if (Test-Path $candidate) { $ollamaExe = $candidate }
}

if (-not $ollamaExe) {
    Write-Host "[3/4] Installing Ollama via winget..." -ForegroundColor Yellow
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        winget install -e --id Ollama.Ollama --accept-package-agreements --accept-source-agreements
        $ollamaExe = "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe"
    } else {
        Write-Warning "winget not found. Please install Ollama manually from https://ollama.com/download"
    }
} else {
    Write-Host "[3/4] Ollama already installed: $ollamaExe" -ForegroundColor Green
}

# 4. Start Ollama and pull lightweight CPU model
if ($ollamaExe -and (Test-Path $ollamaExe)) {
    Write-Host "[4/4] Starting Ollama and pulling lightweight CPU model '$Model'..." -ForegroundColor Yellow
    $running = $false
    try {
        Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 2 | Out-Null
        $running = $true
    } catch { $running = $false }

    if (-not $running) {
        Start-Process -FilePath $ollamaExe -ArgumentList "serve" -WindowStyle Hidden
        Start-Sleep -Seconds 3
    }
    & $ollamaExe pull $Model

    # Auto-detect dedicated NVIDIA GPU (>= 6 GB VRAM) for optional fast local vision model
    if (-not $SkipVision -and (Get-Command nvidia-smi -ErrorAction SilentlyContinue)) {
        try {
            $vramLine = (& nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | Select-Object -First 1).Trim()
            $vramMb = [int]$vramLine
            if ($vramMb -ge 6000) {
                Write-Host "GPU detected ($vramMb MB VRAM)! Pulling fast local vision model '$VisionModel'..." -ForegroundColor Cyan
                & $ollamaExe pull $VisionModel
            } else {
                Write-Host "GPU VRAM ($vramMb MB) < 6 GB — keeping CPU-first UIA + on-demand screenshot mode." -ForegroundColor Yellow
            }
        } catch {
            Write-Host "Skipping optional GPU vision model (CPU-first mode active)." -ForegroundColor Yellow
        }
    } else {
        Write-Host "No dedicated NVIDIA GPU detected — using ultra-fast CPU-first mode (zero GPU needed)." -ForegroundColor Green
    }
} else {
    Write-Host "[4/4] Skipping Ollama pull (deterministic CPU mode will still work with 0 extra RAM)." -ForegroundColor Yellow
}

$escapedDir = ($PSScriptRoot -replace "\\", "/")
Write-Host "`n=== glideX Installed Successfully! ===" -ForegroundColor Green
Write-Host "Add this to your AI agent's MCP config (Antigravity / Claude / Cursor):`n" -ForegroundColor Cyan
@"
{
  "mcpServers": {
    "glideX": {
      "command": "uv",
      "args": ["--directory", "$escapedDir", "run", "glidex"],
      "env": {
        "GLIDE_LLM_BACKEND": "auto",
        "GLIDE_OLLAMA_MODEL": "$Model",
        "GLIDE_VISION_BACKEND": "auto",
        "GLIDE_OLLAMA_VISION_MODEL": "$VisionModel"
      }
    }
  }
}
"@ | Write-Host
Write-Host "`nUsage: Explicitly tell your AI agent -> 'Use glideX in teach mode' (or 'act mode')." -ForegroundColor White
