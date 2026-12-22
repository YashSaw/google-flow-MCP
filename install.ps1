# Google Flow MCP installer for Windows (PowerShell 5.1+).
#   From GitHub:      irm https://raw.githubusercontent.com/YashSaw/google-flow-MCP/main/install.ps1 | iex
#   From the folder:  powershell -ExecutionPolicy Bypass -File install.ps1
# Installs the tool into %USERPROFILE%\.google-flow-mcp, Claude's instructions into
# %USERPROFILE%\.claude\skills\google-flow, and registers the "google-flow" MCP server for Claude Code and
# the Claude desktop app (config files are backed up first).

function Install-GoogleFlowMcp {
    $ErrorActionPreference = 'Stop'
    $Repo   = if ($env:FLOW_MCP_REPO)   { $env:FLOW_MCP_REPO }   else { 'YashSaw/google-flow-MCP' }
    $Branch = if ($env:FLOW_MCP_BRANCH) { $env:FLOW_MCP_BRANCH } else { 'main' }
    $Dest   = Join-Path $env:USERPROFILE '.google-flow-mcp'

    function Say($m) { Write-Host "`n$m" -ForegroundColor Cyan }
    function Die($m) { Write-Host "`nERROR: $m" -ForegroundColor Red; throw $m }

    # Where are the files? Next to this script, or download them from GitHub.
    $here = $null
    if ($PSCommandPath) { $here = Split-Path -Parent $PSCommandPath }
    if (-not $here -or -not (Test-Path (Join-Path $here 'src'))) {
        Say "Downloading google-flow-MCP from github.com/$Repo"
        $tmp = Join-Path ([IO.Path]::GetTempPath()) ("google-flow-mcp-" + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $tmp | Out-Null
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $zip = Join-Path $tmp 'repo.zip'
        try { Invoke-WebRequest -UseBasicParsing -Uri "https://codeload.github.com/$Repo/zip/refs/heads/$Branch" -OutFile $zip }
        catch { Die "Could not download https://github.com/$Repo" }
        Expand-Archive -Path $zip -DestinationPath $tmp -Force
        $here = (Get-ChildItem -Path $tmp -Directory | Select-Object -First 1).FullName
        if (-not (Test-Path (Join-Path $here 'src'))) { Die 'The download does not look like google-flow-MCP.' }
    }

    $chrome = @("$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
                "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
                "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe") | Where-Object { $_ -and (Test-Path $_) }
    if (-not $chrome) { Die 'Google Chrome was not found. Install it from https://www.google.com/chrome/ first.' }

    # Python 3.10+ ("py" launcher first; the "python" Store alias without Python installed is skipped)
    $py = $null
    foreach ($c in @(@('py', '-3'), @('python'), @('python3'))) {
        $exe = $c[0]; $args0 = @($c | Select-Object -Skip 1)
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
        try {
            & $exe @args0 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) { $py = $c; break }
        } catch { }
    }
    if (-not $py) { Die 'Python 3.10 or newer is needed. Install it from https://www.python.org/downloads/ (tick "Add python.exe to PATH"), then run this again.' }
    $pyExe = $py[0]; $pyArgs = @($py | Select-Object -Skip 1)

    Say "1/4  Installing the tool into $Dest"
    New-Item -ItemType Directory -Force -Path $Dest | Out-Null
    $srcDest = Join-Path $Dest 'src'
    if (Test-Path $srcDest) { Remove-Item -Recurse -Force $srcDest }
    Copy-Item -Recurse -Path (Join-Path $here 'src') -Destination $srcDest
    Copy-Item -Force -Path (Join-Path $here 'register.py') -Destination (Join-Path $Dest 'register.py')
    $vpy = Join-Path $Dest 'venv\Scripts\python.exe'
    if (-not (Test-Path $vpy)) { & $pyExe @pyArgs -m venv (Join-Path $Dest 'venv'); if ($LASTEXITCODE) { Die 'Could not create the Python environment.' } }
    & $vpy -m pip install -q --upgrade pip
    & $vpy -m pip install -q -e $srcDest
    if ($LASTEXITCODE) { Die 'Installing the tool failed (see the messages above).' }
    & $vpy -c "import cli_anything.flow.mcp_server"
    if ($LASTEXITCODE) { Die 'The tool did not install correctly.' }

    Say '2/4  Installing the instructions for Claude (skill: google-flow)'
    $skillDir = Join-Path $env:USERPROFILE '.claude\skills\google-flow'
    New-Item -ItemType Directory -Force -Path $skillDir | Out-Null
    Copy-Item -Force -Path (Join-Path $here 'skill\SKILL.md') -Destination (Join-Path $skillDir 'SKILL.md')

    Say '3/4  Registering the google-flow MCP server with Claude'
    $cmd = Join-Path $Dest 'venv\Scripts\flow-mcp.exe'
    if (Get-Command claude -ErrorAction SilentlyContinue) {
        & claude mcp remove --scope user google-flow 2>$null | Out-Null
        & claude mcp add --scope user google-flow -- $cmd
        & $vpy (Join-Path $Dest 'register.py') add $cmd --desktop-only
    } else {
        & $vpy (Join-Path $Dest 'register.py') add $cmd
    }

    Say '4/4  Adding the cli-anything-flow command to your PATH'
    $bin = Join-Path $Dest 'venv\Scripts'
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    if (-not $userPath) { $userPath = '' }
    if (($userPath -split ';') -notcontains $bin) {
        [Environment]::SetEnvironmentVariable('Path', ($userPath.TrimEnd(';') + ';' + $bin).TrimStart(';'), 'User')
    }

    # updating: let a worker from an older version go, unless a chat is using it right now
    & (Join-Path $bin 'cli-anything-flow.exe') --json browser daemon stop 2>$null | Out-Null

    Write-Host @'

==========================================================================
 Done. Google Flow MCP is installed.

 BEFORE FIRST USE (and again after every Chrome restart):
   1. In Chrome, open:  chrome://inspect/#remote-debugging
   2. Tick "Allow remote debugging for this browser instance"
   3. Make sure you are signed in to Google in Chrome.

 Then restart Claude (or open a new chat) and ask, for example:
   "Use Google Flow to list my projects"
 The first time Claude connects after Chrome starts, Chrome asks to Allow
 the connection: click Allow (once per Chrome session, not per chat).

 Safety: the tool can ONLY open https://flow.google.com and only works in
 its own Flow tab. It never touches your other tabs. See README.md.
==========================================================================
'@ -ForegroundColor Green
}

Install-GoogleFlowMcp
