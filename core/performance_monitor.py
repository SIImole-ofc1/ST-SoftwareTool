"""
Accurate hardware monitoring using psutil (CPU/RAM/Disk/Net) and
Windows WMI via PowerShell for GPU utilization.
"""
import time, os, re, shutil
import subprocess
from typing import List, Optional, Tuple, Dict
from core.osinfo import IS_MAC, IS_WINDOWS, NO_WINDOW


def _find_nvidia_smi() -> Optional[str]:
    for p in [
        r'C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe',
        r'C:\Windows\System32\nvidia-smi.exe',
    ]:
        if os.path.exists(p):
            return p
    return shutil.which('nvidia-smi')

try:
    import psutil as _ps
    _PSUTIL = True
    _ps.cpu_percent(interval=None)          # warm-up so first call is non-zero
    _ps.cpu_percent(interval=None, percpu=True)
except ImportError:
    _PSUTIL = False


# Interfaces whose bytes aren't traffic to the outside world, or are the same bytes counted a
# second time: loopback (programs on this computer talking to each other, e.g. ST-VPN's Tor
# proxy), VPN tunnels (their traffic also crosses Wi-Fi / Ethernet), virtual-machine and
# container switches, AirDrop / hotspot links.
_MAC_REAL = re.compile(r'^(en|pdp_ip)\d+$')
_SKIP = re.compile(
    r'loopback|pseudo-interface|^lo\d*$|^(utun|ipsec|ppp|tun|tap|gif|stf|awdl|llw|ap|anpi|bridge|'
    r'vmnet|docker|virbr|wg|zt|tailscale|nordlynx)\d*$|^veth|^br-|vethernet|virtualbox|vmware|'
    r'hyper-v|teredo|isatap|6to4|wintun|wireguard|openvpn|tap-windows|vpn|npcap|'
    r'local area connection\*|bluetooth',
    re.IGNORECASE)


def counts_as_network(name: str) -> bool:
    """Whether an interface's bytes count as the computer's internet / network traffic."""
    if IS_MAC:
        return bool(_MAC_REAL.match(name))
    return not _SKIP.search(name)


def fmt_rate(kb_s: float) -> str:
    """KB/s → '0 KB/s', '0.4 KB/s', '37 KB/s', '2.3 MB/s'."""
    if kb_s >= 1024:
        return f'{kb_s / 1024:.1f} MB/s'
    if 0.05 <= kb_s < 10:
        return f'{kb_s:.1f} KB/s'
    return f'{kb_s:.0f} KB/s'


