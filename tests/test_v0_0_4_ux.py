"""
Тесты этапа v0.0.4 (Этап 3): прогресс-бар загрузки + --no-progress,
умный backoff на 429 (Retry-After / экспоненциальный), управление дисковым
кэшем обложек + --clear-cache, срезы списка --limit / --reverse.

Всё офлайн: сеть и subprocess заблокированы conftest.py, time.sleep —
записывается вместо реальной паузы.
"""

import io
import re
import sys
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yandex_music.exceptions
from factories import (
    FakeClient,
    FakeRequest,
    fake_ffmpeg_binary,
    make_album,
    make_config,
    make_file_info,
    make_track,
    mp3_bytes,
)
from yandex_music import Album

from ymd.api.client import ConfiguredRequest, RateLimitError, _parse_retry_after
from ymd.cli.main import EXIT_SUCCESS, _handle_resolved_source, main
from ymd.cli.parser import parse_args
from ymd.config import AppConfig
from ymd.core.converter import AudioConverter
from ymd.core.downloader import DownloadStats, TrackDownloader
from ymd.filesystem.paths import SourceType
from ymd.metadata.covers import (
    CoverData,
    CoverDownloader,
    clear_cover_cache,
    prune_disk_cache,
)
from ymd.metadata.lyrics import LyricsDownloader

