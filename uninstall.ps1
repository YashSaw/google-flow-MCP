# Removes the Google Flow MCP on Windows: the tool, the skill, the MCP registration and the PATH entry.
#   irm https://raw.githubusercontent.com/YashSaw/google-flow-MCP/main/uninstall.ps1 | iex

function Uninstall-GoogleFlowMcp {
    $Dest = Join-Path $env:USERPROFILE '.google-flow-mcp'
    $vpy  = Join-Path $Dest 'venv\Scripts\python.exe'
    $cli  = Join-Path $Dest 'venv\Scripts\cli-anything-flow.exe'
    if (Test-Path $cli) {
        & $cli --json browser daemon stop --force 2>$null | Out-Null
        & $cli --json browser disconnect 2>$null | Out-Null
    }
    if (Get-Command claude -ErrorAction SilentlyContinue) { & claude mcp remove --scope user google-flow 2>$null | Out-Null }
    if ((Test-Path $vpy) -and (Test-Path (Join-Path $Dest 'register.py'))) { & $vpy (Join-Path $Dest 'register.py') remove }
    $bin = Join-Path $Dest 'venv\Scripts'
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    if ($userPath) {
        [Environment]::SetEnvironmentVariable('Path', (($userPath -split ';') | Where-Object { $_ -and $_ -ne $bin }) -join ';', 'User')
    }
    foreach ($p in @((Join-Path $env:USERPROFILE '.claude\skills\google-flow'), $Dest, (Join-Path $env:USERPROFILE '.flow-cli'))) {
        if (Test-Path $p) { Remove-Item -Recurse -Force $p }
    }
    Write-Host 'Google Flow MCP removed. You can also untick the switch at chrome://inspect/#remote-debugging.'
}

Uninstall-GoogleFlowMcp
