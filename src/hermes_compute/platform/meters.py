"""Read-only worker metrics and fail-closed admission."""

import base64
import ctypes
import json
import math
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import TypeGuard

# Query only numeric fields. Per-process GPU rows are combined by physical engine.
_PS = r"""
$ErrorActionPreference = 'Stop'
$PSModuleAutoLoadingPreference = 'None'
function q($wql) { ([wmisearcher]$wql).Get() }
function n($v) { if ($null -eq $v) { 'null' } else { ([uint64]$v).ToString([cultureinfo]::InvariantCulture) } }
$cpu = $gpu = $free = $total = $null
try { $cpu = (q "SELECT PercentProcessorTime FROM Win32_PerfFormattedData_PerfOS_Processor WHERE Name='_Total'").PercentProcessorTime } catch {}
try {
    $m = q 'SELECT FreePhysicalMemory,TotalVisibleMemorySize FROM Win32_OperatingSystem'
    $free = $m.FreePhysicalMemory; $total = $m.TotalVisibleMemorySize
} catch {}
try {
    $engines = @{}; $peak = $null
    foreach ($row in (q 'SELECT Name,UtilizationPercentage FROM Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine')) {
        $p = $row.UtilizationPercentage
        if ($row.Name -eq '_Total') { continue }
        if ($row.Name -notmatch '^pid_\d+_(luid_0x[0-9a-f]+_0x[0-9a-f]+_phys_\d+_eng_\d+)_engtype_.+$' -or
            $null -eq $p -or $p -lt 0 -or $p -gt 100) { throw 'Invalid GPU counter' }
        $engines[$Matches[1]] += [long]$p
        $peak = [Math]::Max([long]$peak, $engines[$Matches[1]])
    }
    if ($null -ne $peak) { $gpu = [Math]::Min(100L, $peak) }
} catch {}
# Windows 10 can expose native counters without the matching formatted WMI classes.
if ($null -eq $cpu) {
    try {
        $peak = $null
        foreach ($row in (q 'SELECT LoadPercentage FROM Win32_Processor')) {
            $p = $row.LoadPercentage
            if ($null -eq $p -or $p -lt 0 -or $p -gt 100) { throw 'Invalid CPU counter' }
            $peak = [Math]::Max([long]$peak, [long]$p)
        }
        $cpu = $peak
    } catch {}
}
if ($null -eq $gpu) {
    try {
        $cat = [Diagnostics.PerformanceCounterCategory]::new('GPU Engine')
        $a = $cat.ReadCategory()['Utilization Percentage']
        [Threading.Thread]::Sleep(300)
        $b = $cat.ReadCategory()['Utilization Percentage']
        $peak = $null; $engines = @{}
        foreach ($i in $b.Keys) {
            if ($i -eq '_Total') { continue }
            if ($i -notmatch '^pid_\d+_(luid_0x[0-9a-f]+_0x[0-9a-f]+_phys_\d+_eng_\d+)_engtype_.+$' -or
                !$a.Contains($i)) { throw 'Incomplete GPU sample' }
            $p = [Diagnostics.CounterSample]::Calculate($a[$i].Sample, $b[$i].Sample)
            if (![double]::IsNaN($p) -and $p -ge 0 -and $p -le 100) {
                $engines[$Matches[1]] += [double]$p
                $peak = [Math]::Max([double]$peak, $engines[$Matches[1]])
            } else { throw 'Invalid GPU sample' }
        }
        if ($null -ne $peak) { $gpu = [Math]::Ceiling([Math]::Min(100.0, $peak)) }
    } catch {}
}
[Console]::WriteLine(('{{"cpu_pct":{0},"gpu_pct":{1},"ram_free":{2},"ram_total":{3}}}' -f (n $cpu),(n $gpu),(n $free),(n $total)))
"""


