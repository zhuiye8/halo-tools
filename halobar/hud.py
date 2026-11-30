"""Zero-flash-wear Desk HUD: Win32 system monitor, Pomodoro timer, and notify banner.

Everything here writes only to the speaker's RAM text slot (``0x00``) at a
relaxed 1–2 second cadence, so there is zero flash memory wear.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import time
from dataclasses import dataclass


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wt.DWORD),
        ("dwMemoryLoad", wt.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]

    def to_int(self) -> int:
        return (int(self.dwHighDateTime) << 32) | int(self.dwLowDateTime)


@dataclass(frozen=True)
class SystemStats:
    cpu_percent: int = 0
    ram_percent: int = 0
    ram_used_gb: float = 0.0
    ram_total_gb: float = 0.0

    def hud_line(self) -> str:
        return f"CPU {self.cpu_percent:2d}%  RAM {self.ram_percent:2d}%"

    def as_dict(self) -> dict[str, object]:
        return {
            "cpu_percent": self.cpu_percent,
            "ram_percent": self.ram_percent,
            "ram_used_gb": round(self.ram_used_gb, 1),
            "ram_total_gb": round(self.ram_total_gb, 1),
        }


class SystemMonitor:
    """Dependency-free Windows CPU & RAM sampler via kernel32 ctypes."""

    def __init__(self) -> None:
        self._last_idle = 0
        self._last_kernel = 0
        self._last_user = 0
        self._last_sample_at = 0.0
        self._cached = SystemStats()
        try:
            self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except Exception:  # noqa: BLE001 - non-Windows
            self._k32 = None

    def sample(self, *, min_interval: float = 1.2) -> SystemStats:
        now = time.monotonic()
        if now - self._last_sample_at < min_interval and self._last_sample_at > 0:
            return self._cached
        self._last_sample_at = now
        if self._k32 is None:
            return self._cached

        cpu = self._cached.cpu_percent
        try:
            idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
            if self._k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                i_val, k_val, u_val = idle.to_int(), kernel.to_int(), user.to_int()
                if self._last_kernel > 0:
                    d_idle = i_val - self._last_idle
                    d_total = (k_val - self._last_kernel) + (u_val - self._last_user)
                    if d_total > 0:
                        cpu = max(0, min(100, int(round((1.0 - d_idle / d_total) * 100))))
                self._last_idle, self._last_kernel, self._last_user = i_val, k_val, u_val
        except Exception:  # noqa: BLE001
            pass

        ram_pct = self._cached.ram_percent
        ram_used = self._cached.ram_used_gb
        ram_total = self._cached.ram_total_gb
        try:
            mem = _MEMORYSTATUSEX()
            mem.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if self._k32.GlobalMemoryStatusEx(ctypes.byref(mem)):
                ram_pct = int(mem.dwMemoryLoad)
                ram_total = mem.ullTotalPhys / (1024 ** 3)
                ram_used = (mem.ullTotalPhys - mem.ullAvailPhys) / (1024 ** 3)
        except Exception:  # noqa: BLE001
            pass

        self._cached = SystemStats(
            cpu_percent=cpu,
            ram_percent=ram_pct,
            ram_used_gb=ram_used,
            ram_total_gb=ram_total,
        )
        return self._cached


class PomodoroTimer:
    """Focus / break countdown state machine for the PixelBar desk display."""

    def __init__(self, work_min: int = 25, break_min: int = 5) -> None:
        self.work_min = max(1, min(180, int(work_min)))
        self.break_min = max(1, min(60, int(break_min)))
        self.phase: str = "work"            # work | break
        self.running: bool = False
        self.remaining: float = float(self.work_min * 60)
        self.completed: int = 0
        self._last_tick: float = 0.0

    def configure(self, *, work_min: int | None = None, break_min: int | None = None) -> None:
        if work_min is not None:
            self.work_min = max(1, min(180, int(work_min)))
        if break_min is not None:
            self.break_min = max(1, min(60, int(break_min)))
        if not self.running:
            self.remaining = float((self.work_min if self.phase == "work" else self.break_min) * 60)

    def start(self) -> None:
        if self.remaining <= 0:
            self.remaining = float((self.work_min if self.phase == "work" else self.break_min) * 60)
        self.running = True
        self._last_tick = time.monotonic()

    def pause(self) -> None:
        self.tick()
        self.running = False

    def reset(self) -> None:
        self.running = False
        self.phase = "work"
        self.remaining = float(self.work_min * 60)

    def skip(self) -> None:
        self.phase = "break" if self.phase == "work" else "work"
        self.remaining = float((self.work_min if self.phase == "work" else self.break_min) * 60)
        self._last_tick = time.monotonic()

    def tick(self) -> str | None:
        """Advance timer; returns a transition notice text when a phase finishes."""
        if not self.running:
            return None
        now = time.monotonic()
        if self._last_tick <= 0:
            self._last_tick = now
            return None
        dt = max(0.0, now - self._last_tick)
        self._last_tick = now
        self.remaining = max(0.0, self.remaining - dt)
        if self.remaining <= 0.0:
            if self.phase == "work":
                self.completed += 1
                self.phase = "break"
                self.remaining = float(self.break_min * 60)
                return f"专注完成！休息 {self.break_min} 分钟"
            self.phase = "work"
            self.remaining = float(self.work_min * 60)
            return "休息结束 · 开始专注"
        return None

    def display_text(self) -> str:
        secs = max(0, int(round(self.remaining)))
        mm, ss = divmod(secs, 60)
        prefix = "专注" if self.phase == "work" else "休息"
        if not self.running:
            return f"{prefix}暂停 {mm:02d}:{ss:02d}"
        return f"{prefix} {mm:02d}:{ss:02d}"

    def as_dict(self) -> dict[str, object]:
        return {
            "phase": self.phase,
            "running": self.running,
            "remaining": int(round(self.remaining)),
            "work_min": self.work_min,
            "break_min": self.break_min,
            "completed": self.completed,
            "display": self.display_text(),
        }


@dataclass
class NotifyBanner:
    text: str
    expires_at: float
    color: tuple[int, int, int] | None = None

    def active(self, now: float | None = None) -> bool:
        return (now if now is not None else time.monotonic()) < self.expires_at
