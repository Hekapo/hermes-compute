#!/usr/bin/env python3
"""Transfer and independently verify only the project-owned Windows QA directory."""
import argparse
import base64
import hashlib
from pathlib import Path
import re
import subprocess as sp

SSH = ["-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no", "-oConnectTimeout=5",
       "-oControlMaster=no", "-oControlPath=none", "-oForwardAgent=no", "-oClearAllForwardings=yes"]
PRODUCT = "Hermes Compute Worker.exe"
UPDATE = "Hermes Compute Worker QA Update.exe"

PREFIX = r"""
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'
$u=[Security.Principal.WindowsIdentity]::GetCurrent()
if ($env:COMPUTERNAME -ne '{host}' -or ($u.Name.Split('\')[-1]) -ne '{user}' -or $env:LOCALAPPDATA -ne '{home}') {{throw 'Wrong PC or user'}}
$p=Get-Process -Id $PID; $p.PriorityClass='BelowNormal'
$w=Get-CimInstance Win32_Process -Filter "ProcessId=$PID"
$o=Invoke-CimMethod -InputObject $w -MethodName GetOwner
if ($o.User -ne '{user}' -or $w.CreationDate.ToUniversalTime().ToFileTimeUtc() -ne $p.StartTime.ToUniversalTime().ToFileTimeUtc()) {{
  if ($o.User -ne '{user}' -or [math]::Abs(($w.CreationDate-$p.StartTime).TotalSeconds) -gt 1) {{throw 'Process identity mismatch'}}
}}
Write-Output "transport pid=$PID start=$($p.StartTime.ToUniversalTime().ToString('o'))"
$r=Join-Path $env:LOCALAPPDATA '{name}'
$m=Join-Path $r 'inputs.sha256'
function Sha([string]$path) {{ (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() }}
function CheckRoot {{
    $i=Get-Item -LiteralPath $r; $acl=Get-Acl -LiteralPath $r
    if (-not $i.PSIsContainer -or ($i.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        $acl.GetOwner([Security.Principal.SecurityIdentifier]) -ne $u.User -or -not $acl.AreAccessRulesProtected) {{throw 'Untrusted staging directory'}}
}}
function CheckManifest {{
    CheckRoot
    if ((Sha $m) -cne '{manifest}') {{throw 'Input manifest differs'}}
}}
"""


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def ssh(alias, prefix, script):
    text = "$ErrorActionPreference='Stop'; try {\n" + prefix + script + "\n} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }; exit 0"
    token = base64.b64encode(text.encode("utf-16le")).decode("ascii")
    sp.run(["ssh", "-nT", *SSH, alias, "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + token], check=True, timeout=60)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("stage", "pull", "cleanup", "readback"))
    p.add_argument("inputs", type=Path)
    p.add_argument("--out", type=Path)
    p.add_argument("--alias", required=True, help="Trusted SSH alias for this Windows test host")
    p.add_argument("--host", required=True, help="Independently verified Windows computer name")
    p.add_argument("--user", required=True, help="Account with the default C:\\Users profile path")
    a = p.parse_args()
    for value in (a.alias, a.host, a.user):
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}", value) or value.endswith("."):
            p.error("use simple SSH alias, computer and account names")
    home = rf"C:\Users\{a.user}\AppData\Local"
    name = a.inputs.name
    if not re.fullmatch(r"HCSetup-[a-f0-9]{32}", name):
        p.error("the input directory must be named HCSetup-<32 lowercase random hex>")
    remote = a.alias + ":" + home.replace("\\", "/") + "/" + name + "/"
    manifest = digest(a.inputs / "inputs.sha256")
    prefix = PREFIX.format(home=home, host=a.host, user=a.user, name=name, manifest=manifest)
    if a.action == "stage":
        ssh(a.alias, prefix, """
if (Test-Path -LiteralPath $r) {throw 'Remote directory already exists'}
$acl=[Security.AccessControl.DirectorySecurity]::new()
$acl.SetOwner($u.User); $acl.SetAccessRuleProtection($true,$false)
$rule=[Security.AccessControl.FileSystemAccessRule]::new($u.User,'FullControl','ContainerInherit,ObjectInherit','None','Allow')
$acl.AddAccessRule($rule)
[void][IO.Directory]::CreateDirectory($r,$acl)
CheckRoot
""")
        inputs = sorted(a.inputs.iterdir())
        if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", f.name) and f.is_file() for f in inputs):
            p.error("unexpected staged inputs")
        sp.run(["scp", "-B", *SSH, *map(str, inputs), remote], check=True, timeout=90)
        ssh(a.alias, prefix, """
CheckManifest
$lines = [IO.File]::ReadAllLines($m)
foreach ($line in $lines) {
  if ($line -cnotmatch '^([0-9a-f]{64}) ([A-Za-z0-9_.-]+)$' -or (Sha (Join-Path $r $Matches[2])) -cne $Matches[1]) {throw 'Transfer hash mismatch'}
}
if (@(Get-ChildItem -LiteralPath $r -Force).Count -ne $lines.Count+1) {throw 'Unexpected staged file count'}
Write-Output ('TRANSFER_OK files=' + ($lines.Count+1))
""")
        print("Windows root:", home + "\\" + name)
        print("Inputs SHA-256:", manifest)
    elif a.action == "pull":
        if not a.out or not a.out.is_dir():
            p.error("--out must be an existing artifact directory")
        files = ["artifacts.sha256", PRODUCT]
        if (a.inputs / "worker-test.pyz").is_file():
            files.append(UPDATE)
        if any((a.out / f).exists() for f in files):
            p.error("output files already exist")
        ssh(a.alias, prefix, """
CheckManifest
$lines = [IO.File]::ReadAllLines((Join-Path $r 'artifacts.sha256'))
foreach ($line in $lines) {
  if ($line -cnotmatch '^([0-9a-f]{64}) (Hermes Compute Worker(?: QA Update)?[.]exe)$' -or (Sha (Join-Path $r $Matches[2])) -cne $Matches[1]) {throw 'Windows artifact hash mismatch'}
  Write-Output $line
}
""")
        sp.run(["scp", "-B", *SSH, *(remote + f for f in files), str(a.out)], check=True, timeout=60)
        lines = (a.out / "artifacts.sha256").read_text(encoding="ascii").splitlines()
        if len(lines) != len(files)-1:
            raise SystemExit("Artifact manifest count differs")
        data = dict(line.split(" ", 1)[::-1] for line in lines)
        if set(data) != set(files[1:]) or any(digest(a.out / f) != data[f] for f in files[1:]):
            raise SystemExit("Artifact verification failed")
        print("Downloaded artifacts match the Windows artifact manifest.")
    elif a.action == "cleanup":
        ssh(a.alias, prefix, """
CheckManifest
$f = $r + '\\'
if (@(Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith($f,[StringComparison]::OrdinalIgnoreCase) }).Count -ne 0 -or
    @(Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -and $_.CommandLine.IndexOf($r,[StringComparison]::OrdinalIgnoreCase) -ge 0 }).Count -ne 0) {throw 'A QA process is still active'}
function CheckTree([IO.DirectoryInfo]$dir) {
  foreach($entry in $dir.EnumerateFileSystemInfos()) {
    if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {throw 'Unexpected reparse point in QA tree'}
    if ($entry -is [IO.DirectoryInfo]) {CheckTree $entry}
  }
}
CheckTree ([IO.DirectoryInfo]$r)
Remove-Item -LiteralPath $r -Recurse -Force
if (Test-Path -LiteralPath $r) {throw 'Directory still exists'}
Write-Output 'OWN_STAGING_REMOVED'
""")
        ssh(a.alias, prefix, "if (Test-Path -LiteralPath $r) {throw 'Staging reappeared'}; Write-Output 'INDEPENDENT_ABSENCE_CONFIRMED'")
    else:
        ssh(a.alias, prefix, """
CheckManifest
foreach($receipt in @(Get-ChildItem -LiteralPath $r -File -Filter 'qa-*.txt')) {
  Write-Output ('receipt=' + $receipt.Name)
  [IO.File]::ReadAllLines($receipt.FullName)
}
""")


if __name__ == "__main__":
    try:
        main()
    except sp.CalledProcessError as error:
        raise SystemExit(f"Windows transfer or readback failed (exit {error.returncode}).") from None
    except sp.TimeoutExpired:
        raise SystemExit("Windows transfer or readback timed out; inspect the exact QA directory before retrying.") from None