class PerformanceMonitor:
    @property
    def available(self) -> bool:
        return _PSUTIL

    # ── CPU ───────────────────────────────────────────────────────────────────

    def cpu_percent(self) -> float:
        """Overall CPU utilization (same source as Task Manager)."""
        return _ps.cpu_percent(interval=None) if _PSUTIL else 0.0

    def cpu_per_core(self) -> List[float]:
        return _ps.cpu_percent(interval=None, percpu=True) if _PSUTIL else []

    def cpu_freq(self) -> Tuple[float, float]:
        """(current_GHz, max_GHz)."""
        if not _PSUTIL:
            return 0.0, 0.0
        try:
            f = _ps.cpu_freq()
            if f:
                return round(f.current / 1000, 2), round(f.max / 1000, 2)
        except Exception:
            pass
        return 0.0, 0.0

    def cpu_info(self) -> Dict:
        name = "Unknown CPU"
        cores_p = _ps.cpu_count(logical=False) or 0 if _PSUTIL else 0
        cores_l = _ps.cpu_count(logical=True)  or 0 if _PSUTIL else 0
        try:
            if IS_WINDOWS:
                import winreg
                k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                    r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
                name = winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
            elif IS_MAC:
                r = subprocess.run(['sysctl', '-n', 'machdep.cpu.brand_string'],
                                   capture_output=True, text=True, timeout=3)
                name = r.stdout.strip() or name
        except Exception:
            pass
        return {"name": name, "physical": cores_p, "logical": cores_l}

    # ── RAM ───────────────────────────────────────────────────────────────────

    def ram(self) -> Tuple[float, float, float]:
        """(used_GB, total_GB, percent)."""
        if not _PSUTIL:
            return 0.0, 0.0, 0.0
        m = _ps.virtual_memory()
        return m.used / 1e9, m.total / 1e9, m.percent

    # ── Disk ──────────────────────────────────────────────────────────────────

    def disks(self) -> List[Dict]:
        if not _PSUTIL:
            return []
        result = []
        for part in _ps.disk_partitions():
            try:
                u = _ps.disk_usage(part.mountpoint)
                result.append({
                    "device":    part.device,
                    "mount":     part.mountpoint,
                    "used_gb":   u.used  / 1e9,
                    "total_gb":  u.total / 1e9,
                    "percent":   u.percent,
                })
            except Exception:
                pass
        return result

    def disk_io(self) -> Tuple[float, float]:
        """(read_MB/s, write_MB/s) since last call."""
        if not _PSUTIL:
            return 0.0, 0.0
        if not hasattr(self, "_disk_t"):
            c = _ps.disk_io_counters()
            self._disk_t = time.time()
            self._disk_r = c.read_bytes if c else 0
            self._disk_w = c.write_bytes if c else 0
            return 0.0, 0.0
        try:
            c = _ps.disk_io_counters()
            if not c:
                return 0.0, 0.0
            now = time.time()
            dt = now - self._disk_t or 1
            rb = (c.read_bytes  - self._disk_r) / dt / 1e6
            wb = (c.write_bytes - self._disk_w) / dt / 1e6
            self._disk_t = now
            self._disk_r = c.read_bytes
            self._disk_w = c.write_bytes
            return max(0, rb), max(0, wb)
        except Exception:
            return 0.0, 0.0

    # ── Network ───────────────────────────────────────────────────────────────

    def network(self) -> Tuple[float, float]:
        """(KB/s sent, KB/s received) since last call, over the real network connections
        only (see counts_as_network). Each interface is compared with itself, so one that
        appears, disappears or resets (VPN on/off, Wi-Fi reconnect) can't make a fake spike."""
        if not _PSUTIL:
            return 0.0, 0.0
        try:
            nics = {n: (c.bytes_sent, c.bytes_recv)
                    for n, c in _ps.net_io_counters(pernic=True).items() if counts_as_network(n)}
        except Exception:
            return 0.0, 0.0
        now = time.monotonic()
        prev, then = getattr(self, "_net_prev", None), getattr(self, "_net_t", None)
        self._net_prev, self._net_t = nics, now
        if prev is None or then is None:
            return 0.0, 0.0
        dt = max(1e-3, now - then)
        sent = recv = 0
        for n, (s, r) in nics.items():
            if n in prev:
                sent += max(0, s - prev[n][0])
                recv += max(0, r - prev[n][1])
        return sent / dt / 1024, recv / dt / 1024

    # ── GPU ───────────────────────────────────────────────────────────────────
    # Probed once: _nvidia_smi = True/False/None(=not yet checked)
    _nvidia_smi: Optional[bool] = None

    def gpu_percent(self) -> Optional[float]:
        """GPU utilisation %.  Windows: nvidia-smi, then WMI.  macOS: the GPU driver's
        "Device Utilization %" from the I/O Registry.  None = unavailable."""
        if IS_MAC:
            return self._gpu_percent_mac()
        if not IS_WINDOWS:
            return None
        # ── nvidia-smi path (NVIDIA GPUs) ──
        if self._nvidia_smi is not False:
            smi = _find_nvidia_smi()
            if smi:
                try:
                    r = subprocess.run(
                        [smi, "--query-gpu=utilization.gpu",
                         "--format=csv,noheader,nounits"],
                        capture_output=True, text=True, timeout=4,
                        creationflags=NO_WINDOW,
                    )
                    if r.returncode == 0:
                        PerformanceMonitor._nvidia_smi = True
                        return min(float(r.stdout.strip().split()[0]), 100.0)
                except Exception:
                    pass
            PerformanceMonitor._nvidia_smi = False

        # ── WMI fallback (AMD / Intel integrated) ──
        ps = (
            "$v=(Get-CimInstance -Namespace 'root/CIMV2' "
            "-Class Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine "
            "-ErrorAction SilentlyContinue | "
            "Where-Object{$_.Name -like '*engtype_3D*'} | "
            "Measure-Object UtilizationPercentage -Sum).Sum; "
            "if($v -eq $null){'none'}else{$v}"
        )
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, timeout=4,
                creationflags=NO_WINDOW,
            )
            out = r.stdout.strip()
            if out and out != "none":
                return min(float(out), 100.0)
        except Exception:
            pass
        return None

    @staticmethod
    def _gpu_percent_mac() -> Optional[float]:
        # Apple Silicon (AGXAccelerator) and Intel/AMD GPUs all publish PerformanceStatistics
        # with "Device Utilization %" on their IOAccelerator; readable without admin rights.
        try:
            r = subprocess.run(['/usr/sbin/ioreg', '-r', '-d', '1', '-w', '0', '-c', 'IOAccelerator'],
                               capture_output=True, text=True, timeout=4)
        except (OSError, subprocess.SubprocessError):
            return None
        values = [int(v) for v in re.findall(r'"Device Utilization %"\s*=\s*(\d+)', r.stdout)]
        return float(min(max(values), 100)) if values else None

    _mac_gpu_name: Optional[str] = None

    @classmethod
    def _gpu_name_mac(cls) -> str:
        """GPU model from System Information, looked up once (it takes about a second)."""
        if cls._mac_gpu_name is None:
            name = "GPU"
            try:
                import json
                r = subprocess.run(['/usr/sbin/system_profiler', 'SPDisplaysDataType', '-json'],
                                   capture_output=True, text=True, timeout=20)
                gpus = json.loads(r.stdout).get('SPDisplaysDataType') or []
                if gpus:
                    name = gpus[0].get('sppci_model') or gpus[0].get('_name') or name
            except Exception:
                pass
            cls._mac_gpu_name = name
        return cls._mac_gpu_name

    def gpu_details(self) -> Dict:
        """
        Returns dict with name, vram_total_gb, vram_used_gb, temp_c
        (best-effort; values default to 0 if unavailable).
        """
        result = {"name": "Unknown GPU", "vram_total_gb": 0.0,
                  "vram_used_gb": 0.0, "temp_c": 0}
        if IS_MAC:
            from core import mac_temps
            result["name"] = self._gpu_name_mac()
            gpu_temp = mac_temps.read().get("gpu")
            if gpu_temp:
                result["temp_c"] = int(round(gpu_temp))
            return result
        if not IS_WINDOWS:
            return result
        if self._nvidia_smi is not False:
            smi = _find_nvidia_smi()
            if smi:
                try:
                    r = subprocess.run(
                        [smi,
                         "--query-gpu=name,memory.total,memory.used,temperature.gpu",
                         "--format=csv,noheader,nounits"],
                        capture_output=True, text=True, timeout=5,
                        creationflags=NO_WINDOW,
                    )
                    if r.returncode == 0:
                        parts = [p.strip() for p in r.stdout.strip().split(",")]
                        if len(parts) >= 4:
                            result["name"]          = parts[0]
                            result["vram_total_gb"] = round(float(parts[1]) / 1024, 1)
                            result["vram_used_gb"]  = round(float(parts[2]) / 1024, 1)
                            result["temp_c"]        = int(parts[3])
                        return result
                except Exception:
                    pass
        # WMI fallback for name + VRAM
        ps = (
            "$c=Get-CimInstance -Class Win32_VideoController -ErrorAction SilentlyContinue "
            "| Select-Object -First 1; "
            "if($c){''+$c.Caption+'|'+[math]::Round($c.AdapterRAM/1GB,1)}else{'Unknown|0'}"
        )
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, timeout=5,
                creationflags=NO_WINDOW,
            )
            parts = r.stdout.strip().split("|")
            result["name"]          = parts[0].strip()
            result["vram_total_gb"] = float(parts[1]) if len(parts) > 1 else 0.0
        except Exception:
            pass
        return result

    def gpu_info(self) -> Dict:
        d = self.gpu_details()
        return {"name": d["name"], "vram_gb": d["vram_total_gb"]}

    # ── CPU Temperature ───────────────────────────────────────────────────────

    def cpu_temp(self) -> Optional[float]:
        """CPU temperature in °C (best-effort). Windows: the hottest ACPI thermal zone, from
        WMI (often needs administrator rights) or else Windows' thermal-zone performance
        counter (readable by every user). macOS: the Apple Silicon die sensors
        (core/mac_temps.py)."""
        if IS_MAC:
            from core import mac_temps
            return mac_temps.read().get("cpu")
        if not IS_WINDOWS:
            return None
        script = '; '.join((
            '$k=$null',
            'try{$k=(Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature'
            ' -ErrorAction Stop | Measure-Object -Property CurrentTemperature -Maximum).Maximum/10}'
            'catch{}',
            'if(-not $k){try{$k=(Get-CimInstance -ClassName'
            ' Win32_PerfFormattedData_Counters_ThermalZoneInformation -ErrorAction Stop'
            ' | Measure-Object -Property Temperature -Maximum).Maximum}catch{}}',
            "if($k){[math]::Round($k-273.15,1)}else{''}",      # both report Kelvin
        ))
        try:
            r = subprocess.run(
                ['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
                capture_output=True, text=True, timeout=8,
                creationflags=NO_WINDOW,
            )
            val = float(r.stdout.strip().replace(',', '.'))
            if 0 < val < 150:
                return val
        except Exception:
            pass
        return None
