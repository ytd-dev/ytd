"""
Тесты ymd/core/downloader.py: скачивание трека, имена файлов, номера, фильтры.

Сеть и ffmpeg исключены: yandex_music.Client заменён FakeClient, скачивание байтов
идёт через FakeRequest (фактический URL строит настоящая библиотека), ffmpeg не
вызывается (тесты используют -q 0 с mp3-источником — конвертация не нужна).

Часть тестов фиксирует текущее (дефектное) поведение, разобранное в REVIEW.md;
они помечены комментарием «РЕГРЕССИЯ на §…».
"""

from pathlib import Path
from typing import Any

import pytest
from factories import (
    FakeClient,
    FakeRequest,
    fake_ffmpeg_binary,
    jpeg_bytes,
    make_album,
    make_artist,
    make_artist_albums,
    make_config,
    make_file_info,
    make_lyrics_info,
    make_pager,
    make_track,
    make_track_lyrics,
    make_track_short,
    mp3_bytes,
)
from yandex_music import Track
from yandex_music.exceptions import (
    BadRequestError,
    NetworkError,
    NotFoundError,
    TimedOutError,
    UnauthorizedError,
)

from ymd.config import AppConfig
from ymd.core.converter import AudioConverter
from ymd.core.downloader import (
    STATUS_DOWNLOADED,
    STATUS_ERROR,
    STATUS_SKIPPED,
    STATUS_UNAVAILABLE,
    TrackDownloader,
    build_track_numbers,
    save_tracks_list,
)
from ymd.exceptions import AuthenticationError, ConversionError, DownloadError
from ymd.metadata.covers import CoverDownloader
from ymd.metadata.lyrics import LyricsDownloader

# --------------------------------------------------------------------------- #
#  Фикстуры модуля
# --------------------------------------------------------------------------- #


@pytest.fixture
def audio_request() -> FakeRequest:
    """Заглушка Request: отдаёт байты аудио и пишет скачанные URL.

    Тело — синтетический MP3, чтобы mutagen умел писать теги в скачанный файл.
    """
    return FakeRequest(handler=mp3_bytes())


@pytest.fixture
def dl_client(audio_request: FakeRequest) -> FakeClient:
    """Клиент с настроенными tracks_file_info и Request для скачивания.

    FileDownloadInfo получает client=этот же клиент: download_bytes() качает по
    url через client.request.retrieve(), то есть через FakeRequest из фикстуры.
    """
    client = FakeClient(request=audio_request)
    client.responses["tracks_file_info"] = lambda track_id, **kw: make_file_info(
        track_id=track_id, client=client
    )
    return client


def make_downloader(
    client: FakeClient, out_dir: Path, cache_dir: Path, **overrides: Any
) -> TrackDownloader:
    """TrackDownloader с внедрёнными заглушками (ffmpeg не ищется в системе).

    path_pattern по умолчанию — плоский '{artists} - {title}': встроенный шаблон
    альбома кладёт файлы в подкаталог, что мешает прямым проверкам каталога.
    """
    overrides.setdefault("path_pattern", "{artists} - {title}")
    config: AppConfig = make_config(output_dir=str(out_dir), **overrides)
    return TrackDownloader(
        client,
        config,
        cover_downloader=CoverDownloader(client, cache_dir=cache_dir),
        lyrics_downloader=LyricsDownloader(client),
        converter=AudioConverter(ffmpeg_path=fake_ffmpeg_binary(out_dir.parent / "bin")),
    )


@pytest.fixture
def downloader(dl_client: FakeClient, out_dir: Path, tmp_path: Path) -> TrackDownloader:
    """Загрузчик с настройками по умолчанию (-q 0, {artist} - {title})."""
    return make_downloader(dl_client, out_dir, tmp_path / "covers")


# --------------------------------------------------------------------------- #
#  expand_short_tracks: TrackShort → Track (§1.1)
# --------------------------------------------------------------------------- #