def _kernel32():
    if sys.platform != "win32":
        raise OSError("Windows only")
    return ctypes.WinDLL("kernel32.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32


def _system_dir():
    buf = ctypes.create_unicode_buffer(32768)
    n = _kernel32().GetSystemDirectoryW(buf, len(buf))
    if 0 < n < len(buf) and (path := Path(buf.value)).is_absolute():
        return path


def _windows_times():
    values = [ctypes.c_ulonglong() for _ in range(3)]
    try:
        if _kernel32().GetSystemTimes(*(ctypes.byref(v) for v in values)):
            return tuple(v.value for v in values)
    except (AttributeError, OSError):
        pass
    return None


def _windows(out):
    before = _windows_times()
    try:
        status = (ctypes.c_ubyte * 12)()  # SYSTEM_POWER_STATUS; ACLineStatus is byte 0.
        if _kernel32().GetSystemPowerStatus(status) and status[0] in (0, 1):
            out["ac_power"] = bool(status[0])
    except (OSError, AttributeError):
        pass
    try:
        system = _system_dir()
        if system is None:
            return
        exe = system / "WindowsPowerShell/v1.0/powershell.exe"
        payload = base64.b64encode(_PS.encode("utf-16le")).decode("ascii")
        ran = subprocess.run(
            [str(exe), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", payload],
            cwd=system,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            encoding="ascii",
            errors="replace",
            timeout=6,
        )
        data = json.loads(ran.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return
    if isinstance(data, dict):
        for key in ("cpu_pct", "gpu_pct"):
            if _pct(data.get(key)):
                out[key] = data[key]
        _memory(out, data.get("ram_free"), data.get("ram_total"), scale=1024)
        if data.get("cpu_pct") is None and before and (after := _windows_times()):
            # GetSystemTimes includes idle ticks in kernel time.
            idle, kernel, user = (b - a for a, b in zip(before, after, strict=True))
            if 0 <= idle <= kernel and user >= 0 and kernel + user > 0:
                out["cpu_pct"] = 100 * (kernel + user - idle) / (kernel + user)


def _text(path):
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None


def _int(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _cpu_ticks():
    fields = (_text(Path("/proc/stat")) or "").splitlines()
    row = fields[0].split() if fields else []
    if len(row) >= 9 and row[0] == "cpu":
        ticks = [_int(x) for x in row[1:9]]  # Guest time is already in user/nice.
        if all(map(_bytes, ticks)):
            return ticks


def _max_temp(paths):
    raw = (_int(_text(p)) for p in paths)
    return max((t / 1000 for t in raw if t is not None and -273150 <= t <= 1000000), default=None)


def _memory(out, free, total, kind="ram", scale=1):
    if _pair(free, total):
        out.update({kind + "_free": free * scale, kind + "_total": total * scale})


def _linux_power():
    online = discharging = False
    for p in Path("/sys/class/power_supply").glob("*"):
        if _text(p / "scope") == "Device":
            continue
        kind = _text(p / "type") or ""
        if kind in ("Mains", "Wireless") or kind.startswith("USB"):
            online |= _text(p / "online") == "1"
        elif kind == "Battery" and _text(p / "status") == "Discharging":
            discharging = True
    return False if discharging else True if online else None


def _linux(out):
    before = _cpu_ticks()
    if before is not None:
        time.sleep(0.2)
        after = _cpu_ticks()
        if after is not None:
            delta = [b - a for a, b in zip(before, after)]
            if min(delta) >= 0 and (total := sum(delta)) > 0:
                out["cpu_pct"] = 100 * (total - sum(delta[3:5])) / total
    mem = {}
    for line in (_text(Path("/proc/meminfo")) or "").splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[2] == "kB":
            mem[fields[0]] = _int(fields[1])
    _memory(out, mem.get("MemAvailable:"), mem.get("MemTotal:"), scale=1024)
    devices = [p / "device" for p in Path("/sys/class/drm").glob("card[0-9]*") if p.name[4:].isdigit()]
    loads = [_int(_text(p / "gpu_busy_percent")) for p in devices]
    if loads and all(map(_pct, loads)):
        out["gpu_pct"] = max(loads)
    if len(devices) == 1:
        total = _int(_text(devices[0] / "mem_info_vram_total"))
        used = _int(_text(devices[0] / "mem_info_vram_used"))
        if _pair(used, total):
            _memory(out, total - used, total, "vram")
    out["gpu_c"] = _max_temp(t for p in devices for t in p.glob("hwmon/hwmon*/temp*_input"))
    out["cpu_c"] = _max_temp(
        t
        for p in Path("/sys/class/hwmon").glob("hwmon*")
        if _text(p / "name") in ("k10temp", "zenpower", "coretemp", "cpu_thermal")
        for t in p.glob("temp*_input")
    )
    out["ac_power"] = _linux_power()


def sample(root: Path) -> dict:
    """Measure a worker without persisting data; root defines the disk to check."""
    out = dict.fromkeys(
        (
            "cpu_pct gpu_pct cpu_c gpu_c ram_free ram_total vram_free "
            "vram_total disk_free ac_power idle_seconds link_mbps sampled_at"
        ).split()
    )
    out["sampled_at"] = time.time()  # Oldest possible measurement, not end of collection.
    try:
        free = shutil.disk_usage(root).free
        if _bytes(free):
            out["disk_free"] = free
    except OSError:
        pass
    if sys.platform.startswith("linux"):
        _linux(out)
    elif sys.platform == "win32":
        _windows(out)
    return out


def _number(value) -> TypeGuard[int | float]:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _pct(value) -> TypeGuard[int | float]:
    return _number(value) and 0 <= value <= 100


def _bytes(value):
    return type(value) is int and value >= 0


def _pair(free, total):
    return _bytes(free) and _bytes(total) and 0 < total and free <= total


def reasons(
    sample: dict,
    *,
    max_cpu: float = 80,
    max_gpu: float = 80,
    min_ram: int = 1073741824,
    min_disk: int = 536870912,
    max_temp: float = 90,
    require_ac: bool = False,
    max_age: float = 20,
) -> list[str]:
    """Return refusal codes in stable order; an empty list means admission."""
    found = []
    now, stamp = time.time(), sample.get("sampled_at")
    if not _number(stamp) or stamp <= 0 or not _number(now) or now <= 0:
        found.append("time_invalid")
    elif stamp > now:
        found.append("time_future")
    elif now - stamp > max_age:
        found.append("time_stale")
    for key, limit in (("cpu", max_cpu), ("gpu", max_gpu)):
        load = sample.get(key + "_pct")
        if not _pct(load):
            found.append(key + "_unknown")
        elif load >= limit:
            found.append(key + "_high")
    ram, disk = sample.get("ram_free"), sample.get("disk_free")
    for key, valid, value, limit in (
        ("ram", _pair(ram, sample.get("ram_total")), ram, min_ram),
        ("disk", _bytes(disk), disk, min_disk),
    ):
        if not valid or value is None:
            found.append(key + "_unknown")
        elif value <= limit:
            found.append(key + "_low")
    for key in ("cpu", "gpu"):
        temp = sample.get(key + "_c")
        if _number(temp) and temp >= max_temp:
            found.append(key + "_hot")
    ac = sample.get("ac_power")
    if ac is False:
        found.append("on_battery")
    elif require_ac and ac is not True:
        found.append("ac_unknown")
    return found


def validate_activity(rules):
    """Owner-specified executable names only. Linux comm is limited to 15 bytes."""
    import re

    if not isinstance(rules, dict) or not set(rules) <= {"game", "model"}:
        raise ValueError("bad activity policy")
    for names in rules.values():
        if not isinstance(names, list) or not 1 <= len(names) <= 12:
            raise ValueError("bad activity list")
        for name in names:
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. +()-]{0,62}", name)
                or name.strip() != name
            ):
                raise ValueError("expected process name")
            if sys.platform == "linux" and len(name) > 15:
                raise ValueError("Linux comm too long")
            if sys.platform == "win32" and name.lower().endswith(".exe"):
                raise ValueError("omit exe suffix")


def _activity_matches(wanted):
    if sys.platform == "linux":
        import os

        seen = set()
        mine = os.getuid()
        for comm in Path("/proc").glob("[0-9]*/comm"):
            try:
                if comm.stat().st_uid == mine:
                    with comm.open("rb") as f:
                        label = f.read(32).rstrip(b"\n").decode("ascii", "replace")
                    if label in wanted:
                        seen.add(label)
            except (FileNotFoundError, ProcessLookupError):
                continue
        return seen
    if sys.platform != "win32" or not (system := _system_dir()):
        raise OSError("no process meter")
    # Fixed script, no shell interpolation. The only output is a bit per configured name.
    script = """$ErrorActionPreference='Stop'
foreach($name in [Console]::In.ReadToEnd().Split([char]10)) {
    $items=[Diagnostics.Process]::GetProcessesByName($name)
    try { [Console]::Write([int]($items.Length -gt 0)) } finally { foreach($item in $items){$item.Dispose()} }
}"""
    exe = system / "WindowsPowerShell/v1.0/powershell.exe"
    data = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    result = subprocess.run(
        [str(exe), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", data],
        cwd=system,
        capture_output=True,
        check=True,
        input="\n".join(wanted).encode("ascii"),
        timeout=3,
    )
    if set(result.stdout) - set(b"01") or len(result.stdout) != len(wanted):
        raise ValueError("invalid activity sample")
    return {name for name, bit in zip(wanted, result.stdout, strict=True) if bit == 49}


def protected_activity(rules):
    validate_activity(rules)
    if not rules:
        return {}, []
    try:
        matched = _activity_matches(sorted({n for names in rules.values() for n in names}))
    except (OSError, ValueError, subprocess.SubprocessError):
        return {key + "_active": None for key in rules}, [key + "_unknown" for key in rules]
    values = {key + "_active": bool(matched.intersection(names)) for key, names in rules.items()}
    return values, [key for key, active in values.items() if active]
