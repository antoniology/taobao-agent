# One-command installer for the Taobao agent (Windows PowerShell).
# Usage:
#   irm https://raw.githubusercontent.com/antoniology/taobao-agent/main/scripts/install.ps1 | iex
$ErrorActionPreference = "Stop"

$Repo = "https://github.com/antoniology/taobao-agent"
$GitRepo = "$Repo.git"
$InstallDir = if ($env:TAOBAO_AGENT_DIR) { $env:TAOBAO_AGENT_DIR } else { Join-Path $HOME ".taobao-agent" }

function Log($Message) { Write-Host "`n==> $Message" -ForegroundColor Cyan }

# ---------------------------------------------------------------- source
if (Test-Path (Join-Path $InstallDir ".git")) {
    Log "Updating $InstallDir"
    git -C $InstallDir pull --ff-only
} elseif (Test-Path (Join-Path $InstallDir "server.py")) {
    Log "Using existing install at $InstallDir"
} elseif (Get-Command git -ErrorAction SilentlyContinue) {
    Log "Cloning into $InstallDir"
    git clone --depth 1 $GitRepo $InstallDir
} else {
    Log "git not found; downloading archive"
    $Tmp = Join-Path $env:TEMP ("taobao-agent-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $Tmp -Force | Out-Null
    Invoke-WebRequest "$Repo/archive/refs/heads/main.zip" -OutFile (Join-Path $Tmp "src.zip")
    Expand-Archive (Join-Path $Tmp "src.zip") -DestinationPath $Tmp -Force
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    Copy-Item (Join-Path $Tmp "taobao-agent-main\*") $InstallDir -Recurse -Force
    Remove-Item $Tmp -Recurse -Force
}

# --------------------------------------------------------------- python
if (Get-Command py -ErrorAction SilentlyContinue) {
    & py -3 -m venv (Join-Path $InstallDir ".venv")
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    & python -m venv (Join-Path $InstallDir ".venv")
} else {
    throw "Python 3.10+ was not found. Install Python and re-run."
}

$Py = Join-Path $InstallDir ".venv\Scripts\python.exe"
$Pip = Join-Path $InstallDir ".venv\Scripts\pip.exe"
& $Py -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"
if ($LASTEXITCODE -ne 0) { throw "Python 3.10+ required." }

Log "Installing dependencies"
& $Pip install --upgrade pip
& $Pip install -e $InstallDir
if ($LASTEXITCODE -ne 0) { throw "pip install failed." }

if (-not $env:TAOBAO_SKIP_BROWSER) {
    Log "Installing Playwright Chromium"
    & $Py -m playwright install chromium
}

# --------------------------------------------------------------- agents
if (-not $env:TAOBAO_SKIP_AGENTS) {
    if (Get-Command claude -ErrorAction SilentlyContinue) {
        Log "Registering Claude Code MCP server 'taobao-agent'"
        try { & claude mcp remove taobao-agent -s user *> $null } catch {}
        & claude mcp add -s user taobao-agent -- $Py (Join-Path $InstallDir "server.py")
    } else {
        Write-Host "Claude Code CLI not found. Add this MCP server manually:"
        Write-Host "{`"mcpServers`":{`"taobao-agent`":{`"command`":`"$Py`",`"args`":[`"$(Join-Path $InstallDir 'server.py')`"]}}}"
    }

    $PiDir = if ($env:PI_CODING_AGENT_DIR) { $env:PI_CODING_AGENT_DIR } else { Join-Path $HOME ".pi\agent" }
    if ((Test-Path $PiDir) -or (Get-Command pi -ErrorAction SilentlyContinue)) {
        Log "Installing pi extension"
        $PiExt = Join-Path $PiDir "extensions"
        New-Item -ItemType Directory -Path $PiExt -Force | Out-Null
        $Dest = Join-Path $PiExt "taobao.ts"
        if (Test-Path $Dest) { Copy-Item $Dest "$Dest.bak" -Force }
        Copy-Item (Join-Path $InstallDir "integrations\pi\taobao.ts") $Dest -Force
    }
}

# --------------------------------------------------------------- wrapper
$Bin = Join-Path $HOME ".local\bin"
New-Item -ItemType Directory -Path $Bin -Force | Out-Null
$Cmd = Join-Path $Bin "taobao-agent.cmd"
Set-Content -Path $Cmd -Encoding ASCII -Value "@echo off`r`n`"$Py`" -m taobao_agent %*"

Log "Installed"
Write-Host "CLI:   $Cmd"
Write-Host "Login: `"$Py`" -m taobao_agent login --wait 180"
if (($env:PATH -split ';') -notcontains $Bin) {
    Write-Host "Note: add $Bin to PATH to run 'taobao-agent' from anywhere."
}
