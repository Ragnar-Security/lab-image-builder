# Deliver this machine's per-deployment values into the guest (Windows).
#
# Usage (Windows PowerShell 5.1):
#   lab-values.ps1 -Receive   read one JSON document on stdin and install it
#   lab-values.ps1 -Check     exit 0 if the paths below are safe, 66 if not
#   lab-values.ps1 -Install   (elevated, at image build) copy this script into
#                             C:\ProgramData\LabPlayground and lock it down
#
# A lab portal runs, as SYSTEM through the QEMU guest agent,
#   powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass
#       -File C:\ProgramData\LabPlayground\lab-values.ps1 -Receive
# with the document as the exec's input. The document holds secrets (flags,
# passwords), so -Receive prints nothing on any path and writes the document
# only inside a directory that only SYSTEM and Administrators can open.
#
# -Receive exits 0 only after it has read stdin to its end, found 1-4096
# characters of JSON in ASCII (no control characters but tab, LF, CR and DEL)
# whose top level is an object with "schema": 1, a string "deployment_id" and
# an object "values", written them
# byte for byte (UTF-8, no BOM) to C:\ProgramData\LabPlayground\deployment.json
# with an ACL of SYSTEM and Administrators only, and run the optional hook
# on-values.ps1 (next to it, given the file's path) to a zero exit. Exit codes:
#   64  a usage error, empty or oversize input, or input that is not such a
#       document
#   65  the hook failed: an error it did not handle, or a non-zero exit
#   66  an unsafe path (see Get-LabValuesFinding); nothing was read or written
#   73  the file could not be written or moved into place
#
# -Directory and -AdminSid (who stands for Administrators) exist for the
# tests, which cannot run as SYSTEM or elevated. Everything runs with the
# caller's own rights, so they give no one more access. -FunctionsOnly
# defines the functions and returns (the tests dot-source it that way).
param(
    [switch]$Receive,
    [switch]$Check,
    [switch]$Install,
    [switch]$FunctionsOnly,
    [string]$Directory = 'C:\ProgramData\LabPlayground',
    [string]$AdminSid = 'S-1-5-32-544'
)
$ErrorActionPreference = 'Stop'

$MaxBytes = 4096
$MaxDepth = 64
# On the parent directory, what lets a principal delete or rename what it
# holds, or grant itself that: DeleteChild, WRITE_DAC, WRITE_OWNER and
# GENERIC_ALL. C:\ProgramData lets Users create entries, not delete them.
$ParentMask = 0x40 -bor 0x40000 -bor 0x80000 -bor 0x10000000
# Strict RFC 8259 tokens, each anchored where the last one ended.
$JsonSpace = New-Object regex '\G[ \t\n\r]*'
$JsonString = New-Object regex '\G"(?>[^"\\\x00-\x1f]+|\\["\\/bfnrt]|\\u[0-9a-fA-F]{4})*"'
$JsonNumber = New-Object regex '\G-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?'
$JsonLiteral = New-Object regex '\G(?:true|false|null)'
# The exit code of a failure, set as each phase begins.
$script:FailCode = 64

# --- paths ----------------------------------------------------------------------

# SYSTEM, Administrators and $AdminSid: the only SIDs that may own or appear
# in the ACL of anything that holds or runs the values.
function Get-LabValuesTrusted {
    param([string]$AdminSid)
    @('S-1-5-18', 'S-1-5-32-544', $AdminSid)
}

# The attributes of a path itself (a link is not followed), or $null when
# nothing is there.
function Get-LabValuesAttribute {
    param([string]$Path)
    try {
        [System.IO.File]::GetAttributes($Path)
    } catch [System.IO.FileNotFoundException], [System.IO.DirectoryNotFoundException] {
        $null
    }
}

# The owner and DACL of a path, as SDDL, read through .NET: no module to
# load, and no SACL, which takes a privilege to read.
function Get-LabValuesSddl {
    param([string]$Path)
    $sections = [System.Security.AccessControl.AccessControlSections]'Owner, Access'
    if ((Get-LabValuesAttribute $Path) -band [System.IO.FileAttributes]::Directory) {
        $security = [System.IO.Directory]::GetAccessControl($Path, $sections)
    } else {
        $security = [System.IO.File]::GetAccessControl($Path, $sections)
    }
    $security.GetSecurityDescriptorSddlForm($sections)
}

