param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("gemini", "codex")]
    [string]$Agent,

    [string]$Code = "",
    [string]$Topics = "",
    [string]$Node = "",
    [string]$QueueGroup = "",
    [switch]$ReactNotify,

    [string]$HostIp = "",
    [int]$SshPort = 0,
    [string]$SshUser = "",
    [string]$SshKey = "",
    [string]$Cwd = (Get-Location).Path,
    [string]$Model = "",
    [int]$Concurrency = 3,
    [switch]$NewWindow
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$workerScript = Join-Path $PSScriptRoot "pair_worker.mjs"
$nodeExe = (Get-Command node -ErrorAction SilentlyContinue).Source
if (-not $nodeExe -and (Test-Path "C:\Program Files\nodejs\node.exe")) {
    $nodeExe = "C:\Program Files\nodejs\node.exe"
}
if (-not $nodeExe) {
    throw "Node.js not found."
}

if ($Topics) {
    $nodeArgs = @(
        $workerScript, "bus-worker",
        "--agent", $Agent,
        "--topics", $Topics,
        "--cwd", $Cwd,
        "--concurrency", "$Concurrency"
    )
    if ($Code) { $nodeArgs += @("--code", $Code.Trim().ToUpper()) }
    if ($Node) { $nodeArgs += @("--node", $Node) }
    if ($QueueGroup) { $nodeArgs += @("--queue-group", $QueueGroup) }
    if ($ReactNotify) { $nodeArgs += @("--react-notify") }
} else {
    if (-not $Code) { throw "Either -Code (v2 room) or -Topics (v3 ROS Bus) is required." }
    $nodeArgs = @(
        $workerScript, "worker",
        "--agent", $Agent,
        "--code", $Code.Trim().ToUpper(),
        "--cwd", $Cwd,
        "--concurrency", "$Concurrency"
    )
}
if ($HostIp) { $nodeArgs += @("--host", $HostIp) }
if ($SshPort -gt 0) { $nodeArgs += @("--ssh-port", "$SshPort") }
if ($SshUser) { $nodeArgs += @("--ssh-user", $SshUser) }
if ($SshKey) { $nodeArgs += @("--ssh-key", $SshKey) }
if ($Model) { $nodeArgs += @("--model", $Model) }

if ($NewWindow) {
    $quoted = ($nodeArgs | ForEach-Object { '"' + ($_ -replace '"', '\"') + '"' }) -join ' '
    Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoExit", "-Command", "& `"$nodeExe`" $quoted") -WorkingDirectory $Cwd
    $desc = if ($Topics) { "topics $Topics" } else { $Code }
    Write-Host "[AgentPair] Opened new $Agent worker terminal for $desc in $Cwd" -ForegroundColor Green
} else {
    & $nodeExe @nodeArgs
}
