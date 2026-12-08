param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("gemini", "codex")]
    [string]$Agent,

    [Parameter(Mandatory = $true)]
    [string]$Code,

    [string]$HostIp = $env:PAIR_SSH_HOST,
    [int]$SshPort = 0,
    [string]$SshUser = $env:PAIR_SSH_USER,
    [string]$SshKey = $env:PAIR_SSH_KEY,
    [string]$Cwd = (Get-Location).Path,
    [string]$Model = "",
    [string]$CodexHome = $env:CODEX_HOME,
    [switch]$NewWindow
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$workerScript = Join-Path $PSScriptRoot "pair_worker.mjs"
$nodeExe = (Get-Command node -ErrorAction SilentlyContinue).Source
if (-not $nodeExe) {
    throw "Node.js not found in PATH."
}

$nodeArgs = @(
    $workerScript, "worker",
    "--agent", $Agent,
    "--code", $Code.Trim().ToUpper(),
    "--cwd", $Cwd
)
if ($HostIp) { $nodeArgs += @("--host", $HostIp) }
if ($SshPort -gt 0) { $nodeArgs += @("--ssh-port", "$SshPort") }
if ($SshUser) { $nodeArgs += @("--ssh-user", $SshUser) }
if ($SshKey) { $nodeArgs += @("--ssh-key", $SshKey) }
if ($Model) { $nodeArgs += @("--model", $Model) }
if ($CodexHome) { $nodeArgs += @("--codex-home", $CodexHome) }

if ($NewWindow) {
    $quoted = ($nodeArgs | ForEach-Object { '"' + ($_ -replace '"', '\"') + '"' }) -join ' '
    Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoExit", "-Command", "& `"$nodeExe`" $quoted") -WorkingDirectory $Cwd
    Write-Host "[AgentPair] Opened new $Agent worker terminal for $Code in $Cwd" -ForegroundColor Green
} else {
    & $nodeExe @nodeArgs
}
