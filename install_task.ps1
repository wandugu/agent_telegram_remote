<#
Register the Telegram bridge as a hidden logon task, show its state, check its setup, or remove it.

    powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Action Install
    powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Action Status
    powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Action Check
    powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Action Remove
    powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Action Remove -Purge [-Force]

Run it from a normal PowerShell, not an elevated one (an SSH session counts as
elevated): a task registered from an elevated shell belongs to Administrators
and can no longer be changed by you. Create .venv first with `uv sync`.
After moving this folder or unpacking a new version, `uv sync` then Install is
enough (Install updates the task path, refreshes already-installed Claude hooks
when the bridge answers, and runs `doctor --push`). Install restarts
the bridge once no confirmation or send is pending (an open approval card does
not hold it up: Claude's own dialog stays usable, and the restart marks the card).
`-Action Check` runs `doctor --push` as an explicit smoke test that sends one
silent test message to the bound Telegram group.
Remove keeps local state unless you pass -Purge. Purge checks the state path and
asks before deleting it. -Force skips that prompt and keeps the path checks.
#>
param(
    [ValidateSet('Install', 'Status', 'Check', 'Remove')][string]$Action = 'Status',
    [string]$TaskName = 'AgentTelegram-Bridge',
    # Install waits this long for pending confirmations and sends before restarting a running bridge.
    [int]$WaitIdleSeconds = 600,
    [switch]$Purge,
    [switch]$Force
)
$ErrorActionPreference = 'Stop'
if (($Purge -or $Force) -and $Action -ne 'Remove') {
    throw '-Purge and -Force are only valid with -Action Remove.'
}
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$env:PYTHONIOENCODING = 'utf-8'  # matches [Console]::OutputEncoding above
$package = $PSScriptRoot
$pythonw = Join-Path $package '.venv\Scripts\pythonw.exe'
$python = Join-Path $package '.venv\Scripts\python.exe'
$arguments = '-m agent_telegram.tgbridge run'
$varDir = if ($env:AGENT_TG_VAR_DIR) {
    $env:AGENT_TG_VAR_DIR
} elseif ($env:LOCALAPPDATA) {
    Join-Path $env:LOCALAPPDATA 'agent-telegram'
} else {
    Join-Path ([Environment]::GetFolderPath('UserProfile')) 'AppData\Local\agent-telegram'
}

# Port from tgbridge\config.json (hook_port), 8767 by default.
function Get-HookPort {
    $configPath = Join-Path $varDir 'tgbridge\config.json'
    if (Test-Path -LiteralPath $configPath -PathType Leaf) {
        try {
            $port = (Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json).hook_port
            if (($port -is [int] -or $port -is [long]) -and $port -ge 1 -and $port -le 65535) { return [int]$port }
        } catch { }
    }
    return 8767
}

function Get-BridgeStatus([int]$TimeoutSec = 5) {
    try {
        $status = Invoke-RestMethod -Uri $statusUrl -TimeoutSec $TimeoutSec
        if ($status.service -eq 'tgbridge') { return $status }
    } catch { }
    return $null
}

function Wait-Until([scriptblock]$Condition, [int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if (& $Condition) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

# What a restart would cut off; '' when idle or not running.
function Get-BridgeBusy {
    $status = Get-BridgeStatus
    if ($null -eq $status) { return '' }
    $busy = @()
    if ($status.deliveries -gt 0) { $busy += "deliveries=$($status.deliveries)" }
    if ($status.pending_confirmations -gt 0) { $busy += "pending_confirmations=$($status.pending_confirmations)" }
    # A confirmed write or a Codex answer between the tap and its tracked delivery.
    if ($status.executing -gt 0) { $busy += "executing=$($status.executing)" }
    if ($status.outbox -gt 0) { $busy += "outbox=$($status.outbox)" }
    return ($busy -join ' ')
}

function Wait-BridgeIdle([int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    $announced = $false
    while ($true) {
        $busy = Get-BridgeBusy
        if (-not $busy) { return '' }
        if ((Get-Date) -ge $deadline) { return $busy }
        if (-not $announced) { Write-Host "Waiting up to ${Seconds}s for the bridge to go idle ($busy)"; $announced = $true }
        Start-Sleep -Seconds 2
    }
}

function Invoke-StatePurge([string[]]$Arguments) {
    Push-Location -LiteralPath $package
    try {
        $ErrorActionPreference = 'Continue'
        $result = & $python -m agent_telegram.purge @Arguments
        $code = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        $verified = $result | ConvertFrom-Json
        if ($code -ne 0 -or -not $verified.path) { throw "Refusing to purge: $($verified.error)" }
        return $verified.path
    } finally {
        Pop-Location
    }
}

if ($Action -eq 'Check') {
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw "$python not found: run 'uv sync' in $package first." }
    $ErrorActionPreference = 'Continue'
    & $python -m agent_telegram.tgbridge doctor --push --task-name $TaskName
    exit $LASTEXITCODE
}
$existing = if ($Purge) {
    try {
        Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    } catch {
        if ($_.FullyQualifiedErrorId -notmatch '^CmdletizationQuery_NotFound_TaskName(?:,|$)' -or
            $_.CategoryInfo.Category -ne 'ObjectNotFound') { throw }
    }
} else {
    Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
}
Push-Location -LiteralPath $package
try {
    $statusUrl = "http://127.0.0.1:$(Get-HookPort)/status"
} finally {
    Pop-Location
}
if ($existing -and $Action -ne 'Status') {
    if ($existing.Actions.Count -ne 1 -or $existing.Actions[0].Arguments -ne $arguments) {
        throw "Refusing to modify an unrelated task named $TaskName; pass -TaskName to use another name."
    }
}
if ($Action -eq 'Remove') {
    # Hooks pointing at a stopped bridge would add about 2 s to every Claude tool call and leave the
    # port to whatever binds it next, so they go first; keep the bridge if that fails.
    if (Test-Path -LiteralPath $python -PathType Leaf) {
        $ErrorActionPreference = 'Continue'
        & $python -m agent_telegram.tgbridge hooks remove
        $code = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        if ($code -ne 0) { throw "hooks remove failed (exit $code); the bridge was left running. Fix it and rerun -Action Remove." }
    } else {
        if ($Purge) { throw '.venv missing: run uv sync before Remove -Purge so the script can remove hooks.' }
        Write-Warning '.venv missing: remove the agent_telegram hooks from ~/.claude/settings.json by hand.'
    }
    if ($existing) {
        Stop-ScheduledTask -TaskName $TaskName
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    if ($Purge) {
        if (-not (Wait-Until { $null -eq (Get-BridgeStatus -TimeoutSec 1) } 15)) {
            [void](Invoke-StatePurge @('check', '--running', $statusUrl))
        }
        $statePath = Invoke-StatePurge @('check')
        Write-Host "State directory: $statePath"
        if (-not $Force -and (Read-Host "Type y to delete $statePath") -ne 'y') {
            throw 'Purge cancelled; the state directory was kept.'
        }
        [void](Invoke-StatePurge @('delete', '--expect', $statePath))
        Write-Output "Bridge task and state directory removed: $statePath"
    } else {
        Write-Output "Bridge task removed; token, config, state and logs kept in $varDir."
    }
    exit
}
if ($Action -eq 'Install') {
    if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) { throw "$pythonw not found: run 'uv sync' in $package first." }
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    if (([Security.Principal.WindowsPrincipal]$identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Write-Warning "This PowerShell is elevated: $TaskName will belong to Administrators. Prefer a normal PowerShell."
    }
    $taskAction = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $package
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
    # Interactive: the bridge reads your Codex/Claude state and keyboard idle time.
    $principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -Hidden -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
    try {
        Register-ScheduledTask -TaskName $TaskName -Action $taskAction -Trigger $trigger -Principal $principal -Settings $settings -Description "agent-telegram: Telegram bridge for local Codex and Claude Code conversations; logs in $varDir\logs." -Force -ErrorAction Stop | Out-Null
    } catch [Microsoft.Management.Infrastructure.CimException] {
        throw "Cannot replace ${TaskName}: it was registered from an elevated shell. Run -Action Remove once from an administrator PowerShell, then -Action Install from a normal one. $($_.Exception.Message)"
    }
    $startFailed = $false
    try {
        if ((Get-ScheduledTask -TaskName $TaskName).State -eq 'Running') {
            $busy = Wait-BridgeIdle $WaitIdleSeconds
            if ($busy) {
                Write-Output "Task updated but the running bridge was left alone ($busy); rerun Install when it is idle."
            } else {
                Stop-ScheduledTask -TaskName $TaskName
                [void](Wait-Until { $null -eq (Get-BridgeStatus) } 15)
                [void](Wait-Until { (Get-ScheduledTask -TaskName $TaskName).State -ne 'Running' } 15)
                Start-ScheduledTask -TaskName $TaskName
            }
        } else {
            Start-ScheduledTask -TaskName $TaskName
        }
    } catch {
        $startFailed = $true
        Write-Warning "Failed to start ${TaskName}: $($_.Exception.Message)"
    }
    $answered = if ($startFailed) { $false } else { Wait-Until { $null -ne (Get-BridgeStatus) } 45 }
    if (-not $startFailed -and -not $answered) {
        Write-Warning "The bridge did not answer at $statusUrl yet; check $varDir\logs\bridge.log (token set? bound? proxy running?)."
    }
    $hooksSummary = 'skipped'
    $doctorSummary = 'skipped'
    $ErrorActionPreference = 'Continue'
    if ($answered) {
        $global:LASTEXITCODE = $null
        try {
            & $python -m agent_telegram.tgbridge hooks install --if-present
            $hooksSummary = if ($null -eq $LASTEXITCODE) { 'failed to start: no exit code' } else { "exit $LASTEXITCODE" }
        } catch {
            $reason = ($_.Exception.Message -replace '\s+', ' ').Trim()
            $hooksSummary = "failed to start: $reason"
        }
    }
    $global:LASTEXITCODE = $null
    try {
        & $python -m agent_telegram.tgbridge doctor --push --task-name $TaskName
        $doctorSummary = if ($null -eq $LASTEXITCODE) { 'failed to start: no exit code' } else { "exit $LASTEXITCODE" }
    } catch {
        $reason = ($_.Exception.Message -replace '\s+', ' ').Trim()
        $doctorSummary = "failed to start: $reason"
    }
    $ErrorActionPreference = 'Stop'
    Write-Output "hooks: $hooksSummary, doctor: $doctorSummary"
}
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $task) {
    Write-Output "$TaskName is not installed. Run with -Action Install."
    exit
}
$task | Select-Object TaskName,State | Format-Table -AutoSize | Out-String -Width 200
Get-ScheduledTaskInfo -TaskName $TaskName | Select-Object LastRunTime,LastTaskResult | Format-Table -AutoSize | Out-String -Width 200
if (Test-Path -LiteralPath $python -PathType Leaf) {
    $ErrorActionPreference = 'Continue'
    & $python -m agent_telegram.tgbridge status
}
