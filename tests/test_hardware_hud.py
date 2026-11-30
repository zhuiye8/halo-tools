"""Tests for v0.4.0 hardware controls (EQ, volume, RTC, smart light, beep) & Desk HUD."""

from __future__ import annotations

import time

from halobar.device.screen import EQState, HardwareInfo
from halobar.hud import NotifyBanner, PomodoroTimer, SystemMonitor
from halobar.server import ConsoleServer
from halobar.service import LyricsService, ServiceConfig


def test_eq_state_decode_and_encode_roundtrip():
    # Real 26-byte payload captured from A160 firmware 1.1.1
    raw = bytes.fromhex(
        "02 06 "
        "00 00 3e 06 "
        "01 00 fa 09 "
        "02 03 e8 06 "
        "03 0f a0 04 "
        "04 1f 40 08 "
        "05 3e 80 06"
    )
    eq = EQState.from_custom_bytes(raw, mode=3)
    assert eq.freqs == (62, 250, 1000, 4000, 8000, 16000)
    assert eq.gains_db == (0, 3, 0, -2, 2, 0)

    encoded = eq.encode_custom_bands([4, 3, 0, 1, 2, -2])
    assert len(encoded) == 24
    # Re-parse with 2-byte header
    reparsed = EQState.from_custom_bytes(bytes([2, 6]) + encoded, mode=3)
    assert reparsed.gains_db == (4, 3, 0, 1, 2, -2)


def test_pomodoro_timer_lifecycle():
    p = PomodoroTimer(work_min=1, break_min=1)
    assert p.phase == "work"
    assert p.running is False
    assert "25" not in p.display_text()

    p.start()
    assert p.running is True
    assert p.display_text().startswith("专注 ")

    # Simulate finishing focus phase
    p.remaining = 0.01
    p._last_tick = time.monotonic() - 1.0  # noqa: SLF001
    notice = p.tick()
    assert notice is not None and "专注完成" in notice
    assert p.completed == 1
    assert p.phase == "break"

    p.skip()
    assert p.phase == "work"
    p.pause()
    assert p.running is False
    p.reset()
    assert p.remaining == 60.0


def test_system_monitor_and_notify_banner():
    mon = SystemMonitor()
    stats = mon.sample(min_interval=0.0)
    assert 0 <= stats.cpu_percent <= 100
    assert 0 <= stats.ram_percent <= 100
    assert "CPU" in stats.hud_line() and "RAM" in stats.hud_line()

    banner = NotifyBanner(text="构建完成", expires_at=time.monotonic() + 5.0)
    assert banner.active() is True
    expired = NotifyBanner(text="旧通知", expires_at=time.monotonic() - 1.0)
    assert expired.active() is False


def test_server_hardware_eq_desk_and_notify_endpoints(tmp_path):
    svc = LyricsService(ServiceConfig())
    srv = ConsoleServer(svc, port=0, token="tok")

    code, res = srv.handle_hardware({"volume": 12, "smart_light": False, "beep": False, "shutdown_minutes": 30})
    assert code == 200
    assert res["status"]["hardware"]["volume"] == 12
    assert res["status"]["hardware"]["smart_light"] is False
    assert res["status"]["hardware"]["beep"] is False
    assert res["status"]["hardware"]["shutdown_minutes"] == 30

    code, bad = srv.handle_hardware({"bt_name": "a" * 35})
    assert code == 400 and "error" in bad

    code, eq_res = srv.handle_eq({"mode": 1})
    assert code == 200 and eq_res["ok"] is True

    code, eq_bands = srv.handle_eq({"bands": [3, 2, 0, 1, 2, 1]})
    assert code == 200 and eq_bands["ok"] is True

    code, eq_bad = srv.handle_eq({"bands": [1, 2]})
    assert code == 400

    code, desk_res = srv.handle_desk({"mode": "pomodoro", "work_min": 30, "break_min": 5, "pomodoro_action": "start"})
    assert code == 200
    assert desk_res["desk"]["mode"] == "pomodoro"
    assert desk_res["desk"]["pomodoro"]["running"] is True

    code, notify_res = srv.handle_notify({"text": "部署成功 ✓", "duration": 10})
    assert code == 200
    assert notify_res["desk"]["notify_active"] is True
    assert notify_res["desk"]["notify_text"] == "部署成功 ✓"