# Findings for the security descriptor (SDDL) of a path that holds or runs
# the values: an untrusted owner (an owner may always rewrite the DACL), no
# DACL, any ACE at all for another SID (allow or deny, read or write,
# inherited or inherit-only), a deny ACE for a trusted SID, and no ACE that
# gives SYSTEM, which runs the receiver, full control of the object itself.
# -RequireProtected also requires a protected DACL (nothing inherited), as
# -Install sets on the directory and the receiver.
function Get-LabValuesSddlFinding {
    param([string]$Sddl, [string]$Label, [string[]]$Trusted, [switch]$RequireProtected)
    $sd = New-Object System.Security.AccessControl.RawSecurityDescriptor $Sddl
    if ($null -eq $sd.Owner) {
        "${Label}: no owner"
    } elseif ($Trusted -notcontains $sd.Owner.Value) {
        "${Label}: owner $($sd.Owner.Value)"
    }
    if ($null -eq $sd.DiscretionaryAcl) {
        "${Label}: no DACL"
        return
    }
    if ($RequireProtected -and -not ($sd.ControlFlags -band [System.Security.AccessControl.ControlFlags]::DiscretionaryAclProtected)) {
        "${Label}: DACL not protected"
    }
    $systemFull = $false
    foreach ($ace in $sd.DiscretionaryAcl) {
        if ($ace -isnot [System.Security.AccessControl.KnownAce]) {
            "${Label}: unreadable ACE $($ace.AceType)"
            continue
        }
        $sid = $ace.SecurityIdentifier.Value
        if ($Trusted -notcontains $sid) {
            "${Label}: ACE for $sid"
        } elseif ($ace.AceQualifier -ne [System.Security.AccessControl.AceQualifier]::AccessAllowed) {
            "${Label}: deny ACE for $sid"
        } elseif ($sid -eq 'S-1-5-18' -and ($ace.AccessMask -band 0x1f01ff) -eq 0x1f01ff -and
                -not ([int]$ace.AceFlags -band [int][System.Security.AccessControl.AceFlags]::InheritOnly)) {
            $systemFull = $true
        }
    }
    if (-not $systemFull) { "${Label}: SYSTEM lacks full control" }
}

# Findings for the directory's parent: an untrusted owner, no DACL, or
# another SID allowed to delete or rename what it holds. Inherit-only ACEs do
# not apply to the parent itself.
function Get-LabValuesParentFinding {
    param([string]$Sddl, [string]$Label, [string[]]$Trusted)
    $sd = New-Object System.Security.AccessControl.RawSecurityDescriptor $Sddl
    if ($null -eq $sd.Owner -or $Trusted -notcontains $sd.Owner.Value) { "${Label}: untrusted owner" }
    if ($null -eq $sd.DiscretionaryAcl) {
        "${Label}: no DACL"
        return
    }
    foreach ($ace in $sd.DiscretionaryAcl) {
        if ($ace -isnot [System.Security.AccessControl.KnownAce]) {
            "${Label}: unreadable ACE $($ace.AceType)"
            continue
        }
        if ($ace.AceQualifier -ne [System.Security.AccessControl.AceQualifier]::AccessAllowed) { continue }
        if ([int]$ace.AceFlags -band [int][System.Security.AccessControl.AceFlags]::InheritOnly) { continue }
        if (($ace.AccessMask -band $ParentMask) -and $Trusted -notcontains $ace.SecurityIdentifier.Value) {
            "${Label}: $($ace.SecurityIdentifier.Value) may delete or rename what it holds"
        }
    }
}

# Findings for one path: missing (unless -Optional), a reparse point (a
# symlink or junction), the wrong kind, and its security descriptor.
function Get-LabValuesPathFinding {
    param([string]$Path, [switch]$IsDirectory, [switch]$Optional, [switch]$RequireProtected, [string[]]$Trusted)
    $attributes = Get-LabValuesAttribute $Path
    if ($null -eq $attributes) {
        if (-not $Optional) { "${Path}: missing" }
        return
    }
    if ($attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        "${Path}: a reparse point"
        return
    }
    if ([bool]($attributes -band [System.IO.FileAttributes]::Directory) -ne [bool]$IsDirectory) {
        "${Path}: the wrong kind of entry"
        return
    }
    Get-LabValuesSddlFinding -Sddl (Get-LabValuesSddl $Path) -Label $Path -Trusted $Trusted -RequireProtected:$RequireProtected
}

