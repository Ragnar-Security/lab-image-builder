# Open a copy of a saved Windows image for its proof, after reporting what the
# image should not have carried. The counterpart of proof_open_linux.sh, which
# explains the order: findings first, then access, whatever was found.
#
# Runs as SYSTEM in the copy, before anyone can log in. $BuildKey is the base64
# field of the build's own public key. The result is
# C:\ProgramData\image-proof\result.txt, for SYSTEM and Administrators only:
# "ok" or "failed" on the first line, then one finding per line. Exit 0 means
# access was opened.
#
# With -KeepSsh the image starts sshd by itself, from the first-boot step that
# seal_windows.ps1 installs, so only the key is added: starting sshd here would
# get in that step's way and hide an image whose sshd never comes up.
# (The tests pass their own tree as $Root and their own SID as $AdminSid.)
param(
    [Parameter(Mandatory = $true)][string]$BuildKey,
    [switch]$KeepSsh,
    [Parameter(Mandatory = $true)][string]$PublicKey,
    [string]$Root = 'C:',
    [string]$AdminSid = 'S-1-5-32-544'
)
$ErrorActionPreference = 'Stop'
$keys = "$Root\ProgramData\ssh\administrators_authorized_keys"

# --- findings, before any change ---
$findings = @()
if (Test-Path -LiteralPath "$Root\image-build") { $findings += 'build payload present' }
$keyFiles = @($keys) + @(Get-ChildItem -Path "$Root\Users\*\.ssh\authorized_keys" -Force -ErrorAction SilentlyContinue |
    ForEach-Object { $_.FullName })
foreach ($file in $keyFiles) {
    if ((Test-Path -LiteralPath $file) -and (Select-String -LiteralPath $file -SimpleMatch $BuildKey -CaseSensitive -Quiet)) {
        $findings += 'build key present'
        break
    }
}
if (Test-Path -LiteralPath "$Root\ProgramData\LabPlayground\deployment.json") { $findings += 'deployment values present' }
if (-not $KeepSsh) {
    $sshd = Get-Service sshd
    if ("$($sshd.Status)" -ne 'Stopped' -or "$($sshd.StartType)" -ne 'Disabled') { $findings += 'ssh is on' }
}

# A protected DACL: SYSTEM and Administrators full control, no one else.
$dir = "$Root\ProgramData\image-proof"
$acl = New-Object System.Security.AccessControl.DirectorySecurity
$acl.SetSecurityDescriptorSddlForm("D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;$AdminSid)")
[void][System.IO.Directory]::CreateDirectory($dir, $acl)
$result = if ($findings.Count) { @('failed') + $findings } else { @('ok') }
Set-Content -LiteralPath "$dir\result.txt" -Value $result -Encoding Ascii

# --- access for the proof's key ---
# sshd ignores this file if anyone else can write it.
[void][System.IO.Directory]::CreateDirectory((Split-Path -Parent $keys))
Set-Content -LiteralPath $keys -Value $PublicKey -Encoding Ascii
$acl = New-Object System.Security.AccessControl.FileSecurity
$acl.SetSecurityDescriptorSddlForm("D:P(A;;FA;;;SY)(A;;FA;;;$AdminSid)", 'Access')
[System.IO.File]::SetAccessControl($keys, $acl)

if (-not $KeepSsh) {
    # A disabled service cannot be started, so the start type comes first.
    Set-Service sshd -StartupType Automatic
    Start-Service sshd
}
