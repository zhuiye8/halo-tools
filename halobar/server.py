"""Local web console for the halobar service.

A dependency-free ``http.server`` bound to 127.0.0.1 that exposes the service
status, live lyric timeline, candidate picker, hardware controls and pixel
editor.  Every API call requires the session token injected into the page
(or passed as ``?token=`` / ``X-Halo-Token``).
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
from collections import deque
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .service import LyricsService

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "web"

BUILTIN_SCENES = [
    {"category": 8, "option": 0, "name": "声波"},
    {"category": 0, "option": 0, "name": "时钟"},
    {"category": 1, "option": 0, "name": "游戏"},
    {"category": 2, "option": 0, "name": "工作"},
    {"category": 3, "option": 0, "name": "阅读"},
    {"category": 4, "option": 0, "name": "猫咪"},
    {"category": 5, "option": 0, "name": "小狗"},
    {"category": 6, "option": 0, "name": "梗图"},
    {"category": 7, "option": 0, "name": "赛博"},
]


class RingBufferHandler(logging.Handler):
    """Keeps the latest log records for the console."""

    def __init__(self, capacity: int = 300) -> None:
        super().__init__()
        self.records: deque[str] = deque(maxlen=capacity)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                                            datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.records.append(self.format(record))
        except Exception:  # noqa: BLE001 - logging must never raise
            pass

    def snapshot(self) -> list[str]:
        self.acquire()
        try:
            return list(self.records)
        finally:
            self.release()


class _ConsoleHTTPServer(ThreadingHTTPServer):
    """Thread-per-request server that does not keep finished threads around."""

    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True


class ConsoleServer:
    def __init__(self, service: LyricsService, port: int = 8765, token: str | None = None,
                 settings=None, environment=None, library=None) -> None:
        from .library import AssetLibrary

        self.service = service
        self.port = port
        self.token = token or secrets.token_urlsafe(16)
        self.settings = settings
        self.environment = environment
        self.library = library if library is not None else AssetLibrary()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.logs = RingBufferHandler()
        logging.getLogger("halobar").addHandler(self.logs)
        logging.getLogger("halobar").setLevel(logging.INFO)

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> str:
        handler = _make_handler(self)
        last_error = None
        for offset in range(0, 10):
            try:
                self._httpd = _ConsoleHTTPServer(("127.0.0.1", self.port + offset), handler)
                break
            except OSError as exc:  # port busy -> try the next one
                last_error = exc
                continue
        if self._httpd is None:
            raise OSError(f"cannot bind the console port: {last_error}")
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        name="halobar-console", daemon=True)
        self._thread.start()
        if self.environment is not None and hasattr(self.environment, "start"):
            self.environment.start()
        url = f"http://127.0.0.1:{self.port}/?token={self.token}"
        log.info("console listening on %s", url)
        return url

    def stop(self) -> None:
        if self.environment is not None and hasattr(self.environment, "stop"):
            self.environment.stop()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(2.0)
        logging.getLogger("halobar").removeHandler(self.logs)

    # -------------------------------------------------------------------- helpers
    def status_payload(self) -> dict:
        from . import __version__, buildinfo
        from .shortcut import autostart_enabled

        status = asdict(self.service.status())
        status["color"] = list(status.get("color") or [255, 255, 255])
        config = self.service.config
        status["settings"] = {
            "align": config.align.value,
            "animation": config.animation,
            "color": list(config.color) if config.color is not None else None,
            "color_calibration": config.color_calibration,
            "ambient_sync_color": config.ambient_sync_color,
            "auto_sync_time": config.auto_sync_time,
            "clock_format": config.clock_format,
            "desk_mode": config.desk_mode,
            "scroll_long_lines": config.scroll_long_lines,
            "line_mode": config.line_mode,
            "lyric_lang": config.lyric_lang,
            "page_units": config.page_units,
            "auto_check_updates": config.auto_check_updates,
            "update_proxy": config.update_proxy,
            "music_style": config.music_style,
            "standby_after": config.standby_after,
            "standby_scene": config.standby_scene,
            "standby_scene_option": config.standby_scene_option,
            "theme": getattr(self.settings, "theme", "system") if self.settings is not None else "system",
            "autostart": autostart_enabled(),
        }
        status["scenes"] = BUILTIN_SCENES
        status["version"] = __version__
        status["build"] = buildinfo.load()
        status["firmware"] = status.get("firmware") or "-"
        status["environment"] = (
            self.environment.get().as_dict() if self.environment is not None else None)
        return status

    def handle_command(self, payload: dict) -> tuple[int, dict]:
        action = str(payload.get("action", "")).lower()
        if action == "pause":
            self.service.pause()
        elif action == "resume":
            self.service.resume()
        elif action == "restore":
            self.service.request_restore()
        elif action == "nudge":
            try:
                seconds = float(payload.get("value", 0))
            except (TypeError, ValueError):
                return HTTPStatus.BAD_REQUEST, {"error": "value must be a number"}
            self.service.nudge(max(-30.0, min(30.0, seconds)))
        elif action == "next_line":
            self.service.nudge_to_next_line()
        elif action == "jump_line":
            try:
                index = int(payload.get("value"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return HTTPStatus.BAD_REQUEST, {"error": "value must be a line index"}
            self.service.jump_to_line(index)
        elif action == "reset_offset":
            self.service.reset_offset()
        elif action == "scene":
            try:
                category = int(payload.get("category"))  # type: ignore[arg-type]
                option = int(payload.get("option", 0))
            except (TypeError, ValueError):
                return HTTPStatus.BAD_REQUEST, {"error": "invalid scene category/option"}
            self.service.request_scene(category, option)
        elif action == "color":
            rgb = payload.get("rgb")
            if rgb is None:
                self.service.request_color(None)
            elif isinstance(rgb, list) and len(rgb) == 3:
                try:
                    self.service.request_color((int(rgb[0]), int(rgb[1]), int(rgb[2])))
                except (TypeError, ValueError):
                    return HTTPStatus.BAD_REQUEST, {"error": "rgb must be 3 integers"}
            else:
                return HTTPStatus.BAD_REQUEST, {"error": "rgb must be [R, G, B] or null"}
            if self.settings is not None:
                self.settings.apply_color(self.service.config.color)
                self.settings.save()
        else:
            return HTTPStatus.BAD_REQUEST, {"error": f"unknown action {action!r}"}
        log.info("console command: %s %s", action, payload.get("value", ""))
        return HTTPStatus.OK, {"ok": True, "status": self.status_payload()}

    def handle_settings(self, payload: dict) -> tuple[int, dict]:
        kwargs: dict[str, object] = {}
        for key in ("align", "scroll_long_lines", "line_mode", "lyric_lang",
                    "page_units", "standby_after", "standby_scene_option",
                    "color_calibration", "ambient_sync_color",
                    "auto_sync_time", "clock_format", "desk_mode"):
            if key in payload and payload[key] is not None:
                kwargs[key] = payload[key]
        if "animation" in payload:
            kwargs["animation"] = payload["animation"]
        if "music_style" in payload:
            kwargs["music_style"] = payload["music_style"]
        if "standby_scene" in payload:
            kwargs["standby_scene"] = payload["standby_scene"]
        if "color" in payload:
            kwargs["color"] = payload["color"]

        try:
            self.service.update_config(**kwargs)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

        if "autostart" in payload and payload["autostart"] is not None:
            from .shortcut import set_autostart

            try:
                set_autostart(bool(payload["autostart"]))
            except OSError as exc:
                return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"开机自启设置失败：{exc}"}

        if self.settings is not None:
            config = self.service.config
            self.settings.apply_align(config.align.value)
            self.settings.apply_animation(config.animation)
            self.settings.apply_lyric_lang(config.lyric_lang)
            self.settings.apply_color(config.color)
            self.settings.color_calibration = config.color_calibration
            self.settings.ambient_sync_color = config.ambient_sync_color
            self.settings.auto_sync_time = config.auto_sync_time
            self.settings.clock_format = config.clock_format
            self.settings.desk_mode = config.desk_mode
            self.settings.scroll_long_lines = config.scroll_long_lines
            self.settings.line_mode = config.line_mode
            self.settings.music_style = config.music_style
            self.settings.standby_after = config.standby_after
            self.settings.standby_scene = config.standby_scene
            self.settings.standby_scene_option = config.standby_scene_option
            if "theme" in payload:
                self.settings.apply_theme(payload.get("theme"))
            if payload.get("auto_check_updates") is not None:
                self.settings.auto_check_updates = bool(payload.get("auto_check_updates"))
                self.service.config.auto_check_updates = self.settings.auto_check_updates
            if payload.get("update_proxy") in ("auto", "none"):
                self.settings.update_proxy = payload["update_proxy"]
                self.service.config.update_proxy = payload["update_proxy"]
            self.settings.save()
        return HTTPStatus.OK, {"ok": True, "status": self.status_payload()}

    def handle_ambient(self, payload: dict) -> tuple[int, dict]:
        kwargs: dict[str, object] = {}
        if "enabled" in payload and payload["enabled"] is not None:
            kwargs["enabled"] = bool(payload["enabled"])
        if "effect" in payload and payload["effect"] is not None:
            try:
                kwargs["effect"] = int(payload["effect"])
            except (TypeError, ValueError):
                return HTTPStatus.BAD_REQUEST, {"error": "effect must be 1..6"}
        if "rgb" in payload and payload["rgb"] is not None:
            rgb = payload["rgb"]
            if not isinstance(rgb, list) or len(rgb) != 3:
                return HTTPStatus.BAD_REQUEST, {"error": "rgb must be [R, G, B]"}
            try:
                kwargs["rgb"] = (int(rgb[0]), int(rgb[1]), int(rgb[2]))
            except (TypeError, ValueError):
                return HTTPStatus.BAD_REQUEST, {"error": "rgb must be 3 integers"}
        if "brightness" in payload and payload["brightness"] is not None:
            try:
                kwargs["brightness"] = int(payload["brightness"])
            except (TypeError, ValueError):
                return HTTPStatus.BAD_REQUEST, {"error": "brightness must be 0..100"}
        if "speed" in payload and payload["speed"] is not None:
            try:
                kwargs["speed"] = int(payload["speed"])
            except (TypeError, ValueError):
                return HTTPStatus.BAD_REQUEST, {"error": "speed must be 1..10"}
        try:
            self.service.request_ambient(**kwargs)  # type: ignore[arg-type]
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        return HTTPStatus.OK, {"ok": True, "status": self.status_payload()}

    def handle_hardware(self, payload: dict) -> tuple[int, dict]:
        kwargs: dict[str, object] = {}
        for int_key in ("volume", "shutdown_minutes"):
            if int_key in payload and payload[int_key] is not None:
                try:
                    kwargs[int_key] = int(payload[int_key])
                except (TypeError, ValueError):
                    return HTTPStatus.BAD_REQUEST, {"error": f"{int_key} must be an integer"}
        for bool_key in ("smart_light", "beep", "sync_time", "clear_pairing", "power_off", "reset_ambient"):
            if bool_key in payload and payload[bool_key] is not None:
                if not isinstance(payload[bool_key], bool):
                    return HTTPStatus.BAD_REQUEST, {"error": f"{bool_key} must be a boolean"}
                kwargs[bool_key] = payload[bool_key]
        if "clock_format" in payload and payload["clock_format"] in ("24h", "12h"):
            kwargs["clock_format"] = payload["clock_format"]
        if "bt_name" in payload and payload["bt_name"] is not None:
            name = str(payload["bt_name"]).strip()
            if not name or len(name.encode("utf-8")) > 30:
                return HTTPStatus.BAD_REQUEST, {"error": "蓝牙名称需为 1–30 字节"}
            kwargs["bt_name"] = name
        if not kwargs:
            return HTTPStatus.BAD_REQUEST, {"error": "no hardware parameter provided"}
        try:
            self.service.request_hardware(**kwargs)
        except ConnectionError as exc:
            return HTTPStatus.CONFLICT, {"error": str(exc)}
        if "clock_format" in kwargs:
            self.service.update_config(clock_format=payload["clock_format"])
            if self.settings is not None:
                self.settings.clock_format = payload["clock_format"]
                self.settings.save()
        return HTTPStatus.OK, {"ok": True, "status": self.status_payload()}

    def handle_eq(self, payload: dict) -> tuple[int, dict]:
        mode = payload.get("mode")
        bands = payload.get("bands")
        reset = payload.get("reset", False)
        if not isinstance(reset, bool):
            return HTTPStatus.BAD_REQUEST, {"error": "reset must be a boolean"}
        if bands is not None and not isinstance(bands, list):
            return HTTPStatus.BAD_REQUEST, {"error": "bands must be a list"}
        if mode is None and bands is None and not reset:
            return HTTPStatus.BAD_REQUEST, {"error": "no EQ parameter provided"}
        try:
            self.service.request_eq(
                mode=int(mode) if mode is not None else None,
                bands=[int(x) for x in bands] if isinstance(bands, list) else None,
                reset=reset,
            )
        except ConnectionError as exc:
            return HTTPStatus.CONFLICT, {"error": str(exc)}
        except (TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        return HTTPStatus.OK, {"ok": True, "status": self.status_payload()}

    def handle_desk(self, payload: dict) -> tuple[int, dict]:
        try:
            desk = self.service.request_desk(
                mode=str(payload["mode"]) if payload.get("mode") is not None else None,
                pomodoro_action=str(payload["pomodoro_action"]) if payload.get("pomodoro_action") is not None else None,
                work_min=int(payload["work_min"]) if payload.get("work_min") is not None else None,
                break_min=int(payload["break_min"]) if payload.get("break_min") is not None else None,
            )
        except (TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        if self.settings is not None and payload.get("mode") in ("off", "sysmon", "pomodoro"):
            self.settings.desk_mode = str(payload["mode"])
            self.settings.save()
        return HTTPStatus.OK, {"ok": True, "desk": desk, "status": self.status_payload()}

    def handle_notify(self, payload: dict) -> tuple[int, dict]:
        text = str(payload.get("text") or "").strip()
        try:
            duration = float(payload.get("duration") if payload.get("duration") is not None else 10.0)
        except (TypeError, ValueError):
            duration = 10.0
        rgb_raw = payload.get("rgb")
        rgb: tuple[int, int, int] | None = None
        if isinstance(rgb_raw, list) and len(rgb_raw) == 3:
            try:
                rgb = (int(rgb_raw[0]), int(rgb_raw[1]), int(rgb_raw[2]))
            except (TypeError, ValueError):
                return HTTPStatus.BAD_REQUEST, {"error": "rgb must be 3 integers"}
        try:
            desk = self.service.push_notify(text, duration=duration, rgb=rgb)
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        return HTTPStatus.OK, {"ok": True, "desk": desk, "status": self.status_payload()}

    def handle_lyrics(self) -> tuple[int, dict]:
        return HTTPStatus.OK, self.service.lyrics_timeline()

    def handle_lyric_candidates(self) -> tuple[int, dict]:
        try:
            items = self.service.lyric_candidates()
        except Exception as exc:  # noqa: BLE001
            return HTTPStatus.BAD_GATEWAY, {"error": f"搜索候选歌词失败：{exc}"}
        return HTTPStatus.OK, {"candidates": items}

    def handle_lyric_select(self, payload: dict) -> tuple[int, dict]:
        try:
            song_id = int(payload.get("song_id"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return HTTPStatus.BAD_REQUEST, {"error": "song_id must be an integer"}
        try:
            timeline = self.service.select_lyric_candidate(song_id)
        except (ValueError, OSError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        return HTTPStatus.OK, {"ok": True, "lyrics": timeline}

    def handle_shortcut(self) -> tuple[int, dict]:
        from .shortcut import create_desktop_shortcut

        try:
            link = create_desktop_shortcut()
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}
        if self.settings is not None:
            self.settings.create_shortcut_done = True
            self.settings.save()
        return HTTPStatus.OK, {"ok": True, "path": str(link)}

    # ------------------------------------------------------------------ update
    def handle_update_check(self) -> tuple[int, dict]:
        self.service.request_update_check()
        return HTTPStatus.OK, {"ok": True}

    def handle_update_apply(self) -> tuple[int, dict]:
        self.service.request_update_apply()
        return HTTPStatus.OK, {"ok": True}

    def thread_snapshot(self) -> dict:
        """Diagnostics: how many threads exist and where they are stuck."""
        import collections
        import sys
        import traceback

        frames = sys._current_frames()
        groups: collections.Counter[str] = collections.Counter()
        for thread in threading.enumerate():
            frame = frames.get(thread.ident)
            where = f"{thread.name}: (no frame)"
            if frame is not None:
                stack = traceback.extract_stack(frame)
                if stack:
                    last = stack[-1]
                    where = f"{thread.name}: {Path(last.filename).name}:{last.lineno} {last.name}"
            groups[where] += 1
        return {
            "threads": threading.active_count(),
            "handles": _handle_count(),
            "top": groups.most_common(15),
            "media": self.service.media_diagnostics(),
        }

    # ------------------------------------------------------------------- assets
    @staticmethod
    def _decode_upload_image(payload: dict) -> tuple[bytes | None, str | None]:
        import base64
        import binascii

        encoded = payload.get("data") or ""
        if not isinstance(encoded, str) or not encoded:
            return None, "missing file data"
        if len(encoded) > 48 * 1024 * 1024:
            return None, "file too large"
        try:
            return base64.b64decode(encoded, validate=True), None
        except (binascii.Error, ValueError):
            return None, "invalid base64 data"

    @staticmethod
    def _parse_asset_options(payload: dict) -> tuple[dict | None, str | None]:
        fit = str(payload.get("fit") or "contain")
        if fit not in ("contain", "cover", "stretch"):
            return None, "fit must be contain/cover/stretch"
        try:
            options: dict[str, object] = {
                "fit": fit,
                "threshold": max(0, min(255, int(payload.get("threshold") if payload.get("threshold") is not None else 128))),
                "invert": bool(payload.get("invert")),
                "dither": bool(payload.get("dither")),
                "zoom": max(0.2, min(4.0, float(payload.get("zoom") if payload.get("zoom") is not None else 1.0))),
                "offset_x": max(-1.0, min(1.0, float(payload.get("offset_x") or 0.0))),
                "offset_y": max(-1.0, min(1.0, float(payload.get("offset_y") or 0.0))),
                "brightness": max(-100, min(100, int(payload.get("brightness") or 0))),
                "contrast": max(0.2, min(3.0, float(payload.get("contrast") if payload.get("contrast") is not None else 1.0))),
            }
        except (TypeError, ValueError):
            return None, "invalid image processing options"
        return options, None

    @staticmethod
    def _encode_frame_previews(asset) -> list[dict]:
        import base64

        from . import bitmap

        out = []
        for idx, (frame, delay) in enumerate(zip(asset.frames, asset.delays)):
            png = bitmap.preview_png(frame, scale=2)
            out.append({
                "index": idx,
                "delay": int(delay),
                "preview": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
            })
        return out

    def _submit_encoded_asset(self, *, stream: bytes, category: int, option: int,
                              name: str, frames: int, as_standby: bool,
                              pause_after: bool) -> None:
        import time as _time

        from .service import UploadJob

        job = UploadJob(
            data=stream,
            category=category,
            option=option,
            name=name,
            frames=frames,
            as_standby=as_standby,
            pause_after=pause_after,
        )
        self.service.submit_upload(job)
        if self.settings is not None:
            self.settings.last_asset = {
                "name": name,
                "frames": frames,
                "category": category,
                "option": option,
                "time": _time.time(),
            }
            if job.as_standby:
                self.settings.standby_scene = category
                self.settings.standby_scene_option = option
            self.settings.save()

    def handle_asset_inspect(self, payload: dict) -> tuple[int, dict]:
        from . import bitmap

        raw, err = self._decode_upload_image(payload)
        if err or raw is None:
            return HTTPStatus.BAD_REQUEST, {"error": err or "missing file data"}
        options, opt_err = self._parse_asset_options(payload)
        if opt_err or options is None:
            return HTTPStatus.BAD_REQUEST, {"error": opt_err or "invalid options"}
        name = str(payload.get("filename") or "asset")
        try:
            asset = bitmap.load(raw, name, auto_sample=True)
            processed = bitmap.apply_options(asset, **options)
        except (bitmap.AssetError, RuntimeError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        return HTTPStatus.OK, {
            "ok": True,
            "name": name,
            "source_frames": asset.source_frames,
            "sampled": asset.sampled,
            "animated": processed.animated,
            "frames": self._encode_frame_previews(processed),
        }

    def handle_asset_upload(self, payload: dict) -> tuple[int, dict]:
        import base64

        from . import bitmap

        raw, err = self._decode_upload_image(payload)
        if err or raw is None:
            return HTTPStatus.BAD_REQUEST, {"error": err or "missing file data"}
        options, opt_err = self._parse_asset_options(payload)
        if opt_err or options is None:
            return HTTPStatus.BAD_REQUEST, {"error": opt_err or "invalid options"}

        name = str(payload.get("filename") or "asset")
        selected = payload.get("selected_indices")
        if selected is not None and not isinstance(selected, list):
            return HTTPStatus.BAD_REQUEST, {"error": "selected_indices must be a list"}
        delays_override = payload.get("delays")
        if delays_override is not None and not isinstance(delays_override, list):
            return HTTPStatus.BAD_REQUEST, {"error": "delays must be a list"}
        try:
            speed = float(payload.get("speed") if payload.get("speed") is not None else 1.0)
        except (TypeError, ValueError):
            speed = 1.0

        try:
            asset = bitmap.load(raw, name, auto_sample=True)
            processed = bitmap.apply_options(
                asset,
                selected_indices=[int(i) for i in selected] if selected is not None else None,
                delays_override=[int(d) for d in delays_override] if delays_override is not None else None,
                speed=speed,
                **options,
            )
            stream = bitmap.encode(processed)
        except (bitmap.AssetError, RuntimeError, TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

        upload_to_device = bool(payload.get("upload_to_device", True))
        save_to_library = bool(payload.get("save_to_library", True))
        if upload_to_device:
            self._submit_encoded_asset(
                stream=stream,
                category=processed.category,
                option=processed.option,
                name=name,
                frames=len(processed.frames),
                as_standby=bool(payload.get("as_standby", True)),
                pause_after=bool(payload.get("pause_after", False)),
            )
        saved_item = None
        if save_to_library and self.library is not None:
            saved_item = self.library.save_asset(processed, stream, name=name, kind="image")

        preview = bitmap.preview_png(processed.frames[0])
        return HTTPStatus.OK, {
            "ok": True,
            "frames": len(processed.frames),
            "source_frames": processed.source_frames,
            "sampled": processed.sampled,
            "delays": list(processed.delays),
            "animated": processed.animated,
            "bytes": len(stream),
            "category": processed.category,
            "option": processed.option,
            "uploaded": upload_to_device,
            "library_item": saved_item,
            "preview": "data:image/png;base64," + base64.b64encode(preview).decode(),
        }

    def handle_asset_display(self, payload: dict) -> tuple[int, dict]:
        try:
            category = int(payload.get("category"))  # type: ignore[arg-type]
            option = int(payload.get("option"))      # type: ignore[arg-type]
        except (TypeError, ValueError):
            status = self.service.status()
            if not status.asset_category:
                return HTTPStatus.BAD_REQUEST, {"error": "还没有上传过素材"}
            category, option = status.asset_category, status.asset_option
        self.service.request_scene(category, option)
        return HTTPStatus.OK, {"ok": True}

    # --------------------------------------------------------------- billboard
    @staticmethod
    def _render_billboard(payload: dict):
        from . import billboard

        return billboard.render(
            str(payload.get("text") or ""),
            subtext=str(payload.get("subtext") or ""),
            font_style=str(payload.get("font_style") or "bold"),
            font_size=int(payload.get("font_size") if payload.get("font_size") is not None else 22),
            bold_stroke=int(payload.get("bold_stroke") or 0),
            tracking=int(payload.get("tracking") or 0),
            align=str(payload.get("align") or "center"),
            border=str(payload.get("border") or "none"),
            invert=bool(payload.get("invert")),
            motion=str(payload.get("motion") or "static"),
            delay_ms=int(payload.get("delay_ms") if payload.get("delay_ms") is not None else 320),
        )

    def handle_billboard_render(self, payload: dict) -> tuple[int, dict]:
        from . import bitmap

        try:
            asset = self._render_billboard(payload)
        except (bitmap.AssetError, RuntimeError, TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        return HTTPStatus.OK, {
            "ok": True,
            "name": asset.name,
            "animated": asset.animated,
            "category": asset.category,
            "option": asset.option,
            "frames": self._encode_frame_previews(asset),
        }

    def handle_billboard_upload(self, payload: dict) -> tuple[int, dict]:
        from . import bitmap

        try:
            asset = self._render_billboard(payload)
            stream = bitmap.encode(asset)
        except (bitmap.AssetError, RuntimeError, TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

        name = str(payload.get("name") or asset.name).strip() or asset.name
        upload_to_device = bool(payload.get("upload_to_device", True))
        save_to_library = bool(payload.get("save_to_library", True))
        if upload_to_device:
            self._submit_encoded_asset(
                stream=stream,
                category=asset.category,
                option=asset.option,
                name=name,
                frames=len(asset.frames),
                as_standby=bool(payload.get("as_standby", True)),
                pause_after=bool(payload.get("pause_after", False)),
            )
        saved_item = None
        if save_to_library and self.library is not None:
            saved_item = self.library.save_asset(asset, stream, name=name, kind="billboard")
        return HTTPStatus.OK, {
            "ok": True,
            "name": name,
            "frames": len(asset.frames),
            "animated": asset.animated,
            "bytes": len(stream),
            "category": asset.category,
            "option": asset.option,
            "uploaded": upload_to_device,
            "library_item": saved_item,
        }

    # ----------------------------------------------------------------- library
    def handle_library_list(self) -> tuple[int, dict]:
        from .library import builtin_presets

        items = self.library.list_items() if self.library is not None else []
        return HTTPStatus.OK, {"items": items, "presets": builtin_presets()}

    def handle_library_push(self, payload: dict) -> tuple[int, dict]:
        item_id = str(payload.get("id") or "").strip()
        if not item_id or self.library is None:
            return HTTPStatus.BAD_REQUEST, {"error": "missing asset id"}
        try:
            item, stream = self.library.load_payload(item_id)
        except KeyError as exc:
            return HTTPStatus.NOT_FOUND, {"error": str(exc)}
        self._submit_encoded_asset(
            stream=stream,
            category=item.category,
            option=item.option,
            name=item.name,
            frames=item.frames,
            as_standby=bool(payload.get("as_standby", True)),
            pause_after=bool(payload.get("pause_after", False)),
        )
        return HTTPStatus.OK, {
            "ok": True,
            "name": item.name,
            "frames": item.frames,
            "category": item.category,
            "option": item.option,
        }

    def handle_library_preset(self, payload: dict) -> tuple[int, dict]:
        from . import bitmap
        from .library import build_preset

        preset_id = str(payload.get("preset_id") or "").strip()
        if not preset_id:
            return HTTPStatus.BAD_REQUEST, {"error": "missing preset_id"}
        try:
            asset = build_preset(preset_id)
            stream = bitmap.encode(asset)
        except (KeyError, bitmap.AssetError, RuntimeError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

        if bool(payload.get("preview_only", False)):
            return HTTPStatus.OK, {
                "ok": True,
                "name": asset.name,
                "animated": asset.animated,
                "frames": self._encode_frame_previews(asset),
            }

        upload_to_device = bool(payload.get("upload_to_device", True))
        save_to_library = bool(payload.get("save_to_library", True))
        if upload_to_device:
            self._submit_encoded_asset(
                stream=stream,
                category=asset.category,
                option=asset.option,
                name=asset.name,
                frames=len(asset.frames),
                as_standby=bool(payload.get("as_standby", True)),
                pause_after=bool(payload.get("pause_after", False)),
            )
        saved_item = None
        if save_to_library and self.library is not None:
            saved_item = self.library.save_asset(asset, stream, name=asset.name, kind="preset")
        return HTTPStatus.OK, {
            "ok": True,
            "name": asset.name,
            "frames": len(asset.frames),
            "animated": asset.animated,
            "category": asset.category,
            "option": asset.option,
            "library_item": saved_item,
        }

    def handle_library_rename(self, payload: dict) -> tuple[int, dict]:
        item_id = str(payload.get("id") or "").strip()
        new_name = str(payload.get("name") or "")
        if not item_id or self.library is None:
            return HTTPStatus.BAD_REQUEST, {"error": "missing asset id"}
        try:
            item = self.library.rename(item_id, new_name)
        except KeyError as exc:
            return HTTPStatus.NOT_FOUND, {"error": str(exc)}
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        return HTTPStatus.OK, {"ok": True, "item": item}

    def handle_library_delete(self, payload: dict) -> tuple[int, dict]:
        item_id = str(payload.get("id") or "").strip()
        if not item_id or self.library is None:
            return HTTPStatus.BAD_REQUEST, {"error": "missing asset id"}
        removed = self.library.delete(item_id)
        if not removed:
            return HTTPStatus.NOT_FOUND, {"error": "素材不存在"}
        return HTTPStatus.OK, {"ok": True}


_DEFAULT_MAX_BODY = 64 * 1024
_UPLOAD_MAX_BODY = 50 * 1024 * 1024

_STATIC_FILES = {
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}


def _init_handle_counter():
    try:
        import ctypes
        import ctypes.wintypes as wt

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wt.HANDLE
        kernel32.GetProcessHandleCount.restype = wt.BOOL
        kernel32.GetProcessHandleCount.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
        return kernel32, wt.DWORD
    except Exception:  # noqa: BLE001 - non-Windows
        return None, None


_WIN_KERNEL32, _WIN_DWORD = _init_handle_counter()


def _handle_count() -> int:
    """Current handle count of this process (Windows only, best effort)."""
    if _WIN_KERNEL32 is None or _WIN_DWORD is None:
        return 0
    try:
        import ctypes

        count = _WIN_DWORD(0)
        if _WIN_KERNEL32.GetProcessHandleCount(
            _WIN_KERNEL32.GetCurrentProcess(), ctypes.byref(count)
        ):
            return int(count.value)
    except Exception:  # noqa: BLE001 - diagnostics only
        pass
    return 0


class _PayloadTooLarge(ValueError):
    pass


def _make_handler(server: ConsoleServer):
    class Handler(BaseHTTPRequestHandler):
        server_version = "halobar-console/0.2"
        protocol_version = "HTTP/1.0"
        timeout = 15          # socketserver applies this to each connection

        def log_message(self, fmt: str, *args: object) -> None:  # noqa: A003
            log.debug("http %s", fmt % args)

        # ------------------------------------------------------------- utilities
        def _authorised(self) -> bool:
            query = parse_qs(urlparse(self.path).query)
            token = (query.get("token") or [None])[0] or self.headers.get("X-Halo-Token")
            return token == server.token

        def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8")

        def _body(self, max_bytes: int = _DEFAULT_MAX_BODY) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return {}
            if length <= 0:
                return {}
            if length > max_bytes:
                raise _PayloadTooLarge(f"request body exceeds {max_bytes} bytes")
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return {}
            return data if isinstance(data, dict) else {}

        # ------------------------------------------------------------------- GET
        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                self._serve_page()
                return
            if path in _STATIC_FILES:
                filename, mime = _STATIC_FILES[path]
                target = STATIC_DIR / filename
                if not target.exists():
                    self._json(HTTPStatus.NOT_FOUND, {"error": "asset missing"})
                    return
                self._send_bytes(HTTPStatus.OK, target.read_bytes(), mime)
                return
            if not self._authorised():
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "token required"})
                return
            if path == "/api/status":
                self._json(HTTPStatus.OK, server.status_payload())
            elif path == "/api/lyrics":
                status, data = server.handle_lyrics()
                self._json(status, data)
            elif path == "/api/lyrics/candidates":
                status, data = server.handle_lyric_candidates()
                self._json(status, data)
            elif path == "/api/logs":
                self._json(HTTPStatus.OK, {"lines": server.logs.snapshot()})
            elif path == "/api/library":
                status, data = server.handle_library_list()
                self._json(status, data)
            elif path == "/api/debug/threads":
                self._json(HTTPStatus.OK, server.thread_snapshot())
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        # ------------------------------------------------------------------ POST
        def do_POST(self) -> None:  # noqa: N802
            if not self._authorised():
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "token required"})
                return
            path = urlparse(self.path).path
            max_bytes = _UPLOAD_MAX_BODY if path in ("/api/asset/upload", "/api/asset/inspect") else _DEFAULT_MAX_BODY
            try:
                payload = self._body(max_bytes=max_bytes)
            except _PayloadTooLarge as exc:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": str(exc)})
                return
            if path == "/api/command":
                status, data = server.handle_command(payload)
            elif path == "/api/settings":
                status, data = server.handle_settings(payload)
            elif path == "/api/ambient":
                status, data = server.handle_ambient(payload)
            elif path == "/api/hardware":
                status, data = server.handle_hardware(payload)
            elif path == "/api/eq":
                status, data = server.handle_eq(payload)
            elif path == "/api/desk":
                status, data = server.handle_desk(payload)
            elif path == "/api/notify":
                status, data = server.handle_notify(payload)
            elif path == "/api/lyrics/select":
                status, data = server.handle_lyric_select(payload)
            elif path == "/api/asset/inspect":
                status, data = server.handle_asset_inspect(payload)
            elif path == "/api/asset/upload":
                status, data = server.handle_asset_upload(payload)
            elif path == "/api/asset/display":
                status, data = server.handle_asset_display(payload)
            elif path == "/api/billboard/render":
                status, data = server.handle_billboard_render(payload)
            elif path == "/api/billboard/upload":
                status, data = server.handle_billboard_upload(payload)
            elif path == "/api/library/push":
                status, data = server.handle_library_push(payload)
            elif path == "/api/library/preset":
                status, data = server.handle_library_preset(payload)
            elif path == "/api/library/rename":
                status, data = server.handle_library_rename(payload)
            elif path == "/api/library/delete":
                status, data = server.handle_library_delete(payload)
            elif path == "/api/shortcut":
                status, data = server.handle_shortcut()
            elif path == "/api/update/check":
                status, data = server.handle_update_check()
            elif path == "/api/update/apply":
                status, data = server.handle_update_apply()
            else:
                status, data = HTTPStatus.NOT_FOUND, {"error": "not found"}
            self._json(status, data)

        # ------------------------------------------------------------------ page
        def _serve_page(self) -> None:
            page = STATIC_DIR / "index.html"
            if not page.exists():
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "console assets missing"})
                return
            html = page.read_text(encoding="utf-8").replace("__HALO_TOKEN__", server.token)
            self._send_bytes(HTTPStatus.OK, html.encode("utf-8"), "text/html; charset=utf-8")

    return Handler