def test_expand_keeps_full_tracks_without_requests(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """Полноценные Track не трогаются и не догружаются."""
    tracks = [make_track(track_id="1"), make_track(track_id="2")]
    result = downloader.expand_short_tracks(tracks)
    assert [t.id for t in result] == ["1", "2"]
    assert dl_client.call_count("tracks") == 0


def test_expand_uses_embedded_track_without_requests(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """Если у короткой записи есть встроенный .track, он подставляется без запроса.

    Раньше здесь был ранний `return tracks`: трек оставался TrackShort, и у
    файлов из плейлиста терялись duration_ms, cover_uri, lyrics_info (§1.1).
    """
    full = make_track(track_id="555")
    short = make_track_short("555", "999", track=full)
    result = downloader.expand_short_tracks([short])
    assert dl_client.call_count("tracks") == 0
    assert result[0] is full


def test_expand_embedded_track_used_when_mixed(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """В смешанном списке встроенный .track подставляется (early return не срабатывает)."""
    full = make_track(track_id="555")
    embedded = make_track_short("555", "999", track=full)
    bare = make_track_short("777", "999")
    dl_client.responses["tracks"] = [make_track(track_id="777:999")]

    result = downloader.expand_short_tracks([embedded, bare])
    assert result[0] is full


def test_expand_drops_none(downloader: TrackDownloader) -> None:
    """None из входа отбрасываются."""
    result = downloader.expand_short_tracks([make_track(track_id="7"), None])
    assert [t.id for t in result] == ["7"]


def test_expand_requests_batches_of_50(downloader: TrackDownloader, dl_client: FakeClient) -> None:
    """Короткие записи догружаются пакетами по 50 ID (а не поштучно)."""
    shorts = [make_track_short(str(1000 + i), "2000") for i in range(120)]
    downloader.expand_short_tracks(shorts)
    assert dl_client.call_count("tracks") == 3
    first = dl_client.args_of("tracks", 0)[0]
    assert len(first) == 50
    assert first[0] == "1000:2000"


def test_expand_maps_short_to_full_by_numeric_id(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """§1.1 исправлен: TrackShort.track_id == '1000:2000', а Track.id == '1000'.

    Ключи сопоставляются по числовой части ID, поэтому пакетный client.tracks()
    реально подменяет короткую запись полноценной (duration_ms, cover_uri,
    lyrics_info, альбомы).
    """
    short = make_track_short("1000", "2000")
    dl_client.responses["tracks"] = [make_track(track_id="1000")]
    result = downloader.expand_short_tracks([short])
    assert isinstance(result[0], Track)
    assert result[0].id == "1000"
    assert dl_client.call_count("tracks") == 1


def test_expand_mapping_works_when_ids_align(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """Если ключ словаря совпал с ключом поиска — полный трек подставляется.

    Показывает, что механизм подстановки рабочий: ломает его только формат ключей.
    """
    short = make_track_short("1000", "2000")
    dl_client.responses["tracks"] = [make_track(track_id="1000:2000")]
    result = downloader.expand_short_tracks([short])
    assert isinstance(result[0], Track)
    assert result[0].id == "1000:2000"


def test_expand_keeps_short_on_api_error(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """Ошибка пакетной загрузки не роняет скачивание: остаются короткие записи."""
    dl_client.responses["tracks"] = NetworkError("boom")
    short = make_track_short("1000", "2000")
    result = downloader.expand_short_tracks([short])
    assert result[0] is short


def test_expand_order_is_preserved(downloader: TrackDownloader, dl_client: FakeClient) -> None:
    """Порядок треков сохраняется независимо от порядка ответа API."""
    shorts = [make_track_short("3", "9"), make_track_short("1", "9"), make_track_short("2", "9")]
    dl_client.responses["tracks"] = [make_track(track_id=f"{n}:9") for n in (2, 3, 1)]
    result = downloader.expand_short_tracks(shorts)
    assert [t.id for t in result] == ["3:9", "1:9", "2:9"]


# --------------------------------------------------------------------------- #
#  download_track: успешный путь
# --------------------------------------------------------------------------- #


def test_download_track_writes_file(downloader: TrackDownloader, out_dir: Path) -> None:
    """-q 0 + mp3-источник: файл лежит по шаблону {artists} - {title}.mp3."""
    from mutagen.mp3 import MP3

    track = make_track(track_id="10994777", title="Sapphire")
    result = downloader.download_track(track, index=1, total=1)

    assert result.status == STATUS_DOWNLOADED
    assert result.path == out_dir / "Artist One - Sapphire.mp3"
    assert result.path is not None
    # аудио на месте (сверху дописан лишь блок тегов ID3v2)
    info: Any = MP3(result.path).info
    assert info.bitrate == 128_000


def test_download_track_no_part_and_no_temp_left(
    downloader: TrackDownloader, out_dir: Path
) -> None:
    """После успеха не остаётся ни .part, ни временных файлов."""
    downloader.download_track(make_track(title="Clean"), index=1, total=1)
    names = sorted(p.name for p in out_dir.iterdir())
    assert names == ["Artist One - Clean.mp3"]


def test_download_track_requests_signed_url(
    downloader: TrackDownloader, audio_request: FakeRequest
) -> None:
    """Байты берутся по URL из FileDownloadInfo (проверяем фактический запрос)."""
    downloader.download_track(make_track(title="Sapphire"), index=1, total=1)
    assert audio_request.urls == ["https://example.invalid/file"]


def test_download_track_fetches_short_track(
    dl_client: FakeClient, out_dir: Path, tmp_path: Path
) -> None:
    """Короткую запись загрузчик раскрывает через fetch_track() (запасной путь)."""
    full = make_track(track_id="10994777", title="Sapphire")
    dl_client.responses["tracks"] = [full]
    downloader = make_downloader(dl_client, out_dir, tmp_path / "covers")

    short: Any = make_track_short("10994777", "1193829", client=dl_client)
    result = downloader.download_track(short, index=1, total=1)

    assert result.status == STATUS_DOWNLOADED
    assert dl_client.call_count("tracks") == 1
    assert (out_dir / "Artist One - Sapphire.mp3").exists()


def test_download_track_writes_tags(downloader: TrackDownloader, out_dir: Path) -> None:
    """Теги пишутся в целевом файле (не во временном)."""
    from mutagen.mp3 import MP3

    downloader.download_track(make_track(title="Tagged"), index=1, total=1)
    tags = MP3(out_dir / "Artist One - Tagged.mp3").tags
    assert tags is not None
    assert str(tags["TIT2"][0]) == "Tagged"


def test_download_track_tag_failure_does_not_fail_download(
    downloader: TrackDownloader, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ошибка тегирования — предупреждение, трек считается скачанным."""
    monkeypatch.setattr(
        downloader.tag_writer,
        "write_tags",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("tag boom")),
    )
    result = downloader.download_track(make_track(title="TagsFail"), index=1, total=1)
    assert result.status == STATUS_DOWNLOADED


# --------------------------------------------------------------------------- #
#  download_track: недоступность и ошибки
# --------------------------------------------------------------------------- #


def test_download_track_unavailable(downloader: TrackDownloader, dl_client: FakeClient) -> None:
    """available=False → UNAVAILABLE, запрос file-info не делается."""
    track = make_track(title="Blocked", available=False)
    result = downloader.download_track(track, index=1, total=1)

    assert result.status == STATUS_UNAVAILABLE
    assert dl_client.call_count("tracks_file_info") == 0
    assert downloader.unavailable_tracks == [track]


def test_download_track_no_file_info(downloader: TrackDownloader, dl_client: FakeClient) -> None:
    """API не вернул FileInfo → UNAVAILABLE с сообщением о качестве."""
    dl_client.responses["tracks_file_info"] = None
    result = downloader.download_track(make_track(title="NoInfo"), index=1, total=1)
    assert result.status == STATUS_UNAVAILABLE
    assert "Нет ссылки на файл" in result.message


def test_download_track_empty_body_is_error(
    downloader: TrackDownloader, audio_request: FakeRequest
) -> None:
    """Пустое тело ответа → ERROR, файл не создаётся (защита от 0-байтных треков)."""
    audio_request.handler = b""
    result = downloader.download_track(make_track(title="Empty"), index=1, total=1)
    assert result.status == STATUS_ERROR
    assert result.message == "Пустой ответ при скачивании"


def test_download_track_network_error_is_error(
    downloader: TrackDownloader, audio_request: FakeRequest
) -> None:
    """Исключение библиотеки при скачивании байтов → ERROR (цикл не рвётся)."""
    audio_request.handler = NetworkError("connection reset")
    result = downloader.download_track(make_track(title="NetFail"), index=1, total=1)
    assert result.status == STATUS_ERROR
    assert "Ошибка скачивания" in result.message


def test_download_track_write_error_removes_part(
    downloader: TrackDownloader, out_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OSError при записи: .part удаляется, трек помечен ошибкой."""

    def boom(self: Path, data: bytes) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_bytes", boom)
    result = downloader.download_track(make_track(title="DiskFull"), index=1, total=1)

    assert result.status == STATUS_ERROR
    assert "Ошибка записи файла" in result.message
    assert not list(out_dir.glob("*.part"))


def test_download_track_file_info_network_error_is_error(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """
    Сетевой сбой в tracks_file_info → ERROR, а не UNAVAILABLE.

    Раньше NetworkError внутри селектора проглатывался и трек попадал в
    «недоступные»: прогон завершался с кодом 0 при полностью мёртвой сети.
    """
    dl_client.responses["tracks_file_info"] = NetworkError("connection reset")
    result = downloader.download_track(make_track(title="NetFail"), index=1, total=1)

    assert result.status == STATUS_ERROR
    assert "Ошибка запроса информации о файле" in result.message
    assert downloader.unavailable_tracks == []


def test_download_track_file_info_timeout_is_error(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    dl_client.responses["tracks_file_info"] = TimedOutError()
    result = downloader.download_track(make_track(title="Slow"), index=1, total=1)
    assert result.status == STATUS_ERROR
    assert downloader.unavailable_tracks == []


def test_download_track_file_info_auth_error_raises(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """401/403 — сломанная авторизация: прогон прерывается, а не «трек недоступен»."""
    dl_client.responses["tracks_file_info"] = UnauthorizedError("401")
    with pytest.raises(AuthenticationError):
        downloader.download_track(make_track(title="Auth"), index=1, total=1)


@pytest.mark.parametrize(
    "error", [NotFoundError("404"), BadRequestError("400")], ids=["404", "400"]
)
def test_download_track_file_info_api_rejection_is_unavailable(
    downloader: TrackDownloader, dl_client: FakeClient, error: Exception
) -> None:
    """404/400 — ответ API: у трека нет файла, это настоящая недоступность."""
    dl_client.responses["tracks_file_info"] = error
    result = downloader.download_track(make_track(title="NoFile"), index=1, total=1)

    assert result.status == STATUS_UNAVAILABLE
    assert downloader.unavailable_tracks


def test_download_tracks_network_failure_exit_code_is_error(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """Сеть легла: в статистике ошибки, поэтому main завершится с кодом 1."""
    dl_client.responses["tracks_file_info"] = NetworkError("no route to host")
    stats = downloader.download_tracks([make_track(title="A"), make_track(title="B")])

    assert stats.errors == 2
    assert stats.unavailable == 0
    assert stats.total == 2


def test_download_track_conversion_error_is_track_error(
    downloader: TrackDownloader, out_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ConversionError из конвертера — ошибка одного трека, а не всего запуска."""

    def boom(*_a: Any, **_k: Any) -> Path:
        raise ConversionError("Не удалось завершить конвертацию")

    monkeypatch.setattr(downloader.converter, "convert", boom)

    result = downloader.download_track(make_track(title="NoFFmpeg"), index=1, total=1)

    assert result.status == STATUS_ERROR
    assert "конвертацию" in result.message
    assert list(out_dir.iterdir()) == []


def test_q2_without_ffmpeg_keeps_native_container(
    audio_request: FakeRequest, out_dir: Path, tmp_path: Path
) -> None:
    """§1.4 (решение — вариант C): без FFmpeg трек остаётся в нативном контейнере.

    AGENTS.md прямо допускает поведение README: при отсутствии FFmpeg прогон не
    прерывается, трек сохраняется как есть (`.m4a`) с предупреждением. Тест
    фиксирует это как контракт, чтобы «гарантия MP3» случайно не стала падением.
    """
    client = FakeClient(request=audio_request)
    client.responses["tracks_file_info"] = lambda track_id, **kw: make_file_info(
        codec="aac", bitrate=192, quality="hq", track_id=track_id, client=client
    )
    config = make_config(output_dir=str(out_dir), quality=2, path_pattern="{artists} - {title}")
    downloader = TrackDownloader(
        client,
        config,
        cover_downloader=CoverDownloader(client, cache_dir=tmp_path / "covers"),
        lyrics_downloader=LyricsDownloader(client),
        converter=AudioConverter(ffmpeg_path=str(tmp_path / "no-such-ffmpeg")),
    )

    result = downloader.download_track(make_track(title="NoFfmpeg"), index=1, total=1)

    assert result.status == STATUS_DOWNLOADED
    assert result.path is not None
    assert result.path.suffix == ".m4a"
    assert result.path.exists()
    assert not (out_dir / "Artist One - NoFfmpeg.mp3").exists()


def test_download_track_keyboard_interrupt_removes_part(
    downloader: TrackDownloader, out_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§1.3 исправлен: Ctrl+C во время записи убирает и .part, и недописанный файл.

    Иначе следующий запуск принял бы мусор за скачанный трек (--skip-existing,
    --recheck, плееры).
    """
    real_write_bytes = Path.write_bytes

    def interrupted(self: Path, data: bytes) -> int:
        real_write_bytes(self, data[:4])
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "write_bytes", interrupted)

    with pytest.raises(KeyboardInterrupt):
        downloader.download_track(make_track(title="Interrupted"), index=1, total=1)

    assert list(out_dir.glob("*.part")) == []
    assert list(out_dir.glob("*.mp3")) == []
    assert list(out_dir.iterdir()) == []


# --------------------------------------------------------------------------- #
#  skip-existing / overwrite / коллизии имён
# --------------------------------------------------------------------------- #


def test_skip_existing_skips_without_network(
    downloader: TrackDownloader, dl_client: FakeClient, out_dir: Path
) -> None:
    """--skip-existing: одинаковый stem + расширение → SKIPPED, байты не качаются.

    §3.7 закрыт: имя файла не зависит от выбранного потока (в шаблоне нет
    {bitrate}/{extension}/{extension_no_dot}), поэтому проверка наличия идёт ДО
    tracks_file_info — на пропущенный трек не тратится ни одного запроса к API.
    """
    downloader.config.skip_existing = True
    (out_dir / "Artist One - Existing.mp3").write_bytes(b"OLD")
    result = downloader.download_track(make_track(title="Existing"), index=1, total=1)

    assert result.status == STATUS_SKIPPED
    assert dl_client.call_count("tracks_file_info") == 0
    assert audio_skipped(dl_client) is False
    assert (out_dir / "Artist One - Existing.mp3").read_bytes() == b"OLD"


def test_skip_existing_needs_api_for_bitrate_pattern(
    dl_client: FakeClient, out_dir: Path, tmp_path: Path
) -> None:
    """Шаблон с {bitrate}: имя зависит от ответа API, поэтому запрос обязателен."""
    downloader = make_downloader(
        dl_client,
        out_dir,
        tmp_path / "covers",
        skip_existing=True,
        path_pattern="{artists}/{bitrate}/{title}",
    )
    (out_dir / "Artist One" / "320").mkdir(parents=True, exist_ok=True)
    (out_dir / "Artist One" / "320" / "Existing.mp3").write_bytes(b"OLD")
    result = downloader.download_track(make_track(title="Existing"), index=1, total=1)

    assert result.status == STATUS_SKIPPED
    assert dl_client.call_count("tracks_file_info") == 1
    assert (out_dir / "Artist One" / "320" / "Existing.mp3").read_bytes() == b"OLD"


def audio_skipped(client: FakeClient) -> bool:
    """Скачивались ли байты аудио (по вызовам Request)."""
    return bool(client.request.calls)


def test_skip_existing_ignores_other_extension(downloader: TrackDownloader, out_dir: Path) -> None:
    """Файл другого расширения не считается скачанным (§2.11)."""
    (out_dir / "Artist One - FlacOnly.flac").write_bytes(b"OLD")
    result = downloader.download_track(make_track(title="FlacOnly"), index=1, total=1)
    assert result.status == STATUS_DOWNLOADED
    assert (out_dir / "Artist One - FlacOnly.mp3").exists()


def test_skip_existing_wins_over_overwrite(
    dl_client: FakeClient, out_dir: Path, tmp_path: Path
) -> None:
    """РЕГРЕССИЯ на §2.x: --overwrite не отменяет --skip-existing (пропуск сильнее).

    Оба флага независимы в parser.py, поэтому `--skip-existing --overwrite` всё
    равно пропускает файл; в README приоритет не описан.
    """
    (out_dir / "Artist One - Again.mp3").write_bytes(b"OLD")
    downloader = make_downloader(
        dl_client, out_dir, tmp_path / "covers", skip_existing=True, overwrite=True
    )
    result = downloader.download_track(make_track(title="Again"), index=1, total=1)
    assert result.status == STATUS_SKIPPED
    assert (out_dir / "Artist One - Again.mp3").read_bytes() == b"OLD"


def test_overwrite_replaces_existing_file(
    dl_client: FakeClient, out_dir: Path, tmp_path: Path
) -> None:
    """Без --skip-existing и с --overwrite файл перезаписывается."""
    (out_dir / "Artist One - Again.mp3").write_bytes(b"OLD")
    downloader = make_downloader(dl_client, out_dir, tmp_path / "covers", overwrite=True)
    result = downloader.download_track(make_track(title="Again"), index=1, total=1)
    assert result.status == STATUS_DOWNLOADED
    assert (out_dir / "Artist One - Again.mp3").read_bytes() != b"OLD"


def test_existing_target_with_conversion_gets_unique_name(
    dl_client: FakeClient,
    out_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """РЕГРЕССИЯ (приёмка, п.3): коллизия при конвертации → « (1)», а не сырой .mp4.

    План — .flac (ремукс FLAC-в-MP4), а в каталоге уже лежит такой же .flac.
    Раньше проверка коллизии смотрела только на нативный вход (.mp4), ffmpeg
    с '-n' отказывался писать в существующий target, и рядом оставался
    «сырой» контейнер .mp4 без суффикса «(1)» и без предупреждения.
    """
    from test_converter import FakeFFmpeg

    monkeypatch.setattr("subprocess.run", FakeFFmpeg())
    dl_client.responses["tracks_file_info"] = make_file_info(
        codec="flac-mp4", quality="lossless", bitrate=0, transport="raw", client=dl_client
    )
    (out_dir / "Artist One - Again.flac").write_bytes(b"OLD")
    downloader = make_downloader(dl_client, out_dir, tmp_path / "covers", quality=2)

    result = downloader.download_track(make_track(title="Again"), index=1, total=1)

    assert result.status == STATUS_DOWNLOADED
    assert (out_dir / "Artist One - Again.flac").read_bytes() == b"OLD"
    assert (out_dir / "Artist One - Again (1).flac").exists()
    assert not list(out_dir.glob("*.mp4"))
    assert not list(out_dir.glob("*.part"))
    assert "Совпадение имён" in capsys.readouterr().out


def test_same_name_tracks_get_unique_paths(downloader: TrackDownloader, out_dir: Path) -> None:
    """Два трека с одинаковым именем не затирают друг друга."""
    a = downloader.download_track(make_track(track_id="1", title="Same"), index=1, total=2)
    b = downloader.download_track(make_track(track_id="2", title="Same"), index=2, total=2)

    assert a.path is not None and b.path is not None
    assert a.path != b.path
    assert b.path.name == "Artist One - Same (1).mp3"
    assert a.path.exists() and b.path.exists()


# --------------------------------------------------------------------------- #
#  Обложки и тексты
# --------------------------------------------------------------------------- #


def test_cover_side_file_when_not_embedded(
    dl_client: FakeClient, out_dir: Path, tmp_path: Path
) -> None:
    """Без --embed-cover обложка пишется рядом как cover.jpg и не встраивается."""
    from mutagen.mp3 import MP3

    def by_url(url: str, timeout: Any) -> bytes:
        return jpeg_bytes() if "avatars.yandex.net" in url else mp3_bytes()

    dl_client._request = FakeRequest(handler=by_url)
    downloader = make_downloader(dl_client, out_dir, tmp_path / "covers", embed_cover=False)

    downloader.download_track(make_track(title="SideCover", client=dl_client), index=1, total=1)

    assert (out_dir / "cover.jpg").exists()
    tags = MP3(out_dir / "Artist One - SideCover.mp3").tags
    assert tags is not None and "APIC" not in tags


def test_lyrics_lrc_side_file(dl_client: FakeClient, out_dir: Path, tmp_path: Path) -> None:
    """--lyrics-format lrc: синхронный текст сохраняется рядом в .lrc."""
    lyrics = "[00:00.00] строка"
    dl_client.responses["tracks_lyrics"] = lambda *a, **kw: make_track_lyrics(client=dl_client)
    dl_client._request = FakeRequest(handler=lyrics.encode())
    downloader = make_downloader(dl_client, out_dir, tmp_path / "covers", lyrics_format="lrc")

    track = make_track(
        title="WithLrc",
        client=dl_client,
        lyrics_info=make_lyrics_info(has_text=True, has_sync=True),
    )
    downloader.download_track(track, index=1, total=1)

    assert (out_dir / "Artist One - WithLrc.lrc").read_text(encoding="utf-8") == lyrics


# --------------------------------------------------------------------------- #
#  download_tracks: статистика, задержка, номера
# --------------------------------------------------------------------------- #


def test_download_tracks_stats(downloader: TrackDownloader) -> None:
    """Пакет из двух треков даёт статистику downloaded=2."""
    stats = downloader.download_tracks(
        [make_track(track_id="1", title="A"), make_track(track_id="2", title="B")]
    )
    assert stats.total == 2
    assert stats.downloaded == 2
    assert stats.errors == 0


def test_download_tracks_counts_unavailable(
    dl_client: FakeClient, out_dir: Path, tmp_path: Path
) -> None:
    """Недоступные треки попадают в отдельный счётчик, цикл продолжается."""
    dl_client.responses["tracks_file_info"] = None
    downloader = make_downloader(dl_client, out_dir, tmp_path / "covers")
    stats = downloader.download_tracks(
        [make_track(track_id="1", title="A"), make_track(track_id="2", title="B")]
    )
    assert stats.unavailable == 2
    assert stats.downloaded == 0


def test_download_tracks_delay_sleeps_between_tracks(
    downloader: TrackDownloader, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--delay: пауза между треками, но не после последнего."""
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("ymd.core.downloader.time.sleep", fake_sleep)
    downloader.config.delay = 1.5
    downloader.download_tracks(
        [make_track(track_id="1", title="A"), make_track(track_id="2", title="B")]
    )
    assert sleeps == [1.5]


def test_multi_disc_album_gets_unique_numbers(
    dl_client: FakeClient, out_dir: Path, tmp_path: Path
) -> None:
    """Многотомный релиз: сквозные номера, разные имена файлов (§2.10)."""
    disc1 = make_track(track_id="11", title="Same", albums=[make_album(volume=1, index=1)])
    disc2 = make_track(track_id="22", title="Same", albums=[make_album(volume=2, index=1)])
    full = make_album("900", "Two Discs")
    full.volumes = [[disc1], [disc2]]  # type: ignore[attr-defined]
    dl_client.responses["albums_with_tracks"] = full

    downloader = make_downloader(
        dl_client, out_dir, tmp_path / "covers", path_pattern="{track_number_padded} - {title}"
    )
    stats = downloader.download_tracks([disc1, disc2])

    assert stats.downloaded == 2
    names = sorted(p.name for p in out_dir.iterdir())
    assert names == ["01 - Same.mp3", "02 - Same.mp3"]


def test_prepare_track_numbers_skips_single_volume(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """Однотомные релизы не вызывают albums_with_tracks."""
    downloader.prepare_track_numbers([make_track(track_id="1", albums=[make_album("5", volume=1)])])
    assert dl_client.call_count("albums_with_tracks") == 0


def test_prepare_track_numbers_fetches_multi_volume_once(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """Многотомный альбом догружается один раз на альбом, номера сквозные."""
    album = make_album("5", volume=2)
    tracks = [make_track(track_id="1", albums=[album]), make_track(track_id="2", albums=[album])]
    full = make_album("5", volume=2)
    full.volumes = [[make_track(track_id="1")], [make_track(track_id="2")]]  # type: ignore[attr-defined]
    dl_client.responses["albums_with_tracks"] = full

    downloader.prepare_track_numbers(tracks)
    downloader.prepare_track_numbers(tracks)

    assert dl_client.call_count("albums_with_tracks") == 1
    assert downloader._global_numbers == {"1": 1, "2": 2}


def test_build_track_numbers_empty_without_volumes() -> None:
    """Без volumes нумерация не нужна."""
    assert build_track_numbers(make_album()) == {}


def test_build_track_numbers_offsets_by_volume() -> None:
    """Номера сквозные: второй том продолжается с конца первого."""
    album = make_album("9")
    album.volumes = [  # type: ignore[attr-defined]
        [make_track(track_id="a"), make_track(track_id="b")],
        [make_track(track_id="c")],
    ]
    assert build_track_numbers(album) == {"a": 1, "b": 2, "c": 3}


# --------------------------------------------------------------------------- #
#  album_tracks / artist_albums / фильтры
# --------------------------------------------------------------------------- #


def test_album_tracks_reads_volumes(downloader: TrackDownloader, dl_client: FakeClient) -> None:
    """В yandex-music 3.x треки альбома лежат в volumes."""
    album = make_album("9")
    full = make_album("9")
    full.volumes = [[make_track(track_id="1")], [make_track(track_id="2")]]  # type: ignore[attr-defined]
    dl_client.responses["albums_with_tracks"] = full

    tracks = downloader.album_tracks(album)
    assert [t.id for t in tracks] == ["1", "2"]
    assert downloader._global_numbers == {"1": 1, "2": 2}


def test_album_tracks_raises_when_album_missing(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """albums_with_tracks вернул None → DownloadError."""
    dl_client.responses["albums_with_tracks"] = None
    with pytest.raises(DownloadError):
        downloader.album_tracks(make_album("9"))


def test_album_tracks_only_music_filter(
    dl_client: FakeClient, out_dir: Path, tmp_path: Path
) -> None:
    """--only-music отсеивает релизы с meta_type != music."""
    dl_client.responses["albums_with_tracks"] = make_album("9", meta_type="podcast")
    downloader = make_downloader(dl_client, out_dir, tmp_path / "covers", only_music=True)
    assert downloader.album_tracks(make_album("9"), apply_filters=True) == []


def test_album_tracks_stick_to_artist_filter(
    dl_client: FakeClient, out_dir: Path, tmp_path: Path
) -> None:
    """--stick-to-artist отсеивает сборники, где первый артист — не наш."""
    other = make_artist(artist_id=42, name="Other")
    dl_client.responses["albums_with_tracks"] = make_album(
        "9", artists=[other, make_artist(artist_id=1)]
    )
    downloader = make_downloader(dl_client, out_dir, tmp_path / "covers", stick_to_artist=True)
    assert downloader.album_tracks(make_album("9"), apply_filters=True, artist_id=1) == []


def test_album_tracks_stick_to_artist_keeps_own(
    dl_client: FakeClient, out_dir: Path, tmp_path: Path
) -> None:
    """Релиз, где наш артист первый, проходит фильтр."""
    full = make_album("9", artists=[make_artist(artist_id=1), make_artist(artist_id=42)])
    full.volumes = [[make_track(track_id="1")]]  # type: ignore[attr-defined]
    dl_client.responses["albums_with_tracks"] = full
    downloader = make_downloader(dl_client, out_dir, tmp_path / "covers", stick_to_artist=True)
    assert len(downloader.album_tracks(make_album("9"), apply_filters=True, artist_id=1)) == 1


def test_artist_albums_paginates_until_total(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """Пагинация идёт, пока не собран pager.total."""
    page1 = [make_album(f"a{i}") for i in range(3)]
    page2 = [make_album(f"b{i}") for i in range(2)]
    responses = iter([make_artist_albums(page1, total=5), make_artist_albums(page2, total=5)])
    dl_client.responses["artists_direct_albums"] = lambda *a, **kw: next(responses)

    albums = downloader.artist_albums(1)
    assert len(albums) == 5
    assert dl_client.call_count("artists_direct_albums") == 2


def test_artist_albums_stops_on_empty_page(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """Пустая страница останавливает цикл (нет бесконечного пагинирования)."""
    responses = iter(
        [make_artist_albums([make_album("a")], total=99), make_artist_albums([], total=99)]
    )
    dl_client.responses["artists_direct_albums"] = lambda *a, **kw: next(responses)
    assert len(downloader.artist_albums(1)) == 1


def test_artist_albums_without_pager_returns_first_page(
    downloader: TrackDownloader, dl_client: FakeClient
) -> None:
    """Без pager.total цикл не продолжается (§2.12 — тихая остановка на первой странице)."""
    result = make_artist_albums([make_album("a")])
    result.pager = None  # type: ignore[attr-defined]
    dl_client.responses["artists_direct_albums"] = result
    assert len(downloader.artist_albums(1)) == 1
    assert dl_client.call_count("artists_direct_albums") == 1


# --------------------------------------------------------------------------- #
#  Отчёты
# --------------------------------------------------------------------------- #


def test_save_unavailable_report_none_when_empty(downloader: TrackDownloader) -> None:
    """Нет недоступных треков — файла нет."""
    assert downloader.save_unavailable_report() is None


def test_save_unavailable_report_lists_tracks(downloader: TrackDownloader, out_dir: Path) -> None:
    """Отчёт содержит артиста, название, ID и альбом."""
    downloader.unavailable_tracks = [
        make_track(track_id="123", title="Gone", albums=[make_album("9", title="Album X")])
    ]
    path = downloader.save_unavailable_report()
    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "Artist One - Gone" in text
    assert "ID: 123" in text
    assert "Album X" in text


def test_save_tracks_list_marks_unavailable(out_dir: Path) -> None:
    """--list-only помечает недоступные треки и берёт артистов альбома."""
    album = make_album(
        "9", title="Album X", artists=[make_artist(artist_id=5, name="Album Artist")]
    )
    path = save_tracks_list(
        [
            make_track(track_id="1", title="Ok", albums=[album]),
            make_track(track_id="2", title="Bad", available=False, albums=[album]),
        ],
        str(out_dir),
    )
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "Album Artist - Ok"
    assert lines[1] == "🚫 Album Artist - Bad (НЕДОСТУПЕН)"


def test_save_tracks_list_falls_back_to_album_title(out_dir: Path) -> None:
    """У подкастов artists пустые — в список подставляется название релиза."""
    album = make_album("9", title="Podcast EP", artists=[])
    track = make_track(track_id="1", title="Episode", artists=[], albums=[album])
    lines = save_tracks_list([track], str(out_dir)).read_text(encoding="utf-8").splitlines()
    assert lines == ["Podcast EP - Episode"]


# --------------------------------------------------------------------------- #
#  Прочие ветки
# --------------------------------------------------------------------------- #


def test_pager_total_accepts_string(dl_client: FakeClient, downloader: TrackDownloader) -> None:
    """API отдаёт pager.total строкой — сравнение не должно падать."""
    result = make_artist_albums([make_album("a")])
    result.pager = make_pager(total="1")  # type: ignore[attr-defined]
    result.pager.total = 1  # type: ignore[attr-defined]
    dl_client.responses["artists_direct_albums"] = result
    assert len(downloader.artist_albums(1)) == 1
