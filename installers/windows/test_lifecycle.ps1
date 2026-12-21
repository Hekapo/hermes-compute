[CmdletBinding()]
param(
  [Parameter(Mandatory=$true)][ValidateNotNullOrEmpty()][string]$ExpectedComputer,
  [Parameter(Mandatory=$true)][ValidateNotNullOrEmpty()][string]$ExpectedUser,
  [Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{64}$')][string]$ProductSha256,
  [Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{64}$')][string]$UpdateSha256,
  [Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{64}$')][string]$WorkerSha256,
  [Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{64}$')][string]$UpdatedWorkerSha256
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

$root = $PSScriptRoot
$user = [Security.Principal.WindowsIdentity]::GetCurrent()
$process = Get-Process -Id $PID
$process.PriorityClass = 'BelowNormal'
if ($env:COMPUTERNAME -ine $ExpectedComputer -or ($user.Name.Split('\')[-1]) -ine $ExpectedUser -or
    $process.SessionId -eq 0 -or ([Security.Principal.WindowsPrincipal]$user).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'QA requires the expected computer and user in a non-elevated interactive Windows session' }
$security = Get-Acl -LiteralPath $root
if ((Split-Path -Leaf $root) -cnotmatch '^HCSetup-[a-f0-9]{32}$' -or (Split-Path -Parent $root) -ine $env:LOCALAPPDATA -or
    (Get-Item -LiteralPath $root).Attributes -band [IO.FileAttributes]::ReparsePoint -or
    $security.GetOwner([Security.Principal.SecurityIdentifier]) -ne $user.User -or -not $security.AreAccessRulesProtected) { throw 'QA directory not owned by the current ordinary user' }
function Get-Sha([string]$Path) { (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant() }
function Assert-True([bool]$Value,[string]$Message) { if (-not $Value) { throw $Message } }
function Check-Private([string]$Path) {
    $acl = Get-Acl -LiteralPath $Path
    $rules = @($acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]))
    Assert-True ($acl.GetOwner([Security.Principal.SecurityIdentifier]) -eq $user.User -and $rules.Count -gt 0 -and
       @($rules | Where-Object { $_.IdentityReference -ne $user.User -or $_.AccessControlType -ne 'Allow' }).Count -eq 0) 'DACL is not current-user-only'
}
function Measure-Load {
    $cpu = (Get-CimInstance Win32_Processor | Measure-Object LoadPercentage -Maximum).Maximum
    $gpu = $null
    try {
        $engines = @(Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine -OperationTimeoutSec 5)
        if ($engines.Count -gt 0) { $gpu = ($engines | Measure-Object UtilizationPercentage -Maximum).Maximum }
    } catch { }
    $sample = [pscustomobject]@{ cpu_percent=$cpu; max_gpu_engine_percent=$gpu }
    Write-Host ($sample | ConvertTo-Json -Compress)
    Assert-True (($null -eq $cpu -or $cpu -lt 70) -and ($null -eq $gpu -or $gpu -lt 75)) 'Resource admission refused'
}
$release = Join-Path $root 'Hermes Compute Worker.exe'
$update = Join-Path $root 'Hermes Compute Worker QA Update.exe'
$embed = Join-Path $root 'python-embed.zip'
Assert-True ((Get-Sha $release) -ceq $ProductSha256) 'Product EXE hash mismatch'
Assert-True ((Get-Sha $update) -ceq $UpdateSha256) 'Update EXE hash mismatch'
Assert-True ((Get-Sha $embed) -ceq '52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964') 'Portable ZIP hash mismatch'
$runtime = Join-Path $root 'runtime'
$system = Join-Path $root 'system-state'
$portable = Join-Path $root 'portable-state'
foreach ($path in @($system,$portable,$runtime)) { Assert-True (-not (Test-Path -LiteralPath $path)) 'QA destinations already exist' }
Check-Private $root
Write-Host ("runner=$($process.Id) start=$($process.StartTime.ToUniversalTime().ToString('o')) session=$($process.SessionId) standard_user=true")
Measure-Load
[void][IO.Directory]::CreateDirectory($system)
[void][IO.Directory]::CreateDirectory($portable)
function Run-Case([string]$Name,[switch]$Upgrade) {
    $exe, $pin = if ($Upgrade) { $update, $UpdateSha256 } else { $release, $ProductSha256 }
    Assert-True ((Get-Sha $exe) -ceq $pin) 'Executable changed before launch'
    $receipt = Join-Path $root ('qa-' + $Name + '.txt')
    Assert-True (-not (Test-Path -LiteralPath $receipt)) 'Stale receipt'
    $p = Start-Process -FilePath $exe -ArgumentList @('--qa',$Name,'--confirm') -WorkingDirectory $root -PassThru
    $start = $p.StartTime.ToUniversalTime().ToString('o')
    if (-not $p.WaitForExit(90000)) { throw "QA timeout for $Name; exact PID=$($p.Id) start=$start; no process terminated" }
    if (-not (Test-Path -LiteralPath $receipt)) { throw "Missing receipt: $Name, exit=$($p.ExitCode)" }
    Check-Private $receipt
    $rows = [IO.File]::ReadAllLines($receipt)
    Assert-True ($rows -ccontains "case=$Name" -and $rows -ccontains "pid=$($p.Id)" -and $rows -ccontains "start=$start" -and
        $rows -ccontains "session=$($process.SessionId)") 'Process identity receipt disagrees'
    Write-Host ("$Name exit=$($p.ExitCode) pid=$($p.Id) start=$start " + ($rows | Where-Object { $_.StartsWith('note=') }))
    Assert-True ($p.ExitCode -eq 0 -and $rows -ccontains 'code=0') "QA failed: $Name"
}
function State([string]$Parent,[string]$Pin) {
    $base = Join-Path $Parent 'Hermes Compute Worker'
    $work = Join-Path $base 'worker'
    foreach ($directory in @($base,$work)) { Check-Private $directory }
    # Python's Windows mode 0700 store gives full control to OWNER RIGHTS, SYSTEM and Administrators.
    $store = Get-Acl -LiteralPath (Join-Path $work 'data')
    $allowed = @($user.User.Value,'S-1-3-4','S-1-5-18','S-1-5-32-544')
    $rules = @($store.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]))
    Assert-True ($store.GetOwner([Security.Principal.SecurityIdentifier]) -eq $user.User -and $store.AreAccessRulesProtected -and
        $rules.Count -gt 0 -and @($rules | Where-Object { $_.IdentityReference.Value -notin $allowed -or $_.AccessControlType -ne 'Allow' }).Count -eq 0) 'Unexpected Windows store DACL'
    $policy = Join-Path $work 'policy.json'
    $registration = @(Get-ChildItem -LiteralPath $base -Filter 'registration-*.json' -File -Force)
    Assert-True ($registration.Count -eq 1) 'Expected exactly one external registration'
    Check-Private $registration[0].FullName
    Check-Private $policy
    Assert-True ((Get-Sha (Join-Path $work 'worker.pyz')) -ceq $Pin) 'Wrong installed payload hash'
    $config = [IO.File]::ReadAllText($policy) | ConvertFrom-Json
    Assert-True ($config.operations.Count -eq 1 -and $config.operations[0] -ceq 'pycheck' -and [long]$config.limit -eq 64MB) 'Wrong policy or limit'
    # Compare digests in memory; no registration content or digest leaves this process.
    @{ Root=$work; Reg=$registration[0].FullName; RegistrationDigest=(Get-Sha $registration[0].FullName); PolicyDigest=(Get-Sha $policy) }
}
Run-Case ui
Run-Case system-install
$s0 = State $system $WorkerSha256
Run-Case system-verify
Run-Case system-wrongpin
Run-Case system-cancel
Run-Case system-update -Upgrade
$s1 = State $system $UpdatedWorkerSha256
Assert-True ($s0.RegistrationDigest -eq $s1.RegistrationDigest -and $s0.PolicyDigest -eq $s1.PolicyDigest) 'Update changed registration or policy'
Run-Case system-uninstall
Assert-True (-not (Test-Path -LiteralPath $s1.Root) -and (Get-Sha $s1.Reg) -ceq $s1.RegistrationDigest) 'Uninstall did not preserve external registration'

Measure-Load
Add-Type -AssemblyName System.IO.Compression.FileSystem
[IO.Compression.ZipFile]::ExtractToDirectory($embed, $runtime)
$extra = Join-Path $runtime 'qa-extra-not-executable.txt'
[IO.File]::WriteAllText($extra, 'isolated negative control')
try { Run-Case portable-extra } finally { [IO.File]::Delete($extra) }
$pth = Join-Path $runtime 'python314._pth'
$original = [IO.File]::ReadAllBytes($pth)
[IO.File]::AppendAllText($pth, '# isolated test')
try { Run-Case portable-tamper } finally { [IO.File]::WriteAllBytes($pth,$original) }
Run-Case portable-install
$s2 = State $portable $WorkerSha256
Run-Case portable-verify
Run-Case portable-uninstall
Assert-True (-not (Test-Path -LiteralPath $s2.Root) -and (Get-Sha $s2.Reg) -ceq $s2.RegistrationDigest) 'Portable uninstall did not preserve external registration'
Measure-Load
Write-Host 'PASS: verified EXEs, visible WinForms, installed/portable Python lifecycle, private registration, update, and negative controls'