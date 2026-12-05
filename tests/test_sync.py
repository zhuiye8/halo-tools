"""Segmentation, clock and engine tests using a fake screen."""

from __future__ import annotations

from halobar.device import protocol
from halobar.device.screen import Align
from halobar.lyrics import Lyrics, LyricLine
from halobar.media import Playback
from halobar.sync import (
    EngineConfig,
    LyricsEngine,
    ProgressClock,
    segment_index,
    segment_text,
)


def test_segment_text_respects_byte_limit():
    text = "一二三四五六七八九十一二三四五六七八"  # 18 chars, 54 bytes
    chunks = segment_text(text)
    assert all(len(chunk.encode("utf-8")) <= protocol.MAX_TEXT_BYTES for chunk in chunks)
    assert "".join(chunks) == text
    assert [len(chunk) for chunk in chunks] == [16, 2]


def test_segment_text_keeps_latin_lines_whole():
    # 40 ASCII chars fit in 48 bytes and must not be sliced mid-word.
    line = "And all the things that I read there"
    assert segment_text(line) == [line]
    assert segment_text("abcdefghij") == ["abcdefghij"]


def test_segment_index_distributes_over_line():
    line = LyricLine(10.0, "x" * 40, 14.0)
    assert segment_index(line, 10.1, 3) == 0
    assert segment_index(line, 12.0, 3) == 1
    assert segment_index(line, 13.9, 3) == 2
    assert segment_index(line, 10.0, 1) == 0


def test_clock_prefers_player_timeline():
    clock = ProgressClock()
    playing = Playback(title="t", artist="a", playing=True, position=30.0, duration=200.0)
    # Starting mid-song immediately aligns to the reported position instead of 0.0.
    assert abs(clock.update(playing) - 30.0) < 0.05
    assert abs(clock.update(playing) - 30.0) < 0.05


def test_clock_interpolates_cached_snapshot_between_polls():
    clock = ProgressClock()
    snapshot = Playback(title="t", artist="a", playing=True, position=10.0, duration=200.0)
    assert abs(clock.update(snapshot) - 10.0) < 0.05

    # Simulate three 100ms render ticks reusing the same cached snapshot.
    for expected in (10.1, 10.2, 10.3):
        clock._last_tick -= 0.1
        pos = clock.update(snapshot)
        assert abs(pos - expected) < 0.03

    # Pausing freezes interpolation even if time passes on the cached snapshot.
    paused = Playback(title="t", artist="a", playing=False, position=10.3, duration=200.0)
    frozen = clock.update(paused)
    clock._last_tick -= 1.0
    assert clock.update(paused) == frozen


def test_clock_accumulates_without_timeline():
    clock = ProgressClock()
    first = Playback(title="t", artist="a", playing=True, position=None)
    clock.update(first)
    clock._last_tick -= 5.0  # pretend five seconds passed
    assert abs(clock.update(first) - 5.0) < 0.05


def test_clock_freezes_while_paused():
    clock = ProgressClock()
    playing = Playback(title="t", artist="a", playing=True, position=None)
    clock.update(playing)
    clock._last_tick -= 2.0
    clock.update(playing)
    paused = Playback(title="t", artist="a", playing=False, position=None)
    before = clock.update(paused)
    clock._last_tick -= 3.0
    assert clock.update(paused) == before


class FakeScreen:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.scenes: list[int] = []

    def show_text(self, text: str, **kwargs: object) -> str:
        self.texts.append(text)
        return text

    def show_scene(self, category: int, option: int = 0, template: int = 0xFF) -> None:
        self.scenes.append(category)

    def snapshot(self) -> object:
        return "snapshot"

    def restore(self, snapshot: object) -> None:
        self.restored = snapshot


class RecordingScreen(FakeScreen):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict] = []

    def show_text(self, text: str, **kwargs: object) -> str:
        self.calls.append({"text": text, **kwargs})
        return super().show_text(text, **kwargs)