# Every path -Receive relies on, checked before it reads or writes anything:
#   - the parent (C:\ProgramData): a plain directory where no other SID may
#     delete or rename the directory;
#   - the directory and lab-values.ps1: no reparse point, owned by a trusted
#     SID, a protected DACL with no ACE for anyone else and full control for
#     SYSTEM;
#   - deployment.json and on-values.ps1 when present: the same, except that
#     their DACL may be inherited from the directory.
# Together they close the gap between check and use: only SYSTEM and
# Administrators can change anything checked afterwards. The checks stop at
# the first unsafe path on the way down, so nothing is read through a
# reparse point or a directory others control. The temporary file is created
# new (it must not exist) with its ACL in the create call.
function Get-LabValuesFinding {
    param([string]$Directory, [string]$AdminSid)
    $trusted = Get-LabValuesTrusted $AdminSid
    $parent = Split-Path -Parent $Directory
    $attributes = Get-LabValuesAttribute $parent
    if ($null -eq $attributes -or ($attributes -band [System.IO.FileAttributes]::ReparsePoint) -or
            -not ($attributes -band [System.IO.FileAttributes]::Directory)) {
        "${parent}: not a plain directory"
        return
    }
    $findings = @(Get-LabValuesParentFinding -Sddl (Get-LabValuesSddl $parent) -Label $parent -Trusted $trusted)
    if (-not $findings.Count) {
        $findings = @(Get-LabValuesPathFinding -Path $Directory -IsDirectory -RequireProtected -Trusted $trusted)
    }
    if ($findings.Count) {
        $findings
        return
    }
    Get-LabValuesPathFinding -Path (Join-Path $Directory 'lab-values.ps1') -RequireProtected -Trusted $trusted
    Get-LabValuesPathFinding -Path (Join-Path $Directory 'deployment.json') -Optional -Trusted $trusted
    Get-LabValuesPathFinding -Path (Join-Path $Directory 'on-values.ps1') -Optional -Trusted $trusted
}

# A name the receiver writes: deployment.json or one of its temporary files.
# NTFS names are case-insensitive, so the match is too.
function Test-LabValuesFileName {
    param([string]$Name)
    [string]::Equals($Name, 'deployment.json', [System.StringComparison]::OrdinalIgnoreCase) -or
        $Name.StartsWith('.deployment.json.', [System.StringComparison]::OrdinalIgnoreCase)
}

# Owner $AdminSid and a protected DACL (nothing inherited): SYSTEM and
# $AdminSid full control, inherited by what a directory holds; no one else.
# A new security object writes only those two parts. Set-Acl with the object
# Get-Acl returns failed, unelevated, on a directory this had already
# protected ("SeSecurityPrivilege ... required"), so -Install could not run
# twice.
function Protect-LabValuesPath {
    param([string]$Path, [string]$AdminSid)
    $sections = [System.Security.AccessControl.AccessControlSections]'Owner, Access'
    if ((Get-LabValuesAttribute $Path) -band [System.IO.FileAttributes]::Directory) {
        $security = New-Object System.Security.AccessControl.DirectorySecurity
        $security.SetSecurityDescriptorSddlForm("O:${AdminSid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;$AdminSid)", $sections)
        [System.IO.Directory]::SetAccessControl($Path, $security)
    } else {
        $security = New-Object System.Security.AccessControl.FileSecurity
        $security.SetSecurityDescriptorSddlForm("O:${AdminSid}D:P(A;;FA;;;SY)(A;;FA;;;$AdminSid)", $sections)
        [System.IO.File]::SetAccessControl($Path, $security)
    }
}

# --- the document ---------------------------------------------------------------