# --------------------------------------------------------------------------- #
#  Фикстуры (офлайн-заглушки, как в test_v0_0_4_sync.py)
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def clean_token_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Токен из окружения не должен влиять на разбор аргументов."""
    monkeypatch.delenv("YANDEX_MUSIC_TOKEN", raising=False)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """time.sleep пишется в список вместо реальной паузы."""
    recorded: list[float] = []

    def _record(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr("ymd.api.client.time.sleep", _record)
    return recorded


@pytest.fixture
def dl_client() -> FakeClient:
    """Клиент с tracks_file_info (тело аудио — синтетический MP3)."""
    client = FakeClient(request=FakeRequest(handler=mp3_bytes()))
    client.responses["tracks_file_info"] = lambda track_id, **kw: make_file_info(
        track_id=str(track_id), client=client
    )
    return client


def make_dl(client: FakeClient, out_dir: Path, cache_dir: Path, **overrides: Any):
    """TrackDownloader с внедрёнными заглушками (плоский шаблон пути)."""
    overrides.setdefault("path_pattern", "{artists} - {title}")
    config: AppConfig = make_config(output_dir=str(out_dir), **overrides)
    return TrackDownloader(
        client,
        config,
        cover_downloader=CoverDownloader(client, cache_dir=cache_dir),
        lyrics_downloader=LyricsDownloader(client),
        converter=AudioConverter(ffmpeg_path=fake_ffmpeg_binary(out_dir.parent / "bin")),
    )


class TtyStdout(io.StringIO):
    """stdout-заглушка, ведущая себя как терминал."""

    def isatty(self) -> bool:
        return True


def use_tty_stdout(monkeypatch: pytest.MonkeyPatch) -> TtyStdout:
    """Подменяет sys.stdout на «терминал» и возвращает буфер вывода.

    Вызывается из тела теста (не фикстурой): pytest подменяет sys.stdout
    обратно после фазы setup фикстур, поэтому патчить нужно внутри теста.
    """
    buf = TtyStdout()
    monkeypatch.setattr(sys, "stdout", buf)
    return buf


# --------------------------------------------------------------------------- #
#  1. Прогресс-бар: stream_to (уровень client.py)
# --------------------------------------------------------------------------- #


class ApiResp:
    """Ответ requests-совместимый: код, тело, заголовки, порции для стрима."""

    def __init__(
        self,
        status: int,
        content: bytes = b"{}",
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
    ) -> None:
        self.status_code = status
        self.content = content
        self.headers = headers or {}
        self._chunks = chunks if chunks is not None else [content]

    def iter_content(self, chunk_size: int = 1024) -> Any:
        yield from self._chunks

    def close(self) -> None:
        pass


class FakeSession:
    """Session-заглушка: отдаёт ответы по порядку, последний повторяется."""

    def __init__(self, answers: list[ApiResp]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple] = []

    def request(self, *args: Any, **kwargs: Any) -> ApiResp:
        self.calls.append((args, kwargs))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def make_configured(**kwargs: Any) -> Any:
    # Any: в тестах подменяем session заглушкой — строгая типизация requests не нужна
    kwargs.setdefault("timeout", 1)
    kwargs.setdefault("tries", 5)
    kwargs.setdefault("retry_delay", 0)
    return ConfiguredRequest(**kwargs)


def test_parse_retry_after_forms() -> None:
    assert _parse_retry_after(None) is None
    assert _parse_retry_after("") is None
    assert _parse_retry_after("30") == 30.0
    assert _parse_retry_after("0") == 0.0
    assert _parse_retry_after("-5") == 0.0  # отрицательное → 0
    assert _parse_retry_after("мусор") is None
    # HTTP-дата: через минуту → 55..60 секунд
    moment = datetime.now(timezone.utc) + timedelta(seconds=60)
    value = _parse_retry_after(format_datetime(moment, usegmt=True))
    assert value is not None and 55 <= value <= 60.1


def test_stream_to_progress_with_content_length(tmp_path: Path) -> None:
    session = FakeSession(
        [ApiResp(200, headers={"Content-Length": "7"}, chunks=[b"aaa", b"bbb", b"c"])]
    )
    request = make_configured()
    request.session = session
    events: list[tuple[int, int | None]] = []

    with open(tmp_path / "t.mp3", "wb") as handle:
        written = request.stream_to(
            "https://cdn.example.com/a.mp3", handle, on_progress=lambda n, t: events.append((n, t))
        )

    assert written == 7
    assert events == [(3, 7), (6, 7), (7, 7), (7, 7)]  # по порции + финальное


def test_stream_to_progress_without_content_length(tmp_path: Path) -> None:
    session = FakeSession([ApiResp(200, chunks=[b"aaa", b"bbb"])])
    request = make_configured()
    request.session = session
    events: list[tuple[int, int | None]] = []

    with open(tmp_path / "t.mp3", "wb") as handle:
        request.stream_to(
            "https://cdn.example.com/a.mp3", handle, on_progress=lambda n, t: events.append((n, t))
        )

    assert events == [(3, None), (6, None), (6, None)]


def test_stream_to_invalid_content_length_is_none(tmp_path: Path) -> None:
    session = FakeSession([ApiResp(200, headers={"Content-Length": "abc"}, chunks=[b"x"])])
    request = make_configured()
    request.session = session
    events: list[tuple[int, int | None]] = []

    with open(tmp_path / "t.mp3", "wb") as handle:
        request.stream_to(
            "https://cdn.example.com/a.mp3", handle, on_progress=lambda n, t: events.append((n, t))
        )

    assert events == [(1, None), (1, None)]


# --------------------------------------------------------------------------- #
#  2. Прогресс-бар: загрузчик (уровень downloader.py)
# --------------------------------------------------------------------------- #


class StreamRequest:
    """Request-заглушка со stream_to: отдаёт фиксированные порции."""

    def __init__(
        self,
        chunks: list[bytes],
        fail: Exception | None = None,
        content_length: str | None = None,
    ) -> None:
        self.chunks = chunks
        self.fail = fail
        self.content_length = content_length
        self.progress_calls: list[tuple[int, int | None]] = []

    def stream_to(
        self,
        url: str,
        destination: Any,
        *,
        timeout: int | None = None,
        chunk_size: int = 256 * 1024,
        on_progress: Callable[[int, int | None], None] | None = None,
    ) -> int:
        written = 0
        total = int(self.content_length) if self.content_length else None
        for i, chunk in enumerate(self.chunks):
            if self.fail is not None and i == 1:
                raise self.fail
            destination.write(chunk)
            written += len(chunk)
            if on_progress is not None:
                on_progress(written, total)
        if on_progress is not None:
            on_progress(written, total)
        return written


def test_progress_renders_on_tty(
    dl_client: FakeClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """В терминале рисуется строка с МБ/процентами и скоростью; строка стирается."""
    tty_out = use_tty_stdout(monkeypatch)
    stream = StreamRequest(chunks=[b"a" * 100_000] * 3, content_length="300000")
    dl_client._request = stream
    downloader = make_dl(dl_client, tmp_path / "out", tmp_path / "covers")

    stats = downloader.download_tracks([make_track(track_id="1", cover_uri=None)])

    out = tty_out.getvalue()
    assert stats.downloaded == 1
    assert "MB/s" in out  # прогресс рисовался
    # строка прогресса чисто стёрта (пробелы + \r перед следующим выводом)
    assert re.search(r"\r +\r", out)


def test_progress_silent_when_output_redirected(
    dl_client: FakeClient, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """При перенаправлении вывода (not isatty) прогресс не выводится."""
    stream = StreamRequest(chunks=[b"a" * 100_000] * 3, content_length="300000")
    dl_client._request = stream
    downloader = make_dl(dl_client, tmp_path / "out", tmp_path / "covers")

    downloader.download_tracks([make_track(track_id="1", cover_uri=None)])

    out = capsys.readouterr().out
    assert "MB/s" not in out


def test_no_progress_flag_silences_tty(
    dl_client: FakeClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--no-progress: даже в терминале прогресса нет."""
    tty_out = use_tty_stdout(monkeypatch)
    stream = StreamRequest(chunks=[b"a" * 100_000] * 3, content_length="300000")
    dl_client._request = stream
    downloader = make_dl(dl_client, tmp_path / "out", tmp_path / "covers", no_progress=True)

    downloader.download_tracks([make_track(track_id="1", cover_uri=None)])

    assert "MB/s" not in tty_out.getvalue()