def test_long_line_is_paged_by_default():
    screen = RecordingScreen()
    engine = LyricsEngine(screen, EngineConfig())  # page mode, page_units=32
    long_line = "这是一句特别特别长的歌词用来测试分页效果"  # 20 CJK == 40 units / 60 bytes
    engine.set_lyrics(Lyrics([LyricLine(0.0, "短句", 1.0),
                              LyricLine(1.0, long_line, 5.0)]))

    engine.tick(Playback(title="t", artist="a", playing=True, position=0.5))
    assert screen.calls[-1]["scroll"] is None

    # 20 CJK chars -> two pages (16 + 4), shown as static text, not a marquee.
    engine.tick(Playback(title="t", artist="a", playing=True, position=1.5))
    first_page = screen.calls[-1]["text"]
    assert screen.calls[-1]["scroll"] is None
    assert first_page == long_line[:16]
    assert screen.calls[-1]["animation"] == 2  # fade between pages

    engine.tick(Playback(title="t", artist="a", playing=True, position=4.5))
    assert screen.calls[-1]["text"] == long_line[16:]


def test_scroll_mode_prepends_lead_spaces():
    screen = RecordingScreen()
    engine = LyricsEngine(screen, EngineConfig(line_mode="scroll", scroll_lead_spaces=2))
    medium = "一二三四五六七八九十一二三"  # 13 CJK == 39 bytes, fits one packet
    engine.set_lyrics(Lyrics([LyricLine(1.0, medium, 5.0)]))
    engine.tick(Playback(title="t", artist="a", playing=True, position=2.0))  # registers the track
    engine.tick(Playback(title="t", artist="a", playing=True, position=2.0))
    assert screen.calls[-1]["scroll"] is not None
    assert screen.calls[-1]["text"] == "  " + medium


def test_first_page_mode_never_switches():
    screen = RecordingScreen()
    engine = LyricsEngine(screen, EngineConfig(line_mode="first"))
    long_line = "这是一句特别特别长的歌词用来测试分页效果"
    engine.set_lyrics(Lyrics([LyricLine(0.0, long_line, 5.0)]))
    engine.tick(Playback(title="t", artist="a", playing=True, position=0.5))
    first = screen.calls[-1]["text"]
    engine.tick(Playback(title="t", artist="a", playing=True, position=4.5))
    assert screen.calls[-1]["text"] == first
    assert first == long_line[:16]


def playing(pos, title="测试"):
    return Playback(title=title, artist="歌手", playing=True, position=pos)


def test_music_stays_until_next_line_and_pause_restores_separate_scene():
    screen = RecordingScreen()
    scenes = []
    screen.show_scene = lambda category, option=0: scenes.append((category, option))
    engine = LyricsEngine(screen, EngineConfig(standby_after=0, standby_scene=6,
                                              standby_scene_option=52, music_style=3))
    engine.set_lyrics(Lyrics([LyricLine(20, "第一句", 23), LyricLine(40, "第二句", 43)]))
    for pos in (0, 4, 12, 18, 20, 26, 35, 39, 40, 45):
        engine.tick(playing(pos))
    assert screen.texts == ["测试 · 歌手", "第一句", "第二句"]
    assert scenes == [(8, 3)] * 3
    engine.tick(Playback(title="测试", artist="歌手", position=46, playing=False))
    assert scenes[-1] == (6, 52)
    engine.tick(playing(21))
    assert screen.texts[-1] == "第一句"
    engine.tick(playing(28))
    assert scenes[-1] == (8, 3)


def test_missing_instrumental_and_title_only_never_clear():
    screen = FakeScreen()
    engine = LyricsEngine(screen)
    engine.set_lyrics(Lyrics(source="loading"))
    engine.tick(playing(51))
    assert engine.display_mode == "title"
    engine.set_lyrics(Lyrics(source="netease-miss"))
    engine.tick(playing(52))
    assert screen.scenes == [8]
    engine.set_lyrics(Lyrics([LyricLine(4, "纯音乐，请欣赏")]))
    engine.tick(playing(5, "纯音乐曲目"))
    assert engine.display_mode == "music"
    engine.config.music_style = None
    engine.tick(playing(7, "纯音乐曲目"))
    assert screen.texts[-1].startswith("纯音乐曲目")
    assert all(screen.texts)


