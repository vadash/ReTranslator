$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = "ReTranslator prototype - $env:PROBE_CASE"
Set-Location $PSScriptRoot
Add-Type -Name NativeConsole -Namespace Probe -MemberDefinition '[DllImport("kernel32.dll")] public static extern IntPtr GetConsoleWindow();'
"$PID $([Probe.NativeConsole]::GetConsoleWindow())" | Set-Content "$env:OMP_DAEMON_DIR/pwsh.pid"
$env:PROBE_SRC = Join-Path (bun pm bin -g) '../install/global/node_modules/@oh-my-pi/pi-coding-agent/src' -Resolve
omp --no-session --no-extensions --no-context-files --no-rules --no-skills --no-lsp --no-title --no-prewalk --offline -e "$PSScriptRoot/heartbeat.ts"
$LASTEXITCODE | Set-Content "$env:OMP_DAEMON_DIR/exit.code"
Write-Host 'omp exited. Checking the heartbeat from another process.'
Start-Sleep -Seconds 45
