"""Tests for v0.4.0 hardware controls (EQ, volume, RTC, smart light, beep) & Desk HUD."""

from __future__ import annotations

import time
from unittest.mock import Mock

import pytest

from halobar.device import protocol
from halobar.device.screen import EQState, RenderError, Screen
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

    patch = {"volume": 12, "smart_light": False, "beep": False, "shutdown_minutes": 30}
    assert srv.handle_hardware(patch)[0] == 409
    assert srv.handle_eq({"mode": 1})[0] == 409
    assert srv.handle_eq({"reset": "false"})[0] == 400
    assert srv.handle_hardware({"sync_time": True, "clock_format": "12h"})[0] == 409
    assert svc.config.clock_format == "24h"
    assert svc._hw_request is None and svc._eq_request is None
    svc._set_status(connected=True)
    code, res = srv.handle_hardware(patch)
    assert code == 200
    assert res["status"]["hardware"]["volume"] is None
    assert svc._hw_request == patch
    assert srv.handle_hardware({"power_off": "false"})[0] == 400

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

@pytest.fixture
def screen_transport():
    transport = Mock()
    transport.read_until.side_effect = [bytes([2, 0, 0, 64]), bytes([1, 1, 1])]
    screen = Screen(transport)
    transport.reset_mock()
    return screen, transport


def test_console_eq_waits_for_device_echo_and_delayed_readback(screen_transport):
    screen, transport = screen_transport
    old = bytes.fromhex("0206 00003e06 0100fa06 0203e806 030fa006 041f4006 053e8006")
    new = old[:13] + bytes([7]) + old[14:]
    transport.read_until.side_effect = [
        bytes([0]), old, bytes([3]), old, new[2:],
        bytes([3]), old, bytes([3]), new,
    ]
    svc = LyricsService()
    svc._screen = screen
    svc._set_status(connected=True)
    srv = ConsoleServer(svc, port=0, token="test")
    assert srv.handle_eq({"bands": [0, 0, 1, 0, 0, 0]})[0] == 200
    svc._apply_eq_request(svc._eq_request)
    result = srv.status_payload()
    assert result["eq_error"] == ""
    assert [b["gain"] for b in result["eq"]["bands"]] == [0, 0, 1, 0, 0, 0]
    assert result["eq"]["mode"] == 3
    writes = [call.args[0] for call in transport.write.call_args_list]
    assert writes.count(protocol.build_packet(0x46, new[2:])) == 1
    assert writes.count(protocol.build_packet(0xC4, bytes([3]))) == 1
    assert [call.args for call in transport.read_until.call_args_list] == [
        (0xD5, 600), (0x43, 600), (0xD5, 600), (0x43, 600), (0x46, 800),
        (0xD5, 600), (0x43, 600), (0xD5, 600), (0x43, 600),
    ]


def test_eq_rejects_incomplete_band_table_and_wrong_echo(screen_transport):
    screen, transport = screen_transport
    transport.read_until.side_effect = [bytes([0]), bytes([2, 6, 0, 0, 62, 6])]
    with pytest.raises(RenderError, match="六段"):
        screen.set_custom_eq([0] * 6)
    raw = bytes([2, 6]) + EQState().encode_custom_bands([0] * 6)
    transport.read_until.side_effect = [bytes([3]), raw, bytes([1])]
    with pytest.raises(RenderError, match="未确认"):
        screen.set_custom_eq([1] * 6)


def test_telemetry_timeouts_and_battery_fallback(screen_transport):
    screen, transport = screen_transport
    transport.read_until.side_effect = TimeoutError()
    info = screen.get_hardware_info()
    assert info.volume is None and info.battery is None and info.beep is None
    transport.read_until.side_effect = [bytes([16, 9]), b"", bytes([20]), bytes([5, 0]),
                                       bytes([14, 1, 1]), bytes([0, 30]), b"", b"Bar"]
    info = screen.get_hardware_info()
    assert (info.volume, info.battery, info.smart_light, info.beep) == (9, 20, False, True)
    transport.read_until.side_effect = TimeoutError("volume read timed out")
    svc = LyricsService()
    svc._screen = screen
    svc._apply_hardware_request({"volume": 10})
    assert "volume read timed out" in svc.status().hardware_error
    assert svc.status().hardware["volume"] is None


def test_rtc_write_and_ambient_reset_readback(screen_transport):
    from datetime import date

    screen, transport = screen_transport
    screen.sync_time(hour_format="12h")
    report = transport.write.call_args.args[0]
    assert report[3:6] == bytes([0x77, 0, 9])
    assert date(int.from_bytes(report[6:8], "big"), report[8], report[9]) == date.today()
    assert report[13] == 1 and report[14] == int(report[10] >= 12)
    transport.read_until.side_effect = [bytes.fromhex("20 01 01 10 20 30 40 05")]
    ambient = screen.reset_ambient()
    assert ambient.rgb == (16, 32, 48) and ambient.speed == 5
    writes = [call.args[0][3] for call in transport.write.call_args_list]
    assert writes == [0x77, 0x72, 0x6A]