def test_no_progress_supported_in_config_ini(fake_home: Path) -> None:
    """no-progress — поддерживаемый булев ключ config.ini."""
    (fake_home / ".ymd").mkdir(parents=True, exist_ok=True)
    (fake_home / ".ymd" / "config.ini").write_text("[ymd]\nno-progress = true\n", encoding="utf-8")
    _, config = parse_args(["--track-id", "1"])
    assert config.no_progress is True


def test_progress_line_cleared_on_download_error(
    dl_client: FakeClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """При ошибке загрузки строка прогресса всё равно стирается (finally)."""
    tty_out = use_tty_stdout(monkeypatch)
    stream = StreamRequest(
        chunks=[b"a" * 100_000] * 3, fail=yandex_music.exceptions.NetworkError("обрыв")
    )
    dl_client._request = stream
    downloader = make_dl(dl_client, tmp_path / "out", tmp_path / "covers")

    stats = downloader.download_tracks([make_track(track_id="1", cover_uri=None)])

    out = tty_out.getvalue()
    assert stats.errors == 1
    assert re.search(r"\r +\r", out)  # прогресс нарисован и затем стёрт
    assert list((tmp_path / "out").glob("**/*.part")) == []


# --------------------------------------------------------------------------- #
#  3. Умный backoff на 429 (client.py)
# --------------------------------------------------------------------------- #


def run_wrapper(request: ConfiguredRequest) -> bytes:
    return request._request_wrapper("get", "https://api.example.com/x", timeout=1)


def test_429_retry_after_seconds_slept_exactly(sleeps: list[float]) -> None:
    session = FakeSession(
        [
            ApiResp(429, content=b"not-json", headers={"Retry-After": "3"}),
            ApiResp(200, content=b'{"result": {}}'),
        ]
    )
    request = make_configured(tries=5, retry_delay=0)
    request.session = session

    assert run_wrapper(request) == b'{"result": {}}'
    assert sleeps == [3.0]


def test_429_retry_after_http_date(sleeps: list[float]) -> None:
    moment = datetime.now(timezone.utc) + timedelta(seconds=45)
    session = FakeSession(
        [
            ApiResp(
                429,
                content=b"not-json",
                headers={"Retry-After": format_datetime(moment, usegmt=True)},
            ),
            ApiResp(200, content=b'{"result": {}}'),
        ]
    )
    request = make_configured(tries=5, retry_delay=0)
    request.session = session

    run_wrapper(request)
    assert len(sleeps) == 1
    assert 0 <= sleeps[0] <= 45.0  # дата разобрана, пауза не превышена


def test_429_retry_after_capped_at_60(sleeps: list[float]) -> None:
    session = FakeSession(
        [
            ApiResp(429, content=b"not-json", headers={"Retry-After": "99999"}),
            ApiResp(200, content=b'{"result": {}}'),
        ]
    )
    request = make_configured(tries=5, retry_delay=0)
    request.session = session

    run_wrapper(request)
    assert sleeps == [60.0]  # потолок MAX_BACKOFF_DELAY


def test_429_without_header_exponential_backoff(sleeps: list[float]) -> None:
    session = FakeSession(
        [ApiResp(429, content=b"not-json")] * 3 + [ApiResp(200, content=b'{"result": {}}')]
    )
    request = make_configured(tries=10, retry_delay=1)
    request.session = session

    run_wrapper(request)
    assert sleeps == [1.0, 2.0, 4.0]  # retry_delay * 2**(attempt-1)


def test_429_exponential_backoff_capped(sleeps: list[float]) -> None:
    session = FakeSession(
        [
            ApiResp(429, content=b"not-json"),
            ApiResp(429, content=b"not-json"),
            ApiResp(200, content=b'{"result": {}}'),
        ]
    )
    request = make_configured(tries=10, retry_delay=32)
    request.session = session

    run_wrapper(request)
    assert sleeps == [32.0, 60.0]  # min(64, MAX_BACKOFF_DELAY) = 60


def test_429_with_zero_retry_delay_never_sleeps(sleeps: list[float]) -> None:
    """retry_delay == 0: 429 не должен бесконечно спать (тесты/нулевая задержка)."""
    session = FakeSession(
        [ApiResp(429, content=b"not-json"), ApiResp(200, content=b'{"result": {}}')]
    )
    request = make_configured(tries=5, retry_delay=0)
    request.session = session

    run_wrapper(request)
    assert sleeps == []


def test_429_raises_after_tries_exhausted(sleeps: list[float]) -> None:
    session = FakeSession([ApiResp(429, content=b"not-json")])
    request = make_configured(tries=3, retry_delay=1)
    request.session = session

    with pytest.raises(RateLimitError):
        run_wrapper(request)
    assert len(session.calls) == 3
    assert sleeps == [1.0, 2.0]


def test_500_keeps_fixed_retry_delay(sleeps: list[float]) -> None:
    """Обычные 5xx: как раньше — фиксированный --retry-delay, без экспоненты."""
    session = FakeSession(
        [ApiResp(500, content=b"not-json"), ApiResp(200, content=b'{"result": {}}')]
    )
    request = make_configured(tries=5, retry_delay=2.5)
    request.session = session

    run_wrapper(request)
    assert sleeps == [2.5]


def test_404_still_not_retried(sleeps: list[float]) -> None:
    session = FakeSession([ApiResp(404, content=b"not-json")])
    request = make_configured(tries=5, retry_delay=1)
    request.session = session

    with pytest.raises(yandex_music.exceptions.NotFoundError):
        run_wrapper(request)
    assert len(session.calls) == 1
    assert sleeps == []


def test_stream_to_429_honours_retry_after(tmp_path: Path, sleeps: list[float]) -> None:
    """В stream_to 429 тоже уважает Retry-After; недокачанные байты обрезаются."""
    ok = ApiResp(200, headers={"Content-Length": "3"}, chunks=[b"xyz"])
    session = FakeSession([ApiResp(429, content=b"not-json", headers={"Retry-After": "2"}), ok])
    request = make_configured(tries=5, retry_delay=0)
    request.session = session

    with open(tmp_path / "t.mp3", "wb") as handle:
        written = request.stream_to("https://cdn.example.com/a.mp3", handle)

    assert written == 3
    assert sleeps == [2.0]


# --------------------------------------------------------------------------- #
#  4. Дисковый кэш обложек + --clear-cache
# --------------------------------------------------------------------------- #


def make_cache_files(cache_dir: Path, names: list[str], mtimes: list[float]) -> list[Path]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, mtime in zip(names, mtimes, strict=True):
        path = cache_dir / name
        path.write_bytes(b"x" * 10)
        import os

        os.utime(path, (mtime, mtime))
        paths.append(path)
    return paths


def test_prune_disk_cache_by_file_count(tmp_path: Path) -> None:
    cache = tmp_path / "covers"
    paths = make_cache_files(cache, ["a.cache", "b.cache", "c.cache"], [100.0, 200.0, 300.0])

    removed = prune_disk_cache(cache, max_files=2, max_bytes=10**9)

    assert removed == 1
    assert not paths[0].exists()  # самый старый (mtime=100)
    assert paths[1].exists() and paths[2].exists()


def test_prune_disk_cache_by_bytes(tmp_path: Path) -> None:
    cache = tmp_path / "covers"
    old = cache / "old.cache"
    new = cache / "new.cache"
    cache.mkdir()
    old.write_bytes(b"x" * 60)
    new.write_bytes(b"x" * 60)
    import os

    os.utime(old, (100.0, 100.0))
    os.utime(new, (200.0, 200.0))

    removed = prune_disk_cache(cache, max_files=10, max_bytes=100)

    assert removed == 1  # 120 байт > 100 → вытеснен самый старый
    assert not old.exists() and new.exists()


def test_prune_disk_cache_missing_dir_and_noop(tmp_path: Path) -> None:
    assert prune_disk_cache(tmp_path / "no-such-dir") == 0
    cache = tmp_path / "covers"
    make_cache_files(cache, ["only.cache"], [1.0])
    assert prune_disk_cache(cache, max_files=5, max_bytes=10**6) == 0


def test_download_cover_triggers_prune(dl_client: FakeClient, tmp_path: Path, monkeypatch) -> None:
    """После записи новой обложки на диск запускается лёгкая чистка."""
    calls: list[Path] = []

    def _prune(cache_dir: Path) -> int:
        calls.append(cache_dir)
        return 0

    monkeypatch.setattr("ymd.metadata.covers.prune_disk_cache", _prune)
    cache = tmp_path / "covers"
    downloader = CoverDownloader(dl_client, cache_dir=cache)
    monkeypatch.setattr(
        downloader, "_fetch_one", lambda track, size: CoverData.from_bytes(b"jpegdata")
    )

    cover = downloader.download_cover(make_track(cover_uri="avatars.example/x/%%"))

    assert cover is not None
    assert len(list(cache.glob("*.cache"))) == 1
    assert calls == [cache]


def test_clear_cover_cache_only_touches_covers_dir(fake_home: Path) -> None:
    covers = fake_home / ".ymd" / "covers"
    make_cache_files(covers, ["a.cache", "b.cache"], [1.0, 2.0])
    env = fake_home / ".ymd" / ".env"
    env.write_text("YANDEX_MUSIC_TOKEN=secret\n", encoding="utf-8")
    cfg = fake_home / ".ymd" / "config.ini"
    cfg.write_text("[ymd]\nquality = 2\n", encoding="utf-8")

    files, total = clear_cover_cache()

    assert files == 2
    # каталог кэша опустев и удалён (или хотя бы пуст)
    assert not covers.exists() or list(covers.iterdir()) == []
    assert env.read_text(encoding="utf-8") == "YANDEX_MUSIC_TOKEN=secret\n"
    assert cfg.read_text(encoding="utf-8") == "[ymd]\nquality = 2\n"


def test_clear_cache_standalone_rc0(fake_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """--clear-cache без источника: чистит кэш и выходит с rc=0, .env цел."""
    covers = fake_home / ".ymd" / "covers"
    make_cache_files(covers, ["a.cache"], [1.0])
    env = fake_home / ".ymd" / ".env"
    env.write_text("YANDEX_MUSIC_TOKEN=secret\n", encoding="utf-8")

    rc = main(["--clear-cache"])

    out = capsys.readouterr().out
    assert rc == EXIT_SUCCESS
    assert not covers.exists() or list(covers.iterdir()) == []
    assert "Кэш обложек очищен" in out and "1 файл" in out
    assert env.read_text(encoding="utf-8") == "YANDEX_MUSIC_TOKEN=secret\n"


def test_clear_cache_standalone_when_empty(
    fake_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = main(["--clear-cache"])
    assert rc == EXIT_SUCCESS
    assert "уже пуст" in capsys.readouterr().out


def test_clear_cache_with_source_continues(
    fake_home: Path,
    tmp_path: Path,
    dl_client: FakeClient,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--clear-cache вместе с источником: чистит кэш в начале и продолжает."""
    covers = fake_home / ".ymd" / "covers"
    make_cache_files(covers, ["a.cache"], [1.0])
    # resolve_track_id: --track-id 1 → один полноценный трек
    dl_client.responses["tracks"] = lambda ids: [
        make_track(track_id="1", title="Song One", cover_uri=None)
    ]
    monkeypatch.setattr("ymd.cli.main.create_client_from_config", lambda _config: dl_client)

    out_dir = tmp_path / "out"
    rc = main(["--clear-cache", "--track-id", "1", "--dir", str(out_dir)])

    out = capsys.readouterr().out
    assert rc == EXIT_SUCCESS, out
    assert not covers.exists() or list(covers.iterdir()) == []
    assert "Кэш обложек очищен" in out
    assert len(list(out_dir.rglob("*.mp3"))) == 1  # скачивание продолжилось


# --------------------------------------------------------------------------- #
#  5. --limit и --reverse
# --------------------------------------------------------------------------- #


def five_tracks() -> list[Any]:
    return [make_track(track_id=str(i), title=f"Song {i}", cover_uri=None) for i in range(1, 6)]


def playlist_source(tracks: list[Any]) -> SimpleNamespace:
    """Источник, похожий на плейлист (есть .tracks)."""
    return SimpleNamespace(tracks=tracks)


def test_limit_validation_rc2() -> None:
    with pytest.raises(SystemExit) as exc:
        parse_args(["--track-id", "1", "--limit", "0"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        parse_args(["--track-id", "1", "--limit", "-1"])
    assert exc.value.code == 2


def test_reverse_then_limit_on_five_tracks(
    dl_client: FakeClient, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--reverse --limit 2 на списке из 5: обработаны последние 2 в обратном порядке."""
    config = make_config(limit=2, reverse=True)
    downloader = make_dl(dl_client, tmp_path / "out", tmp_path / "covers")
    recorded: list[Any] = []

    def record(tracks: Any) -> DownloadStats:
        recorded.extend(tracks)
        return DownloadStats()

    downloader.download_tracks = record  # type: ignore[method-assign]
    _handle_resolved_source(config, downloader, _resolved(playlist_source(five_tracks())))

    assert [str(t.id) for t in recorded] == ["5", "4"]
    assert "Ограничение --limit: показано 2 из 5" in capsys.readouterr().out


def test_limit_without_reverse_keeps_order(dl_client: FakeClient, tmp_path: Path) -> None:
    config = make_config(limit=2)
    downloader = make_dl(dl_client, tmp_path / "out", tmp_path / "covers")
    recorded: list[Any] = []

    def record(tracks: Any) -> DownloadStats:
        recorded.extend(tracks)
        return DownloadStats()

    downloader.download_tracks = record  # type: ignore[method-assign]
    _handle_resolved_source(config, downloader, _resolved(playlist_source(five_tracks())))

    assert [str(t.id) for t in recorded] == ["1", "2"]


def _resolved(source: Any) -> Any:
    from ymd.api.resolver import ResolvedSource

    return ResolvedSource(source, SourceType.PLAYLIST)


def test_limit_applies_in_dry_run(
    dl_client: FakeClient, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = make_config(limit=3, dry_run=True)
    downloader = make_dl(dl_client, tmp_path / "out", tmp_path / "covers")
    seen: list[Any] = []

    def plan(tracks: Any, **kw: Any) -> list[Any]:
        seen.extend(tracks)
        return []

    downloader.plan_download = plan  # type: ignore[method-assign]
    rc, _ = _handle_resolved_source(config, downloader, _resolved(playlist_source(five_tracks())))

    assert rc == EXIT_SUCCESS
    assert len(seen) == 3
    assert "Ограничение --limit: показано 3 из 5" in capsys.readouterr().out


def test_limit_applies_in_list_only(dl_client: FakeClient, tmp_path: Path) -> None:
    config = make_config(output_dir=str(tmp_path / "out"), limit=2, reverse=True, list_only=True)
    downloader = make_dl(dl_client, tmp_path / "out", tmp_path / "covers")
    rc, _ = _handle_resolved_source(config, downloader, _resolved(playlist_source(five_tracks())))

    assert rc == EXIT_SUCCESS
    files = list((tmp_path / "out").glob("tracks_list_*.txt"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "Song 5" in text and "Song 4" in text
    assert "Song 3" not in text


def test_limit_applies_per_batch_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dl_client: FakeClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """В --batch-file --limit применяется к каждому источнику отдельно."""
    album = make_album("1193829", title="Album One")
    t1 = make_track(track_id="1", title="One", albums=[album], cover_uri=None)
    t2 = make_track(track_id="2", title="Two", albums=[album], cover_uri=None)
    full = Album(id=1193829, title="Album One", artists=[t1.artists[0]], volumes=[[t1, t2]])
    dl_client.responses["albums"] = lambda ids: [album]
    dl_client.responses["albums_with_tracks"] = full
    monkeypatch.setattr("ymd.cli.main.create_client_from_config", lambda _config: dl_client)

    links = tmp_path / "links.txt"
    links.write_text("https://music.yandex.ru/album/1193829\n", encoding="utf-8")
    out_dir = tmp_path / "out"

    rc = main(["--batch-file", str(links), "--limit", "1", "--dir", str(out_dir)])

    assert rc == EXIT_SUCCESS
    assert "Ограничение --limit: показано 1 из 2" in capsys.readouterr().out
    assert len(list(out_dir.rglob("*.mp3"))) == 1