def test_failed_spectrum_shows_title_once():
    from halobar.device.screen import RenderError

    class Unsupported(FakeScreen):
        def show_scene(self, category, option=0):
            self.scenes.append(category)
            raise RenderError("unconfirmed")

    screen = Unsupported()
    engine = LyricsEngine(screen)
    for pos in (8, 12, 17):
        engine.tick(playing(pos))
    assert screen.scenes == [8]
    assert screen.texts == ["测试 · 歌手"]


def test_fresh_clock_advances_before_correction_and_tracks_seek(monkeypatch):
    from types import SimpleNamespace
    now = 1000.0
    monkeypatch.setattr("halobar.sync.time", SimpleNamespace(monotonic=lambda: now))
    clock = ProgressClock(offset=0.25)
    for i in range(600):
        now = 1000 + i / 10
        if i % 4 == 0:
            p = Playback(title="test", playing=True, position=i / 10, observed_at=now)
        assert abs(clock.update(p) - (i / 10 + 0.25)) < 0.001
    assert clock.update(Playback(title="test", playing=True, position=17, observed_at=now)) == 17.25
    assert clock.update(Playback(title="test", playing=False, position=17.1, observed_at=now)) == 17.35
    now += 30
    assert clock.update(Playback(title="test", playing=True, position=17.1, observed_at=now)) == 17.35


def test_engine_writes_changing_lines_and_standby():
    screen = FakeScreen()
    engine = LyricsEngine(screen, EngineConfig(standby_after=0.0, standby_scene=8))
    engine.set_lyrics(Lyrics([
        LyricLine(0.0, "第一句", 2.0),
        LyricLine(2.0, "第二句", 4.0),
    ]))
    engine.tick(Playback(title="t", artist="a", playing=True, position=None))
    engine.clock._last_tick -= 2.1
    engine.tick(Playback(title="t", artist="a", playing=True, position=None))
    assert screen.texts[:2] == ["第一句", "第二句"]

    engine.tick(Playback(title="t", artist="a", playing=False, position=None))
    engine.clock._last_tick -= 0.1
    engine.tick(Playback(title="t", artist="a", playing=False, position=None))
    assert screen.scenes == [8]


def test_lyric_lang_translation_and_bilingual():
    screen = RecordingScreen()
    lyrics = Lyrics([LyricLine(0.0, "Hello world", 4.0, "你好世界")])

    # translation mode
    engine = LyricsEngine(screen, EngineConfig(lyric_lang="translation"))
    engine.set_lyrics(lyrics)
    engine.tick(Playback(title="t", artist="a", playing=True, position=1.0))
    assert screen.calls[-1]["text"] == "你好世界"

    # bilingual mode: first half original, second half translation with fade
    screen2 = RecordingScreen()
    engine2 = LyricsEngine(screen2, EngineConfig(lyric_lang="bilingual"))
    engine2.set_lyrics(lyrics)
    engine2.tick(Playback(title="t", artist="a", playing=True, position=0.5))
    assert screen2.calls[-1]["text"] == "Hello world"
    engine2.tick(Playback(title="t", artist="a", playing=True, position=2.8))
    assert screen2.calls[-1]["text"] == "你好世界"
    assert screen2.calls[-1]["animation"] == 2


def test_engine_forwards_color_to_screen():
    screen = RecordingScreen()
    engine = LyricsEngine(screen, EngineConfig(color=(130, 105, 255)))
    engine.set_lyrics(Lyrics([LyricLine(0.0, "测试", 4.0)]))
    engine.tick(Playback(title="t", artist="a", playing=True, position=0.5))
    assert screen.calls[-1]["color"] == (130, 105, 255)