"""High-level Halo PixelBar screen API (text, layout, colour, snapshot/restore).

Everything here was verified against firmware 1.1.1 on a Halo PixelBar A160.
The device exposes two independent text slots:

* ``TEXT_SOURCE_CUSTOM`` (0x00) - the "self-created space" text, max 16 chars / 48 bytes.
* ``TEXT_SOURCE_LYRIC``  (0x0E) - the native lyric overlay slot, reports 80 chars
  capacity but still accepts at most one 48-byte packet per write.

All writes are verified by read-back where the firmware supports it.  A failed
write is never retried automatically: an uncertain device state is worse than a
visible error, and the caller decides whether to continue.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from . import protocol
from .transport import WinHidTransport

log = logging.getLogger(__name__)


class Align(str, Enum):
    LEFT = "left"
    CENTER = "center"
    RIGHT = "right"
    JUSTIFY = "justify"

    @property
    def code(self) -> int:
        return {"left": 0, "center": 1, "right": 2, "justify": 3}[self.value]


class Scroll(str, Enum):
    LEFT_TO_RIGHT = "ltr"
    RIGHT_TO_LEFT = "rtl"

    @property
    def code(self) -> int:
        return {"ltr": 0, "rtl": 1}[self.value]


class RenderError(RuntimeError):
    """Raised when the device rejects or fails to confirm a screen write."""


AMBIENT_EFFECTS = {
    1: "呼吸",
    2: "潮汐",
    3: "常亮",
    4: "涟漪",
    5: "流光",
    6: "动感",
}
_AMBIENT_RGB_EFFECTS = {1, 3}
_AMBIENT_SPEED_EFFECTS = {1, 2}
_AMBIENT_POWER_SLOT = 7

EQ_MODES = {
    0: "音乐",
    1: "游戏",
    2: "电影",
    3: "自定义",
}
DEFAULT_EQ_FREQS = (62, 250, 1000, 4000, 8000, 16000)


@dataclass(frozen=True)
class EQState:
    """Decoded A160 EQ preset (0xD5) + 6-band custom DSP EQ (0x43)."""

    mode: int = 0
    raw_index: int = 2
    freqs: tuple[int, ...] = DEFAULT_EQ_FREQS
    gains_db: tuple[int, ...] = (0, 0, 0, 0, 0, 0)

    @classmethod
    def from_custom_bytes(cls, payload: bytes, mode: int = 0) -> "EQState":
        if len(payload) < 2:
            raise RenderError("EQ 频段回包过短")
        raw_index = payload[0]
        count = payload[1]
        band_len = 4 if raw_index in (2, 3, 7, 16) else 6
        if count != 6 or len(payload) < 2 + count * band_len:
            raise RenderError("设备未返回完整的六段 EQ")
        freqs: list[int] = []
        gains: list[int] = []
        off = 2
        for _ in range(count):
            freq = int.from_bytes(payload[off + 1:off + 3], "big")
            raw_gain = payload[off + 3]
            freqs.append(freq)
            gains.append(max(-6, min(6, raw_gain - 6)))
            off += band_len
        return cls(
            mode=mode,
            raw_index=raw_index,
            freqs=tuple(freqs),
            gains_db=tuple(gains),
        )

    def encode_custom_bands(self, gains_db: list[int] | tuple[int, ...]) -> bytes:
        """Build the 24-byte A160 payload for the 6 hardware DSP bands."""
        out = bytearray()
        for idx, freq in enumerate(self.freqs):
            db = int(gains_db[idx]) if idx < len(gains_db) else 0
            raw_gain = max(0, min(12, db + 6))
            out.append(idx)
            out += int(freq).to_bytes(2, "big")
            out.append(raw_gain)
        return bytes(out)

    def as_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "mode_name": EQ_MODES.get(self.mode, str(self.mode)),
            "bands": [
                {"index": i, "freq": f, "gain": g}
                for i, (f, g) in enumerate(zip(self.freqs, self.gains_db))
            ],
        }


@dataclass(frozen=True)
class HardwareInfo:
    """Snapshot of A160 hardware controls (volume, battery, smart light, beep, BT, shutdown)."""

    volume: int | None = None
    max_volume: int = 16
    battery: int | None = None
    charging: bool = False
    smart_light: bool | None = None
    smart_light_prefix: int = 0x05
    beep: bool | None = None
    beep_prefix: int = 0x0E
    beep_slot: int = 0x01
    shutdown_minutes: int | None = None
    bt_mac: str = ""
    bt_name: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "volume": self.volume,
            "max_volume": self.max_volume,
            "battery": self.battery,
            "charging": self.charging,
            "smart_light": self.smart_light,
            "beep": self.beep,
            "shutdown_minutes": self.shutdown_minutes,
            "bt_mac": self.bt_mac,
            "bt_name": self.bt_name,
        }


@dataclass(frozen=True)
class AmbientState:
    """Decoded ``0x6A`` ambient light strip state (A160 firmware 1.1.1).

    Wire layout (44 bytes on A160)::

        [0]     zone/device prefix (0x20 on A160, 0x13 on A106)
        [1]     active effect id (1..6, or 7 when powered off)
        [2..]   repeating 6-byte slots: <slot_id> <p1> <p2> <p3> <brightness> <speed>
                slot 1 (breathing) / slot 3 (static): p1..p3 = R, G, B
                slot 7 (power): p3 = 1 (on) / 0 (off)
    """

    prefix: int = 0x20
    effect: int = 1
    enabled: bool = True
    rgb: tuple[int, int, int] = (195, 185, 255)
    brightness: int = 100
    speed: int = 8
    slots: dict[int, bytes] = field(default_factory=dict)

    @classmethod
    def from_bytes(cls, payload: bytes) -> "AmbientState":
        if len(payload) < 8:
            raise RenderError(f"unexpected ambient state length {len(payload)}")
        prefix = payload[0]
        raw_effect = payload[1]
        slots: dict[int, bytes] = {}
        for off in range(2, len(payload) - 5, 6):
            slot = bytes(payload[off:off + 6])
            slots[slot[0]] = slot

        power_slot = slots.get(_AMBIENT_POWER_SLOT)
        enabled = raw_effect != _AMBIENT_POWER_SLOT and (
            power_slot is None or power_slot[3] != 0
        )
        effect = raw_effect if raw_effect in AMBIENT_EFFECTS else 1

        active_slot = slots.get(effect) or slots.get(1)
        rgb_slot = (
            slots.get(effect) if effect in _AMBIENT_RGB_EFFECTS else None
        ) or slots.get(1) or slots.get(3)
        rgb = (rgb_slot[1], rgb_slot[2], rgb_slot[3]) if rgb_slot else (195, 185, 255)
        brightness = active_slot[4] if (active_slot and active_slot[4] <= 100) else 100
        speed_slot = (
            slots.get(effect) if effect in _AMBIENT_SPEED_EFFECTS else None
        ) or slots.get(1)
        speed = speed_slot[5] if (speed_slot and 1 <= speed_slot[5] <= 10) else 8

        return cls(
            prefix=prefix,
            effect=effect,
            enabled=enabled,
            rgb=rgb,
            brightness=brightness,
            speed=speed,
            slots=slots,
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "effect": self.effect,
            "color": list(self.rgb),
            "brightness": self.brightness,
            "speed": self.speed,
        }


@dataclass(frozen=True)
class ScreenState:
    """The 12-byte ``0xEE`` screen state.

    Layout (verified)::

        [0]     always 0
        [1..3]  active RGB colour
        [4]     combination selector (0 on this firmware)
        [5]     mode   1 = scene, 2 = text layout
        [6]     category / template id
        [7]     option (alignment, scroll direction, ...)
        [8]     template (255 = none)
        [9..11] music-visualiser options (lyric overlay enable / preset)
    """

    raw: bytes

    @classmethod
    def from_bytes(cls, payload: bytes) -> "ScreenState":
        if len(payload) not in (9, 12):
            raise RenderError(f"unexpected screen state length {len(payload)}")
        return cls(raw=bytes(payload))

    @property
    def rgb(self) -> tuple[int, int, int]:
        return self.raw[1], self.raw[2], self.raw[3]

    @property
    def mode(self) -> int:
        return self.raw[5]

    @property
    def category(self) -> int:
        return self.raw[6]

    @property
    def option(self) -> int:
        return self.raw[7]

    @property
    def lyric_overlay(self) -> tuple[int, int, int]:
        tail = self.raw[9:12]
        return (tail[0], tail[1], tail[2]) if len(tail) == 3 else (0, 0, 0)

    def as_restore_payload(self) -> bytes:
        """Build the ``0xEF`` payload that returns to this state."""
        return bytes([2]) + self.raw[1:9]


@dataclass
class DisplaySnapshot:
    """Everything needed to put the screen back the way we found it."""

    state: bytes
    text_custom: bytes
    text_lyric: bytes
    fingerprint: str = ""

    def to_json(self) -> dict:
        return {
            "state": self.state.hex(),
            "text_custom": self.text_custom.hex(),
            "text_lyric": self.text_lyric.hex(),
            "fingerprint": self.fingerprint,
        }

    @classmethod
    def from_json(cls, data: dict) -> "DisplaySnapshot":
        return cls(
            state=bytes.fromhex(data["state"]),
            text_custom=bytes.fromhex(data["text_custom"]),
            text_lyric=bytes.fromhex(data["text_lyric"]),
            fingerprint=data.get("fingerprint", ""),
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_json(), ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "DisplaySnapshot | None":
        if not path.exists():
            return None
        try:
            return cls.from_json(json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, KeyError) as exc:
            log.warning("ignoring corrupt snapshot %s: %s", path, exc)
            return None


def gamma_correct_rgb(
    rgb: tuple[int, int, int],
    gamma: float = 2.2,
    white_balance: tuple[float, float, float] = (1.0, 0.58, 0.62),
) -> tuple[int, int, int]:
    """Map sRGB colour to linear PWM LED drive with white-balance & peak brightness.

    Halo PixelBar's SMD RGB LEDs drive R/G/B linearly and have noticeably higher
    blue/green luminous efficacy than red.  Combining gamma 2.2 with per-channel
    white balance ``(1.0, 0.58, 0.62)`` and preserving the dominant channel's
    brightness keeps colours bright, saturated, and true to hue (e.g.
    ``#F0B4C8`` -> ``(240, 74, 100)``).  Pure greys/white stay untouched for
    maximum brightness.
    """
    r, g, b = (max(0, min(255, int(c))) for c in rgb)
    if r == g == b:
        return (r, g, b)
    peak = max(r, g, b)
    lin = [((c / 255.0) ** gamma) * wb for c, wb in zip((r, g, b), white_balance)]
    lin_peak = max(lin)
    if lin_peak <= 0.0:
        return (0, 0, 0)
    scale = peak / lin_peak
    return (
        max(0, min(255, int(round(lin[0] * scale)))),
        max(0, min(255, int(round(lin[1] * scale)))),
        max(0, min(255, int(round(lin[2] * scale)))),
    )


def _encode_text_state(source: int, text: str) -> bytes:
    """Payload to replay a text slot verbatim during restore."""
    raw = text.encode("utf-8")
    return bytes([source, len(raw)]) + raw


class Screen:
    """A connected Halo PixelBar."""

    def __init__(self, transport: WinHidTransport | None = None) -> None:
        owned = transport is None
        self.transport = transport or WinHidTransport()
        self.protocol_version = 0
        self.firmware = ""
        self._lyric_overlay_active = False
        self._active_layout: tuple[object, ...] | None = None
        self._ambient_cache: AmbientState | None = None
        try:
            self._handshake()
        except Exception:
            if owned:
                self.transport.close()
            raise

    # ---------------------------------------------------------------- lifecycle
    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "Screen":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _handshake(self) -> None:
        payload = self._request(protocol.CMD_HANDSHAKE)
        if len(payload) != 4 or payload[1] != 0:
            raise RenderError(f"unexpected handshake reply {payload.hex(' ')}")
        self.protocol_version = payload[0]
        version = self._request(protocol.CMD_VERSION)
        self.firmware = ".".join(str(part) for part in version)
        log.info("device protocol=%d firmware=%s", self.protocol_version, self.firmware)

    # ------------------------------------------------------------------- basics
    def _send(self, command: int, payload: bytes = b"") -> None:
        self.transport.write(protocol.build_packet(command, payload))

    def _request(self, command: int, payload: bytes = b"", timeout_ms: int = 3000) -> bytes:
        self._send(command, payload)
        return self.transport.read_until(command, timeout_ms)

    def state(self) -> ScreenState:
        return ScreenState.from_bytes(self._request(protocol.CMD_SCREEN_GET))

    def ambient_state(self) -> AmbientState:
        """Query the surround ambient light strip (``0x6A``)."""
        state = AmbientState.from_bytes(self._request(protocol.CMD_LIGHT_GET))
        self._ambient_cache = state
        return state

    def _send_light(self, payload: bytes, repeats: int = 3, delay_s: float = 0.03) -> None:
        import time as _time

        for attempt in range(repeats):
            self._send(protocol.CMD_LIGHT_SET, payload)
            if attempt + 1 < repeats:
                _time.sleep(delay_s)

    def set_ambient(
        self,
        *,
        enabled: bool | None = None,
        effect: int | None = None,
        rgb: tuple[int, int, int] | None = None,
        brightness: int | None = None,
        speed: int | None = None,
    ) -> AmbientState:
        """Control the surround RGB ambient light strip (``0x6B``).

        Verified on A160 firmware 1.1.1: uses prefix ``0x20`` (read dynamically
        from ``0x6A``), slot 7 for power on/off, and repeats ``0x6B`` 3 times
        with 30 ms spacing so the MCU applies the change reliably.
        """
        current = self._ambient_cache or self.ambient_state()
        prefix = current.prefix

        if enabled is False:
            self._send_light(bytes([prefix, _AMBIENT_POWER_SLOT, 0, 0, 0, 0xFF, 0xFF]))
            return self.ambient_state()

        if enabled is True and effect is None and rgb is None and brightness is None and speed is None:
            self._send_light(bytes([prefix, _AMBIENT_POWER_SLOT, 0, 0, 1, 0xFF, 0xFF]))
            return self.ambient_state()

        target_effect = current.effect if effect is None else int(effect)
        if target_effect not in AMBIENT_EFFECTS:
            raise ValueError("ambient effect must be 1..6")

        br = current.brightness if brightness is None else max(0, min(100, int(brightness)))
        spd = current.speed if speed is None else max(1, min(10, int(speed)))

        if target_effect in _AMBIENT_RGB_EFFECTS:
            c = current.rgb if rgb is None else (
                max(0, min(255, int(rgb[0]))),
                max(0, min(255, int(rgb[1]))),
                max(0, min(255, int(rgb[2]))),
            )
            p1, p2, p3 = c
        else:
            existing = current.slots.get(target_effect)
            if existing is not None:
                p1, p2, p3 = existing[1], existing[2], existing[3]
            else:
                p1 = 1 if target_effect == 2 else (2 if target_effect == 5 else 0)
                p2, p3 = 0, 0

        wire_speed = spd if target_effect in _AMBIENT_SPEED_EFFECTS else 0xFF
        self._send_light(bytes([prefix, target_effect, p1, p2, p3, br, wire_speed]))
        return self.ambient_state()

    def get_text(self, source: int = protocol.TEXT_SOURCE_CUSTOM) -> str:
        payload = self._request(protocol.CMD_TEXT_GET, bytes([source]))
        _, _, _, text = protocol.decode_text_state(payload)
        return text

    def capabilities(self, source: int = protocol.TEXT_SOURCE_CUSTOM) -> tuple[int, int]:
        """Return (max_chars, max_bytes) reported by the firmware for a text slot."""
        payload = self._request(protocol.CMD_TEXT_GET, bytes([source]))
        _, max_chars, max_bytes, _ = protocol.decode_text_state(payload)
        return max_chars, max_bytes

    # -------------------------------------------------------------------- write
    def set_text(self, text: str, source: int = protocol.TEXT_SOURCE_CUSTOM) -> str:
        """Write one text packet.  Text is truncated on a code-point boundary."""
        safe, used = protocol.utf8_prefix(text, protocol.MAX_TEXT_BYTES)
        raw = safe.encode("utf-8")
        self._send(protocol.CMD_TEXT_SET, bytes([source, len(raw)]) + raw)
        try:
            ack = self._await_text_ack()
        except TimeoutError as exc:
            raise RenderError("text acknowledgement timed out") from exc
        if ack is False:
            raise RenderError("device rejected the text write")
        if safe != text:
            log.debug("text truncated to %d bytes: %r -> %r", used, text, safe)
        return safe

    def _await_text_ack(self, timeout_ms: int = 3000) -> bool | None:
        import time

        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            frame = self.transport.read(min(200, timeout_ms))
            if not frame:
                continue
            verdict = protocol.parse_text_ack(frame)
            if verdict is not None:
                return verdict
        raise TimeoutError("text ack")

    def set_layout(
        self,
        *,
        align: Align | None = None,
        scroll: Scroll | None = None,
        animation: int | None = None,
        color: tuple[int, int, int] | None = None,
    ) -> None:
        """Configure text presentation.

        ``align`` + ``scroll`` drive the static/scrolling text layout; ``animation``
        selects one of the device's five lyric in/out presets (0-4) and enables the
        lyric overlay.  ``None`` leaves that part untouched.
        """
        rgb = color or self.state().rgb
        if animation is not None:
            if not 0 <= animation <= 4:
                raise ValueError("animation must be 0..4")
            payload = bytes([1, *rgb, 0, 0, 1, 0, animation])
        elif scroll is not None:
            payload = bytes([1, *rgb, 0, 2, 1, scroll.code, 0xFF])
        elif align is not None:
            payload = bytes([1, *rgb, 0, 2, 0, align.code, 0xFF])
        else:
            raise ValueError("set_layout needs one of align/scroll/animation")
        self._send(protocol.CMD_SCREEN_SET, payload)

    def disable_lyric_overlay(self, color: tuple[int, int, int] | None = None) -> None:
        rgb = color or self.state().rgb
        self._send(protocol.CMD_SCREEN_SET, bytes([1, *rgb, 0, 0, 0, 0xFF, 0xFF]))

    def set_color(self, rgb: tuple[int, int, int]) -> None:
        """Set pixel screen RGB via ``0xEF`` action 3 (full 9-byte frame).

        Verified on firmware 1.1.1: action 1 (layout) and action 2 (scene) ignore
        RGB bytes, so action 3 is the authoritative colour command.
        """
        r, g, b = (max(0, min(255, int(c))) for c in rgb)
        self._send(protocol.CMD_SCREEN_SET, bytes([3, r, g, b, 0, 0, 0xFF, 0xFF, 0xFF]))

    def show_scene(
        self,
        category: int,
        option: int = 0,
        template: int = 0xFF,
        color: tuple[int, int, int] | None = None,
    ) -> None:
        if self._lyric_overlay_active:
            try:
                self.set_text("", source=protocol.TEXT_SOURCE_LYRIC)
            except RenderError:
                pass
            self.disable_lyric_overlay(color=color)
            self._lyric_overlay_active = False
        self._active_layout = None
        if color is not None:
            self.set_color(color)
            rgb = color
        else:
            rgb = self.state().rgb
        if category == 8:
            if option not in range(4):
                raise ValueError("spectrum style must be 0..3")
            self._send(protocol.CMD_SCREEN_SET, bytes([2, *rgb, 0, 1, 8, 255, 255]))
            self._select_spectrum(rgb, option)
        else:
            self._send(protocol.CMD_SCREEN_SET, bytes([2, *rgb, 0, 1, category, option, template]))

    def _select_spectrum(self, rgb: tuple[int, int, int], option: int) -> None:
        # A160 remembers the last style. Action 2 enters the category but
        # ignores its option. Action 1 selects the style after entry.
        import time

        for _ in range(2):
            time.sleep(0.06)
            self._send(protocol.CMD_SCREEN_SET, bytes([1, *rgb, 0, 1, 8, option, 255]))
            for _ in range(6):
                time.sleep(0.08)
                state = self.state()
                if (state.mode, state.category, state.option) == (1, 8, option):
                    return
        raise RenderError(f"未能确认律动 {option + 1}，设备返回 {state.raw.hex(' ')}")

    def show_text(
        self,
        text: str,
        *,
        source: int | None = None,
        align: Align | None = Align.CENTER,
        scroll: Scroll | None = None,
        animation: int | None = None,
        color: tuple[int, int, int] | None = None,
    ) -> str:
        """Layout + text in one call (the order the firmware expects).

        When ``animation`` (0..4) is selected, the firmware's native lyric
        animations only trigger on ``TEXT_SOURCE_LYRIC`` (0x0E).  Switching into
        the lyric overlay clears custom slot 0x00 and pauses briefly so the
        firmware applies ``0xEF`` before receiving ``0xE8``; unchanged layouts
        skip redundant ``0xEF`` writes.
        """
        import time as _time

        if animation is not None:
            target = protocol.TEXT_SOURCE_LYRIC if source is None else source
            layout_key = ("anim", target, animation)
            if self._active_layout != layout_key:
                if target == protocol.TEXT_SOURCE_LYRIC and not self._lyric_overlay_active:
                    try:
                        self.set_text("", source=protocol.TEXT_SOURCE_CUSTOM)
                    except RenderError:
                        pass
                self.set_layout(animation=animation, color=color)
                self._active_layout = layout_key
                self._lyric_overlay_active = target == protocol.TEXT_SOURCE_LYRIC
                _time.sleep(0.08)
            return self.set_text(text, source=target)

        target = protocol.TEXT_SOURCE_CUSTOM if source is None else source
        layout_key = ("text", target, align, scroll)
        if self._active_layout != layout_key:
            if self._lyric_overlay_active and target == protocol.TEXT_SOURCE_CUSTOM:
                try:
                    self.set_text("", source=protocol.TEXT_SOURCE_LYRIC)
                except RenderError:
                    pass
                self.disable_lyric_overlay(color=color)
                self._lyric_overlay_active = False
                _time.sleep(0.05)
            self.set_layout(align=align, scroll=scroll, color=color)
            self._active_layout = layout_key
        return self.set_text(text, source=target)

    def clear_text(self, source: int = protocol.TEXT_SOURCE_CUSTOM) -> None:
        self.set_text("", source=source)

    # --------------------------------------------------- hardware & DSP EQ (A160)
    def _hardware_read(self, command: int, min_bytes: int = 1) -> bytes:
        try:
            raw = self._request(command, timeout_ms=600)
        except protocol.ProtocolError as exc:
            raise RenderError(f"指令 0x{command:02X} 回包校验失败") from exc
        if len(raw) < min_bytes:
            raise RenderError(f"指令 0x{command:02X} 回包过短")
        return raw

    def _try_request(self, command: int) -> bytes | None:
        # Telemetry fields are independent. A missing field must not hide the others.
        try:
            return self._hardware_read(command)
        except (OSError, RenderError):
            return None

    def get_eq(self) -> EQState:
        mode = self._hardware_read(protocol.CMD_EQ_GET)[0]
        return EQState.from_custom_bytes(self._hardware_read(protocol.CMD_CUSTOM_EQ_GET), mode)

    def _wait_eq(self, *, mode: int | None = None, gains: tuple[int, ...] | None = None) -> EQState:
        # A160 acknowledges the write before the DSP publishes the new values.
        deadline = time.monotonic() + 3.0
        while True:
            state = self.get_eq()
            if ((mode is None or state.mode == mode)
                    and (gains is None or state.gains_db == gains)):
                return state
            if time.monotonic() >= deadline:
                raise RenderError(f"EQ 回读与设置不符（模式 {state.mode}，增益 {state.gains_db}）")
            time.sleep(0.1)

    def set_eq_mode(self, mode: int) -> EQState:
        target = max(0, min(3, int(mode)))
        self._send(protocol.CMD_EQ_SET, bytes([target]))
        return self._wait_eq(mode=target)

    def set_custom_eq(self, gains_db: list[int] | tuple[int, ...]) -> EQState:
        gains = tuple(int(gain) for gain in gains_db)
        if len(gains) != 6 or any(abs(gain) > 6 for gain in gains):
            raise ValueError("EQ 需要六个 -6 到 +6 dB 的增益值")
        current = self.get_eq()
        if current.mode != 3:
            current = self.set_eq_mode(3)
        # A160 applies the edited band table via 0x46 and echoes it before
        # the persisted six-band state becomes visible through 0x43.
        payload = current.encode_custom_bands(gains)
        echo = self._request(protocol.CMD_CUSTOM_EQ_SWITCH, payload, timeout_ms=800)
        if echo != payload:
            raise RenderError("设备未确认写入六段 EQ")
        return self._wait_eq(mode=3, gains=gains)

    def reset_custom_eq(self) -> EQState:
        self._send(protocol.CMD_CUSTOM_EQ_RESET)
        return self._wait_eq(gains=(0,) * 6)

    def get_hardware_info(self) -> HardwareInfo:
        vol, max_vol = None, 16
        raw_vol = self._try_request(protocol.CMD_VOLUME_GET)
        if raw_vol and len(raw_vol) >= 2:
            max_vol, vol = int(raw_vol[0]), int(raw_vol[1])

        battery: int | None = None
        charging = False
        raw_st = self._try_request(protocol.CMD_STATUS_GET)
        if raw_st and len(raw_st) >= 5 and raw_st[3] <= 100:
            battery = int(raw_st[3])
            charging = raw_st[4] == 1
        else:
            raw_bat = self._try_request(protocol.CMD_BATTERY_GET)
            if raw_bat and raw_bat[0] <= 100:
                battery = int(raw_bat[0])

        smart_light, sl_prefix = None, 0x05
        raw_sl = self._try_request(protocol.CMD_SMART_LIGHT_GET)
        if raw_sl and len(raw_sl) >= 2:
            sl_prefix, smart_light = int(raw_sl[0]), raw_sl[1] != 0

        beep, beep_prefix, beep_slot = None, 0x0E, 0x01
        raw_beep = self._try_request(protocol.CMD_BEEP_GET)
        if raw_beep and len(raw_beep) >= 3:
            beep_prefix, beep_slot, beep = int(raw_beep[0]), int(raw_beep[1]), raw_beep[2] != 0

        shutdown_minutes = None
        raw_sd = self._try_request(protocol.CMD_SHUTDOWN_GET)
        if raw_sd and len(raw_sd) >= 2:
            shutdown_minutes = int.from_bytes(raw_sd[:2], "big")

        bt_mac = ""
        raw_mac = self._try_request(protocol.CMD_MAC_GET)
        if raw_mac and len(raw_mac) >= 6:
            bt_mac = ":".join(f"{b:02X}" for b in raw_mac[:6])

        bt_name = ""
        raw_name = self._try_request(protocol.CMD_NAME_GET)
        if raw_name:
            bt_name = raw_name.decode("utf-8", "replace").strip("\x00")

        return HardwareInfo(
            volume=vol,
            max_volume=max_vol,
            battery=battery,
            charging=charging,
            smart_light=smart_light,
            smart_light_prefix=sl_prefix,
            beep=beep,
            beep_prefix=beep_prefix,
            beep_slot=beep_slot,
            shutdown_minutes=shutdown_minutes,
            bt_mac=bt_mac,
            bt_name=bt_name,
        )

    def set_volume(self, volume: int) -> tuple[int, int]:
        target = max(0, min(16, int(volume)))
        self._send(protocol.CMD_VOLUME_SET, protocol.sign_volume(target))
        import time as _time
        _time.sleep(0.05)
        raw = self._hardware_read(protocol.CMD_VOLUME_GET, 2)
        return raw[1], raw[0]

    def set_smart_light(self, enabled: bool, *, prefix: int = 0x05) -> bool:
        self._send(protocol.CMD_SMART_LIGHT_SET, bytes([prefix & 0xFF, 1 if enabled else 0]))
        raw = self._hardware_read(protocol.CMD_SMART_LIGHT_GET, 2)
        return raw[1] != 0

    def set_beep(self, enabled: bool, *, prefix: int = 0x0E, slot: int = 0x01) -> bool:
        self._send(protocol.CMD_BEEP_SET, bytes([prefix & 0xFF, slot & 0xFF, 1 if enabled else 0]))
        raw = self._hardware_read(protocol.CMD_BEEP_GET, 3)
        return raw[2] != 0

    def set_shutdown_timer(self, minutes: int) -> int:
        mins = max(0, min(1440, int(minutes)))
        if mins == 0:
            self._send(protocol.CMD_SHUTDOWN_CANCEL, b"")
        else:
            self._send(protocol.CMD_SHUTDOWN_SET, mins.to_bytes(2, "big"))
        raw = self._hardware_read(protocol.CMD_SHUTDOWN_GET, 2)
        return int.from_bytes(raw[:2], "big")

    def power_off(self) -> None:
        self._send(protocol.CMD_POWER_OFF, b"")

    def sync_time(self, *, hour_format: str = "24h") -> None:
        """Calibrate hardware RTC clock (0x77, b26 9-byte format)."""
        from datetime import datetime

        now = datetime.now()
        hour_system = 1 if hour_format == "12h" else (2 if hour_format == "24h" else 0)
        meridiem = 0 if now.hour < 12 else 1
        payload = bytes([
            (now.year >> 8) & 0xFF,
            now.year & 0xFF,
            now.month,
            now.day,
            now.hour,
            now.minute,
            now.second,
            hour_system,
            meridiem,
        ])
        self._send(protocol.CMD_TIME_SYNC, payload)

    def set_bt_name(self, name: str) -> str:
        clean = (name or "").strip()
        if not clean:
            raise RenderError("蓝牙名称不能为空")
        encoded = clean.encode("utf-8")
        if len(encoded) > 30:
            raise RenderError("蓝牙名称不能超过 30 字节")
        self._send(protocol.CMD_NAME_SET, encoded)
        raw = self._hardware_read(protocol.CMD_NAME_GET)
        return raw.decode("utf-8", "replace").strip("\x00")

    def clear_bt_pairing(self) -> None:
        self._send(protocol.CMD_PAIRING_CLEAR, b"")

    def reset_ambient(self) -> AmbientState:
        self._send(protocol.CMD_LIGHT_RESET, b"")
        import time as _time
        _time.sleep(0.12)
        return self.ambient_state()

    # ------------------------------------------------------------------ bitmap
    def upload_bitmap(self, data: bytes, *, category: int, option: int,
                      progress=None, timeout_s: float = 20.0) -> None:
        """Upload a 256x32 bitmap/animation payload and switch to its scene.

        ``data`` is the record stream produced by :mod:`halobar.bitmap`.  The device
        requests 50-byte chunks and acknowledges each one; the final ``[0,5]`` frame
        is the "verified" signal.  A failure is never retried: the caller decides.
        """
        import time as _time

        state = self.state()
        self._send(protocol.CMD_UPLOAD, bytes([0, 0]) + len(data).to_bytes(4, "big"))
        ready = self._wait_upload(lambda payload: payload[:2] == b"\x00\x01", timeout_s)
        chunk_size = int.from_bytes(ready[2:4], "big")
        if not 1 <= chunk_size <= 53:
            raise RenderError(f"device asked for an unsupported chunk size {chunk_size}")

        index = 0
        for offset in range(0, len(data), chunk_size):
            piece = data[offset:offset + chunk_size]
            self._send(protocol.CMD_UPLOAD,
                       bytes([0, 2]) + index.to_bytes(2, "big") + piece)
            index += 1
            if offset + chunk_size < len(data):
                ack = self._wait_upload(
                    lambda payload: payload[:2] == b"\x00\x03", timeout_s,
                    skip_ready=True)
                if ack[:2] != b"\x00\x03":
                    raise RenderError(f"chunk rejected: {ack.hex(' ')}")
            if progress is not None:
                progress(min(offset + chunk_size, len(data)) / len(data))

        self._send(protocol.CMD_UPLOAD, bytes([0, 4]))
        final = self._wait_upload(lambda payload: payload[:2] == b"\x00\x05", timeout_s,
                                  skip_ready=True)
        if final[:2] != b"\x00\x05":
            raise RenderError("device did not confirm the upload")

        selection = bytes([1]) + state.raw[1:5] + bytes([1, category, option, 255])
        self._send(protocol.CMD_SCREEN_SET, selection)
        _time.sleep(0.3)
        current = self.state()
        if current.raw[5:8] != bytes([1, category, option]):
            raise RenderError(
                f"scene switch not confirmed: {current.raw.hex(' ')}")

    def _wait_upload(self, predicate, timeout_s: float, skip_ready: bool = False) -> bytes:
        import time as _time

        deadline = _time.monotonic() + timeout_s
        while _time.monotonic() < deadline:
            frame = self.transport.read(int(min(200, timeout_s * 1000)))
            if not frame:
                continue
            reply = protocol.parse_reply(frame)
            if reply is None or reply.command != protocol.CMD_UPLOAD:
                continue
            payload = reply.payload
            if skip_ready and payload[:2] == b"\x00\x01":
                continue
            if predicate(payload):
                return payload
            if payload[:2] not in (b"\x00\x03", b"\x00\x05"):
                raise RenderError(f"upload rejected: {payload.hex(' ')}")
        raise RenderError("upload timed out")

    # ----------------------------------------------------------------- snapshot
    def snapshot(self) -> DisplaySnapshot:
        state = self._request(protocol.CMD_SCREEN_GET)
        custom = self.get_text(protocol.TEXT_SOURCE_CUSTOM)
        lyric = self.get_text(protocol.TEXT_SOURCE_LYRIC)
        return DisplaySnapshot(
            state=state,
            text_custom=_encode_text_state(protocol.TEXT_SOURCE_CUSTOM, custom),
            text_lyric=_encode_text_state(protocol.TEXT_SOURCE_LYRIC, lyric),
        )

    def restore(self, snapshot: DisplaySnapshot, timeout_s: float = 2.0) -> None:
        """Replay a snapshot and verify the state read-back.

        On firmware 1.1.1 three writes are required:
        1. action 3 to restore RGB (actions 1 & 2 ignore RGB bytes);
        2. action 1 to restore music-visualiser options (bytes 9..11);
        3. action 2 to restore the scene/text mode.
        """
        self._active_layout = None
        self._lyric_overlay_active = False
        for slot in (snapshot.text_custom, snapshot.text_lyric):
            if len(slot) >= 2:
                self._send(protocol.CMD_TEXT_SET, bytes([slot[0], len(slot) - 2]) + slot[2:])
        if len(snapshot.state) >= 4:
            self.set_color((snapshot.state[1], snapshot.state[2], snapshot.state[3]))
        if len(snapshot.state) == 12:
            self._send(protocol.CMD_SCREEN_SET,
                       bytes([1]) + snapshot.state[1:4] + bytes([0, 0]) + snapshot.state[9:12])
        self._send(protocol.CMD_SCREEN_SET, bytes([2]) + snapshot.state[1:9])
        if snapshot.state[5:7] == bytes([1, 8]):
            original = ScreenState.from_bytes(snapshot.state)
            self._select_spectrum(original.rgb, original.option)

        import time

        deadline = time.monotonic() + timeout_s
        last = ""
        while time.monotonic() < deadline:
            current = self._request(protocol.CMD_SCREEN_GET)
            last = current.hex(" ")
            if current[:9] == snapshot.state[:9] and current[9:] == snapshot.state[9:]:
                return
            time.sleep(0.15)
        raise RenderError(
            f"restore not confirmed: want {snapshot.state.hex(' ')}, got {last}")


def save_snapshot(snapshot: DisplaySnapshot, path: Path) -> None:
    snapshot.save(path)


def load_snapshot(path: Path) -> DisplaySnapshot | None:
    return DisplaySnapshot.load(path)