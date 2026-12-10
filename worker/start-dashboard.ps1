param(
    [string]$Code = "",
    [string]$HostIp = "",
    [int]$Port = 18799,
    [int]$SshPort = 0,
    [string]$SshUser = "",
    [string]$SshKey = "",
    [switch]$NoOpen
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

$nodeArgs = @($workerScript, "bus-ui", "--port", "$Port")
if ($HostIp) { $nodeArgs += @("--host", $HostIp) }
if ($Code) { $nodeArgs += @("--code", $Code.Trim().ToUpper()) }
if ($SshPort -gt 0) { $nodeArgs += @("--ssh-port", "$SshPort") }
if ($SshUser) { $nodeArgs += @("--ssh-user", $SshUser) }
if ($SshKey) { $nodeArgs += @("--ssh-key", $SshKey) }
if (-not $NoOpen) { $nodeArgs += @("--open") }

& $nodeExe @nodeArgs
