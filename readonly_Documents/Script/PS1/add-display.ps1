[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

function Find-HostExe {
    $here = $PSScriptRoot
    $candidates = New-Object System.Collections.Generic.List[string]
    $candidates.Add((Join-Path $here 'native\EasyVirtualDisplay.Host.exe'))
    $candidates.Add((Join-Path $here 'EasyVirtualDisplay.Host.exe'))
    $candidates.Add((Join-Path $here 'native\EasyVirtualDisplay.Host\bin\publish\EasyVirtualDisplay.Host.exe'))
    if ($env:LOCALAPPDATA) { $candidates.Add((Join-Path $env:LOCALAPPDATA 'EasyVirtualDisplay\native\EasyVirtualDisplay.Host.exe')) }
    if ($env:ProgramFiles) { $candidates.Add((Join-Path $env:ProgramFiles 'EasyVirtualDisplay\native\EasyVirtualDisplay.Host.exe')) }
    if (${env:ProgramFiles(x86)}) { $candidates.Add((Join-Path ${env:ProgramFiles(x86)} 'EasyVirtualDisplay\native\EasyVirtualDisplay.Host.exe')) }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) { return (Resolve-Path -LiteralPath $candidate).Path }
    }
    return $null
}

$exe = Find-HostExe
if (-not $exe) {
    Write-Host 'ERROR: EasyVirtualDisplay.Host.exe not found.' -ForegroundColor Red
    Write-Host 'Install / run Easy Virtual Display once, or keep this script next to its native\ folder.'
    exit 2
}

$startInfo = New-Object System.Diagnostics.ProcessStartInfo
$startInfo.FileName = $exe
$startInfo.Arguments = '--stdio'
$startInfo.WorkingDirectory = Split-Path -Parent $exe
$startInfo.RedirectStandardInput = $true
$startInfo.RedirectStandardOutput = $true
$startInfo.RedirectStandardError = $true
$startInfo.UseShellExecute = $false
$startInfo.CreateNoWindow = $true

$proc = [System.Diagnostics.Process]::Start($startInfo)
$script:rpcId = 0

function Invoke-Rpc([string]$method, $params) {
    $script:rpcId++
    $payload = [ordered]@{ jsonrpc = '2.0'; id = $script:rpcId; method = $method }
    if ($null -ne $params) { $payload['params'] = $params }
    $line = ($payload | ConvertTo-Json -Compress -Depth 10)
    $proc.StandardInput.WriteLine($line)
    $proc.StandardInput.Flush()
    while ($true) {
        $response = $proc.StandardOutput.ReadLine()
        if ($null -eq $response) { throw 'The native host closed the connection.' }
        if ($response.Trim() -eq '') { continue }
        $message = $response | ConvertFrom-Json
        if ($message.PSObject.Properties.Name -contains 'id' -and $message.id -eq $script:rpcId) {
            if ($message.PSObject.Properties.Name -contains 'error') {
                throw ('Host error: ' + ($message.error | ConvertTo-Json -Compress -Depth 10))
            }
            return $message.result
        }
    }
}

try {
    $snapshot = Invoke-Rpc 'host.getSnapshot' $null
    if ($snapshot.status -ne 'ok') {
        Write-Host ("Driver status is '{0}'. Install and enable the virtual display driver first." -f $snapshot.status) -ForegroundColor Yellow
        exit 3
    }

    $count = @($snapshot.displays).Count
    if ($count -ge 1) {
        Write-Host ("Already {0} virtual display(s) present - nothing to do (kept at most 1)." -f $count) -ForegroundColor Green
    }
    else {
        Invoke-Rpc 'host.addDisplay' $null | Out-Null
        Write-Host 'Added 1 virtual display.' -ForegroundColor Green
    }
}
finally {
    try { $proc.StandardInput.Close() } catch { }
    if (-not $proc.WaitForExit(3000)) { try { $proc.Kill() } catch { } }
}
