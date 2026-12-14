# Draft/manual provisioning helper for the Windows test guest. Run elevated
# after reviewing docs/onboarding.md. It does not contact Proxmox or the LAN.
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory=$true)][string]$TestUser,
    [Parameter(Mandatory=$true)][string]$ResultsUrl,
    [Parameter(Mandatory=$true)][string]$PythonExe
)

$ErrorActionPreference = 'Stop'
$InstallRoot = 'C:\ProgramData\KSARunner'
if (-not $PSCmdlet.ShouldProcess($InstallRoot, 'Install KSA noop task and inboxes')) { return }
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    throw "Python executable not found: install Python for all users and pass the verified path"
}

$agentRoot = Join-Path $InstallRoot 'agent'
$userInbox = Join-Path $InstallRoot 'user-inbox'
$maintenanceInbox = Join-Path $InstallRoot 'maintenance-inbox'
$manifest = Join-Path $userInbox 'manifest.json'
New-Item -ItemType Directory -Force -Path $agentRoot,$userInbox,$maintenanceInbox | Out-Null
if (Test-Path -LiteralPath $manifest) {
    throw 'A manifest already exists; investigate the active/stale run and leave the inbox empty before taking a baseline'
}

function Set-DirectoryAcl([string]$Path, [bool]$UserRead) {
    $acl = Get-Acl $Path
    $acl.SetAccessRuleProtection($true, $false)
    $acl.Access | ForEach-Object { [void]$acl.RemoveAccessRule($_) }
    $full = [System.Security.AccessControl.FileSystemRights]::FullControl
    $inherit = [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor [System.Security.AccessControl.InheritanceFlags]::ObjectInherit
    $none = [System.Security.AccessControl.PropagationFlags]::None
    $allow = [System.Security.AccessControl.AccessControlType]::Allow
    foreach ($identity in @('NT AUTHORITY\SYSTEM','BUILTIN\Administrators')) {
        $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($identity,$full,$inherit,$none,$allow)))
    }
    if ($UserRead) {
        $read = [System.Security.AccessControl.FileSystemRights]::ReadAndExecute
        $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($TestUser,$read,$inherit,$none,$allow)))
    }
    Set-Acl $Path $acl
}

# Lock traversal at the parent first, then each child, and only then install
# guest code into the already locked agent directory.
Set-DirectoryAcl $InstallRoot $true
Set-DirectoryAcl $agentRoot $true
Set-DirectoryAcl $userInbox $true
Set-DirectoryAcl $maintenanceInbox $false
Copy-Item -Force (Join-Path $PSScriptRoot '..\windows\agent\noop.py') (Join-Path $agentRoot 'noop.py')

$script = Join-Path $agentRoot 'noop.py'
$action = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$script`" `"$ResultsUrl`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $TestUser
$principal = New-ScheduledTaskPrincipal -UserId $TestUser -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'KSARunner-Noop' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Write-Output 'Installed read-only noop handler and interactive IgnoreNew logon task. Keep the inbox empty for the clean baseline.'
