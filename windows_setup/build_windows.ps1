[CmdletBinding()]
param([Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{64}$')][string]$InputManifestSha256)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

$root = $PSScriptRoot
$before = Get-Process -Id $PID
$before.PriorityClass = 'BelowNormal'
$framework = Join-Path $env:windir 'Microsoft.NET\Framework64\v4.0.30319'
$csc = Join-Path $framework 'csc.exe'
if (-not [IO.File]::Exists($csc)) { throw '64-bit .NET Framework csc.exe was not found' }
function Get-Sha([string]$Path) { (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant() }
$manifest = Join-Path $root 'inputs.sha256'
if ((Get-Sha $manifest) -cne $InputManifestSha256) { throw 'Input manifest hash mismatch' }
$items = @{}
foreach ($line in [IO.File]::ReadAllLines($manifest)) {
    if ($line -cnotmatch '^([0-9a-f]{64}) ([A-Za-z0-9_.-]+)$' -or $items.ContainsKey($Matches[2])) { throw 'Invalid input manifest' }
    $hash, $name = $Matches[1], $Matches[2]
    $path = Join-Path $root $name
    $item = Get-Item -LiteralPath $path
    if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or (Get-Sha $path) -cne $hash) { throw "Input integrity: $name" }
    $items.Add($name, $hash)
}
$common = 'Setup.cs','LanOffer.cs','MainForm.cs','Qa.cs','app.manifest','build_windows.ps1','install_worker.py','installer.sha256','worker.pyz','worker.sha256','portable.sha256'
$extras = 'test_lifecycle.ps1','worker-test.pyz','worker-test.sha256','python-embed.zip'
$qa = $items.ContainsKey('worker-test.pyz')
$expected = if ($qa) { $common + $extras } else { $common }
if ($items.Count -ne $expected.Count -or @($expected | Where-Object { -not $items.ContainsKey($_) }).Count -ne 0) { throw 'Unexpected build input set' }
if ([IO.File]::ReadAllText((Join-Path $root 'installer.sha256')).Trim() -cne $items['install_worker.py']) { throw 'Installer pin mismatch' }
if ([IO.File]::ReadAllText((Join-Path $root 'worker.sha256')).Trim() -cne $items['worker.pyz']) { throw 'Worker pin mismatch' }
if ($qa -and [IO.File]::ReadAllText((Join-Path $root 'worker-test.sha256')).Trim() -cne $items['worker-test.pyz']) { throw 'QA worker pin mismatch' }
$artifacts = Join-Path $root 'artifacts.sha256'
$product = 'Hermes Compute Worker.exe'
$variant = 'Hermes Compute Worker QA Update.exe'
foreach ($target in @($product, $variant, 'artifacts.sha256')) {
    if (Test-Path -LiteralPath (Join-Path $root $target)) { throw 'Build destinations must not exist' }
}

function Build([string]$Name,[string]$Archive,[string]$Pin) {
    # Use relative csc arguments inside the already verified input directory.
    $arguments = @('/nologo','/noconfig','/target:winexe','/platform:anycpu','/optimize+','/warnaserror+','/codepage:65001',
        '/win32manifest:app.manifest','/resource:install_worker.py,install_worker.py',"/resource:$Archive,worker.pyz", "/resource:$Pin,worker.sha256",
        '/resource:portable.sha256,portable.sha256','/resource:installer.sha256,installer.sha256',"/out:$Name")
    $arguments += @('System.dll','System.Core.dll','System.Drawing.dll','System.Windows.Forms.dll','System.ServiceProcess.dll') | ForEach-Object { '/reference:' + (Join-Path $framework $_) }
    $arguments += 'Setup.cs','LanOffer.cs','MainForm.cs','Qa.cs'
    & $csc @arguments
    if ($LASTEXITCODE -ne 0 -or -not [IO.File]::Exists((Join-Path $root $Name))) { throw "csc failed ($LASTEXITCODE)" }
}
Push-Location -LiteralPath $root
try {
    Build $product 'worker.pyz' 'worker.sha256'
    if ($qa) { Build $variant 'worker-test.pyz' 'worker-test.sha256' }
} finally { Pop-Location }
$record = @((Get-Sha (Join-Path $root $product)) + ' ' + $product)
if ($qa) { $record += (Get-Sha (Join-Path $root $variant)) + ' ' + $variant }
[IO.File]::WriteAllLines($artifacts, $record, [Text.Encoding]::ASCII)
Write-Output $record