# Strict RFC 8259 JSON, one top-level value, at most $MaxDepth nested objects
# and arrays, no recursion; the same grammar guest/lab-values (Linux) applies.
# At the top level it records each member's kind; a top-level key must be
# written without escapes and appear once, so no reader can see a different
# "schema" than this one. Keys compare case-sensitively, as JSON's do.
function Test-LabValuesDocument {
    param([string]$Text)
    $pos = 0
    $stack = New-Object System.Collections.Generic.List[char]
    $state = 'value'
    $key = ''
    $topKey = ''
    $schemaText = ''
    $rootKind = ''
    $members = New-Object 'System.Collections.Generic.Dictionary[string,string]' ([System.StringComparer]::Ordinal)
    while ($true) {
        $pos += $JsonSpace.Match($Text, $pos).Length
        $token = ''
        if ($pos -lt $Text.Length) { $token = [string]$Text[$pos] }
        $kind = ''
        $value = ''
        if ($state -ceq 'value') {
            if ($token -ceq '{' -or $token -ceq '[') {
                if ($stack.Count -ge $MaxDepth) { return $false }
                $stack.Add([char]$token)
                $pos++
                if ($token -ceq '{') { $state = 'first-key' } else { $state = 'first-value' }
                continue
            }
            if ($token -ceq '"') {
                $m = $JsonString.Match($Text, $pos)
                $kind = 'string'
            } else {
                $m = $JsonNumber.Match($Text, $pos)
                $kind = 'number'
                if (-not $m.Success) {
                    $m = $JsonLiteral.Match($Text, $pos)
                    $kind = 'literal'
                }
            }
            if (-not $m.Success) { return $false }
            $value = $m.Value
            $pos += $m.Length
        } elseif ($state -ceq 'first-value' -and $token -ceq ']') {
            $stack.RemoveAt($stack.Count - 1)
            $pos++
            $kind = 'array'
        } elseif ($state -ceq 'first-value') {
            $state = 'value'
            continue
        } elseif ($state -ceq 'first-key' -and $token -ceq '}') {
            $stack.RemoveAt($stack.Count - 1)
            $pos++
            $kind = 'object'
        } elseif ($state -ceq 'first-key' -or $state -ceq 'key') {
            $m = $JsonString.Match($Text, $pos)
            if (-not $m.Success) { return $false }
            $key = $m.Value
            $pos += $m.Length
            if ($stack.Count -eq 1) {
                if ($key.Contains('\') -or $members.ContainsKey($key)) { return $false }
                $members[$key] = ''
                $topKey = $key
            }
            $pos += $JsonSpace.Match($Text, $pos).Length
            if ($pos -ge $Text.Length -or [string]$Text[$pos] -cne ':') { return $false }
            $pos++
            $state = 'value'
            continue
        } else {
            $open = [string]$stack[$stack.Count - 1]
            if ($token -ceq ',') {
                $pos++
                if ($open -ceq '{') { $state = 'key' } else { $state = 'value' }
                continue
            }
            if ($token -ceq '}' -and $open -ceq '{') {
                $kind = 'object'
            } elseif ($token -ceq ']' -and $open -ceq '[') {
                $kind = 'array'
            } else {
                return $false
            }
            $stack.RemoveAt($stack.Count - 1)
            $pos++
        }
        # A value is complete. One directly inside the top-level object is
        # that object's member for the key read last.
        if ($stack.Count -eq 0) {
            $rootKind = $kind
            break
        }
        if ($stack.Count -eq 1 -and $stack[0] -ceq '{') {
            $members[$topKey] = $kind
            if ($topKey -ceq '"schema"') { $schemaText = $value }
        }
        $state = 'after'
    }
    $pos += $JsonSpace.Match($Text, $pos).Length
    if ($pos -ne $Text.Length -or $rootKind -cne 'object') { return $false }
    return ($members.ContainsKey('"schema"') -and $members['"schema"'] -ceq 'number' -and $schemaText -ceq '1' -and
        $members.ContainsKey('"deployment_id"') -and $members['"deployment_id"'] -ceq 'string' -and
        $members.ContainsKey('"values"') -and $members['"values"'] -ceq 'object')
}

# The whole input check: 1-$MaxBytes characters, only tab, LF, CR and
# 0x20-0x7f (stdin's single-byte code page gives one character per byte, and
# the portal escapes every other character, so a raw one arrived mangled),
# and the document above.
function Test-LabValuesInput {
    param([string]$Text)
    if ($Text.Length -lt 1 -or $Text.Length -gt $MaxBytes) { return $false }
    if ([regex]::IsMatch($Text, '[^\t\n\r\x20-\x7f]')) { return $false }
    Test-LabValuesDocument -Text $Text
}

# --- writing --------------------------------------------------------------------

# Create $Path (it must not exist) and return its stream, with a protected
# DACL of SYSTEM and $AdminSid full control. The ACL is part of the create
# call, so the file never exists, even empty, with any other ACE, whatever
# the directory would pass on. The owner is the caller's default.
function New-LabValuesTempFile {
    param([string]$Path, [string]$AdminSid)
    $security = New-Object System.Security.AccessControl.FileSecurity
    $security.SetSecurityDescriptorSddlForm("D:P(A;;FA;;;SY)(A;;FA;;;$AdminSid)",
        [System.Security.AccessControl.AccessControlSections]::Access)
    [System.IO.FileStream]::new($Path, [System.IO.FileMode]::CreateNew,
        [System.Security.AccessControl.FileSystemRights]'Read, Write', [System.IO.FileShare]::None, 4096,
        [System.IO.FileOptions]::None, $security)
}

# Write $Bytes to a new temporary file in $Directory, flush it to disk, then
# put it in place as deployment.json in one step: File.Replace when a
# previous file exists (ReplaceFile, which keeps the previous file intact if
# it fails), File.Move otherwise. The temporary file is removed on any
# failure.
function Write-LabValuesFile {
    param([string]$Directory, [byte[]]$Bytes, [string]$AdminSid)
    $target = Join-Path $Directory 'deployment.json'
    $temp = Join-Path $Directory ('.deployment.json.' + [guid]::NewGuid().ToString('N') + '.tmp')
    try {
        $stream = New-LabValuesTempFile -Path $temp -AdminSid $AdminSid
        try {
            $stream.Write($Bytes, 0, $Bytes.Length)
            $stream.Flush($true)
        } finally {
            $stream.Dispose()
        }
        if ($null -ne (Get-LabValuesAttribute $target)) {
            [System.IO.File]::Replace($temp, $target, $null)
        } else {
            [System.IO.File]::Move($temp, $target)
        }
    } finally {
        if ($null -ne (Get-LabValuesAttribute $temp)) {
            try { [System.IO.File]::Delete($temp) } catch { }
        }
    }
}

# deployment.json is in place: a plain file, administrators only, holding
# exactly $Bytes.
function Test-LabValuesDelivered {
    param([string]$File, [byte[]]$Bytes, [string]$AdminSid)
    if (@(Get-LabValuesPathFinding -Path $File -Trusted (Get-LabValuesTrusted $AdminSid)).Count) { return $false }
    $now = [System.IO.File]::ReadAllBytes($File)
    return ([Convert]::ToBase64String($now) -ceq [Convert]::ToBase64String($Bytes))
}

# Run the hook in a PowerShell of its own (the one running this script) with
# $ErrorActionPreference = 'Stop', stdin closed, and stdout and stderr read
# and dropped, so nothing it prints reaches the caller. Returns its exit
# code, non-zero when:
#   - an error ends it (65), or it writes an error record it lets through
#     even with -ErrorAction Continue (65; one it handles with try/catch or
#     -ErrorAction SilentlyContinue does not count). Windows PowerShell 5.1
#     turns a native command's stderr into an error record here, so that
#     fails it too;
#   - it ends with `exit N` (N), or a native command it ran last failed.
# Only the exit code comes back, never the error's text.
function Invoke-LabValuesHook {
    param([string]$Hook, [string]$File)
    $command = '$ErrorActionPreference = ''Stop''; $global:LASTEXITCODE = 0; try { & ''' +
        $Hook.Replace("'", "''") + ''' ''' + $File.Replace("'", "''") + ''' 2>&1 | ForEach-Object { ' +
        'if ($_ -is [System.Management.Automation.ErrorRecord]) { exit 65 } } } catch { exit 65 }; exit $LASTEXITCODE'
    $start = New-Object System.Diagnostics.ProcessStartInfo
    $start.FileName = [System.Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
    $start.Arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand ' +
        [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($command))
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $process = [System.Diagnostics.Process]::Start($start)
    try {
        $process.StandardInput.Close()
        $out = $process.StandardOutput.ReadToEndAsync()
        $err = $process.StandardError.ReadToEndAsync()
        $process.WaitForExit()
        $null = $out.Result
        $null = $err.Result
        $process.ExitCode
    } finally {
        $process.Dispose()
    }
}

# --- commands -------------------------------------------------------------------

function Invoke-LabValuesReceive {
    param([string]$Directory, [string]$AdminSid)
    $script:FailCode = 66
    if (@(Get-LabValuesFinding -Directory $Directory -AdminSid $AdminSid).Count) { throw 'unsafe path' }
    $hook = Join-Path $Directory 'on-values.ps1'
    $hasHook = $null -ne (Get-LabValuesAttribute $hook)

    # [Console]::In reads the whole of stdin; $input would read it as lines.
    $script:FailCode = 64
    $text = [Console]::In.ReadToEnd()
    if (-not (Test-LabValuesInput -Text $text)) { throw 'not the document' }

    $script:FailCode = 73
    $file = Join-Path $Directory 'deployment.json'
    # ASCII only, so these are the input's exact bytes.
    $bytes = (New-Object System.Text.UTF8Encoding $false).GetBytes($text)
    $text = $null
    Write-LabValuesFile -Directory $Directory -Bytes $bytes -AdminSid $AdminSid
    if (-not (Test-LabValuesDelivered -File $file -Bytes $bytes -AdminSid $AdminSid)) { throw 'not delivered' }

    if ($hasHook) {
        $script:FailCode = 65
        if ((Invoke-LabValuesHook -Hook $hook -File $file) -ne 0) { throw 'the hook failed' }
        # The hook runs as SYSTEM with the file's path. Exit 0 promises that
        # the delivered document is in place, so a hook that moved, changed
        # or replaced it failed.
        if (-not (Test-LabValuesDelivered -File $file -Bytes $bytes -AdminSid $AdminSid)) { throw 'the hook changed the file' }
    }
}

function Invoke-LabValuesInstall {
    param([string]$Directory, [string]$AdminSid, [string]$Source)
    $script:FailCode = 66
    $parent = Split-Path -Parent $Directory
    $attributes = Get-LabValuesAttribute $parent
    if ($null -eq $attributes -or ($attributes -band [System.IO.FileAttributes]::ReparsePoint) -or
            -not ($attributes -band [System.IO.FileAttributes]::Directory)) {
        throw "$parent is not a plain directory"
    }
    $attributes = Get-LabValuesAttribute $Directory
    if ($null -ne $attributes -and (($attributes -band [System.IO.FileAttributes]::ReparsePoint) -or
            -not ($attributes -band [System.IO.FileAttributes]::Directory))) {
        throw "$Directory is not a plain directory"
    }
    $receiver = Join-Path $Directory 'lab-values.ps1'
    $existing = Get-LabValuesAttribute $receiver
    if ($null -ne $existing -and (($existing -band [System.IO.FileAttributes]::ReparsePoint) -or
            ($existing -band [System.IO.FileAttributes]::Directory))) {
        throw "$receiver is not a regular file"
    }

    $script:FailCode = 73
    if ($null -eq $attributes) { [System.IO.Directory]::CreateDirectory($Directory) | Out-Null }
    Protect-LabValuesPath -Path $Directory -AdminSid $AdminSid
    if ([System.IO.Path]::GetFullPath($Source) -ne [System.IO.Path]::GetFullPath($receiver)) {
        [System.IO.File]::Copy($Source, $receiver, $true)
    }
    Protect-LabValuesPath -Path $receiver -AdminSid $AdminSid
    # No image starts out with values. Only plain files are removed: a
    # directory or reparse point by one of these names is refused, never
    # followed.
    foreach ($item in @(Get-ChildItem -LiteralPath $Directory -Force)) {
        if (-not (Test-LabValuesFileName $item.Name)) { continue }
        if ($item.Attributes -band ([System.IO.FileAttributes]::Directory -bor [System.IO.FileAttributes]::ReparsePoint)) {
            $script:FailCode = 66
            throw "$($item.FullName) is not a plain file"
        }
        Remove-Item -LiteralPath $item.FullName -Force
    }

    $script:FailCode = 66
    if (@(Get-LabValuesFinding -Directory $Directory -AdminSid $AdminSid).Count) { throw 'unsafe path' }
}

if ($FunctionsOnly) { return }

# The whole body: any error ends in the fixed exit code of the phase it
# happened in, and every stream of everything here is dropped.
try {
    if (@(@($Receive.IsPresent, $Check.IsPresent, $Install.IsPresent) -eq $true).Count -ne 1) { throw 'usage' }
    $null = & {
        if ($Receive) {
            Invoke-LabValuesReceive -Directory $Directory -AdminSid $AdminSid
        } elseif ($Check) {
            $script:FailCode = 66
            if (@(Get-LabValuesFinding -Directory $Directory -AdminSid $AdminSid).Count) { throw 'unsafe path' }
        } else {
            Invoke-LabValuesInstall -Directory $Directory -AdminSid $AdminSid -Source $PSCommandPath
        }
    } *>&1
    exit 0
} catch {
    exit $script:FailCode
}
