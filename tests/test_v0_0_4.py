"""
Тесты этапа v0.0.4: зависимости и encraw, фоллбэк чужого likes, обогащение
метаданных подкастов, предупреждение о размере обложки, округление битрейтов
в --recheck и режим предпросмотра --dry-run.

Всё офлайн: клиент — FakeClient, сеть и subprocess заблокированы conftest.
"""

import struct
from pathlib import Path
from typing import Any

import pytest
import yandex_music.exceptions
from factories import (
    FakeClient,
    FakeRequest,
    flac_bytes,
    make_album,
    make_artist,
    make_playlist,
    make_track,
    make_track_short,
    make_tracks_list,
    mp3_bytes,
    write_bytes,
)
from yandex_music import Album, FileInfo

from ymd.api.resolver import LinkResolver
from ymd.cli.main import EXIT_SUCCESS, main
from ymd.cli.parser import parse_args
from ymd.core.downloader import (
    STATUS_ERROR,
    STATUS_PLAN,
    STATUS_UNAVAILABLE,
    TrackDownloader,
    recheck_bitrates,
    snap_bitrate,
)
from ymd.exceptions import DownloadError, ResolveError
from ymd.filesystem.paths import SourceType
from ymd.metadata.covers import CoverDownloader, _parse_image_dimensions

# --------------------------------------------------------------------------- #
#  1. Зависимости и encraw
# --------------------------------------------------------------------------- #


def test_pyproject_requires_yandex_music_323_and_extras() -> None:
    """Нижняя граница yandex-music>=3.2.3; extras proxy и crypto сохранены/добавлены."""
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert "yandex-music>=3.2.3" in text
    assert 'proxy = ["pysocks>=1.7.1"]' in text
    assert 'crypto = ["cryptography>=41.0"]' in text


def _encraw_client(fake_client: FakeClient, handler: Any) -> None:
    """tracks_file_info с потоком encraw (ключ задан) и указанный исход загрузки."""
    from yandex_music import FileDownloadInfo

    info = FileDownloadInfo(
        track_id="10994777",
        quality="hq",
        codec="aac",
        bitrate=192,
        transport="encraw",
        url="https://example.invalid/enc",
        urls=["https://example.invalid/enc"],
        key="00" * 16,
        client=fake_client,
    )
    fake_client.responses["tracks_file_info"] = FileInfo(download_info=info)
    fake_client.request.handler = handler


def test_encraw_missing_crypto_gives_download_error(
    downloader_for: Any, fake_client: FakeClient
) -> None:
    """Отсутствие cryptography при encraw → понятный DownloadError с подсказкой."""
    _encraw_client(
        fake_client,
        yandex_music.exceptions.YandexMusicError(
            'Decryption requires cryptography: pip install "yandex-music[crypto]"'
        ),
    )
    downloader = downloader_for()

    with pytest.raises(DownloadError) as exc:
        downloader.download_track(make_track())

    assert 'pip install "ymd[crypto]"' in str(exc.value)
    assert "cryptography" in str(exc.value)


def test_encraw_other_errors_stay_track_error(downloader_for: Any, fake_client: FakeClient) -> None:
    """Обычный сетевой сбой при encraw не превращается в DownloadError про crypto."""
    _encraw_client(fake_client, yandex_music.exceptions.NetworkError("connection reset"))
    downloader = downloader_for()

    result = downloader.download_track(make_track())

    assert result.status == STATUS_ERROR
    assert "crypto" not in result.message.lower()


# --------------------------------------------------------------------------- #
#  2. Фоллбэк чужого users/<login>/playlists/likes на kind=3
# --------------------------------------------------------------------------- #


@pytest.fixture
def resolver(fake_client: FakeClient) -> LinkResolver:
    return LinkResolver(fake_client)


def test_foreign_likes_fallback_kind3(
    resolver: LinkResolver, fake_client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    """Старый маршрут kind=3 сработал → Playlist как SourceType.PLAYLIST + INFO."""
    playlist = make_playlist(kind="3", title="Мне нравится ivan")
    fake_client.responses["users_playlists"] = playlist

    resolved = resolver.resolve_source("https://music.yandex.ru/users/ivan/playlists/likes")

    assert resolved.source is playlist
    assert resolved.source_type == SourceType.PLAYLIST
    assert fake_client.args_of("users_playlists")[0] == 3
    assert fake_client.kwargs_of("users_playlists") == {"user_id": "ivan"}
    assert "users_likes_tracks" not in fake_client.names()
    assert "INFO" in capsys.readouterr().out


@pytest.mark.parametrize(
    "failure",
    [
        yandex_music.exceptions.NotFoundError("not found"),
        yandex_music.exceptions.UnauthorizedError("no auth"),
        None,  # пустой ответ API
    ],
)
def test_foreign_likes_fallback_failure_raises_with_hint(
    resolver: LinkResolver,
    fake_client: FakeClient,
    failure: Any,
) -> None:
    """kind=3 не сработал → прежний ResolveError с подсказкой lk.<uuid> и …/playlists/3."""
    fake_client.responses["users_playlists"] = failure

    with pytest.raises(ResolveError) as exc:
        resolver.resolve_source("https://music.yandex.ru/users/ivan/playlists/likes")

    message = str(exc.value)
    assert "lk." in message
    assert "playlists/3" in message
    assert "users_likes_tracks" not in fake_client.names()


def test_own_likes_path_unchanged(resolver: LinkResolver, fake_client: FakeClient) -> None:
    """Собственный аккаунт: старый маршрут kind=3 не пробуется, поведение прежнее."""
    fake_client.responses["users_playlists_list"] = [make_playlist()]
    fake_client.responses["users_likes_tracks"] = make_tracks_list([make_track_short("11", "1")])
    fake_client.responses["tracks"] = lambda ids: [make_track(track_id=i) for i in ids]

    resolved = resolver.resolve_source("https://music.yandex.ru/users/mylogin/playlists/likes")

    assert len(resolved.source) == 1
    assert "users_playlists" not in fake_client.names()


# --------------------------------------------------------------------------- #
#  3. Обогащение метаданных подкастов/аудиокниг
# --------------------------------------------------------------------------- #


def _podcast_track(album_id: str, track_id: str) -> Any:
    """Трек «из листинга артиста»: альбом без year/genre."""
    album = make_album(album_id, title="Podcast Show", year=None, genre=None)
    return make_track(track_id=track_id, title=f"Episode {track_id}", albums=[album])


def test_enrich_one_request_per_album_id(downloader_for: Any, fake_client: FakeClient) -> None:
    """100 выпусков одного подкаста → 1 запрос client.albums(); метаданные дополнены."""
    tracks = [_podcast_track("555", str(i)) for i in range(100)]
    fake_client.responses["albums"] = [make_album("555", year=2020, genre="podcast")]
    downloader = downloader_for()

    patched = downloader.enrich_album_metadata(tracks)

    assert patched == 100
    assert fake_client.call_count("albums") == 1
    assert tracks[0].albums[0].year == 2020
    assert tracks[0].albums[0].genre == "podcast"

    # повторный вызов по тем же трекам — без новых запросов (кэш по album_id)
    downloader.enrich_album_metadata(tracks[:10])
    assert fake_client.call_count("albums") == 1


def test_enrich_skips_complete_albums(downloader_for: Any, fake_client: FakeClient) -> None:
    """Альбомы с заполненными year/genre не требуют обогащения вовсе."""
    album = make_album("777", year=2021, genre="rock")
    tracks = [make_track(track_id="1", albums=[album])]
    downloader = downloader_for()

    patched = downloader.enrich_album_metadata(tracks)

    assert patched == 0
    assert "albums" not in fake_client.names()


def test_enrich_network_error_does_not_break(
    downloader_for: Any, fake_client: FakeClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Сбой сети при обогащении — WARNING и продолжение с исходным объектом."""
    tracks = [_podcast_track("555", "1"), _podcast_track("555", "2")]
    fake_client.responses["albums"] = yandex_music.exceptions.NetworkError("boom")
    downloader = downloader_for()

    with caplog.at_level("WARNING", logger="ymd.core.downloader"):
        patched = downloader.enrich_album_metadata(tracks)

    assert patched == 0
    assert tracks[0].albums[0].year is None
    assert any("обогащ" in record.message.lower() for record in caplog.records)
    # неудача закеширована: повторного запроса нет
    downloader.enrich_album_metadata(tracks)
    assert fake_client.call_count("albums") == 1


def test_download_tracks_enriches_before_download(
    downloader_for: Any, fake_client: FakeClient
) -> None:
    """download_tracks вызывает обогащение до скачивания (батч одним запросом)."""
    track = _podcast_track("555", "1")
    track.available = False  # быстрый конец: трек «недоступен», закачки нет
    fake_client.responses["albums"] = [make_album("555", year=2020, genre="podcast")]
    downloader = downloader_for()

    stats = downloader.download_tracks([track])

    assert fake_client.call_count("albums") == 1
    assert stats.unavailable == 1


# --------------------------------------------------------------------------- #
#  4. Обложка: парсер размеров и предупреждение о родном размере
# --------------------------------------------------------------------------- #


def png_with_size(width: int, height: int) -> bytes:
    """Синтетический PNG: сигнатура + чанк IHDR с заданными размерами."""
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x02\x00\x00\x00"
    )


def jpeg_with_sof(marker: int, width: int, height: int) -> bytes:
    """Синтетический JPEG: SOI + APP0 + SOF-маркер с размерами кадра."""
    sof_payload = struct.pack(">H", 19) + struct.pack(">B", 8) + struct.pack(">HH", height, width)
    sof_payload += b"\x00" * 10  # хвост сегмента (на длину не влияет)
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9
    return b"\xff\xd8" + app0 + bytes([0xFF, marker]) + sof_payload


def jpeg_with_dht_before_sof(width: int, height: int) -> bytes:
    """JPEG, у которого перед SOF0 стоит DHT (пропускается парсером)."""
    sof = jpeg_with_sof(0xC0, width, height)
    dht = b"\xff\xc4" + struct.pack(">H", 4) + b"\x00" * 2
    return b"\xff\xd8" + dht + sof[2:]


def test_parse_png_dimensions() -> None:
    assert _parse_image_dimensions(png_with_size(300, 200)) == (300, 200)
    assert _parse_image_dimensions(png_with_size(1000, 1000)) == (1000, 1000)


def test_parse_jpeg_dimensions_sof0_and_sof2() -> None:
    assert _parse_image_dimensions(jpeg_with_sof(0xC0, 640, 480)) == (640, 480)
    assert _parse_image_dimensions(jpeg_with_sof(0xC2, 1200, 800)) == (1200, 800)


def test_parse_jpeg_skips_dht() -> None:
    assert _parse_image_dimensions(jpeg_with_dht_before_sof(600, 400)) == (600, 400)


def test_parse_dimensions_unrecognized_or_truncated() -> None:
    assert _parse_image_dimensions(b"") is None
    assert _parse_image_dimensions(b"GIF89a" + b"\x00" * 20) is None
    assert _parse_image_dimensions(b"\x89PNG\r\n\x1a\n" + b"\x00" * 6) is None  # обрезан
    assert _parse_image_dimensions(b"\xff\xd8\xff\xc0\x00") is None  # обрезанный SOF


def _cover_client(handler: Any) -> tuple[FakeClient, FakeRequest]:
    request = FakeRequest(handler)
    return FakeClient(request=request), request


def test_cover_native_size_warning_once_per_uri(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Картинка меньше запрошенной: предупреждение ровно одно на cover_uri (альбом)."""
    client, _ = _cover_client(png_with_size(300, 300))
    downloader = CoverDownloader(client, cache_dir=tmp_path / "cache")
    t1 = make_track(track_id="1", cover_uri="avatars/x/album-1/%%", client=client)
    t2 = make_track(track_id="2", cover_uri="avatars/x/album-1/%%", client=client)

    downloader.download_cover(t1, size="600x600")
    downloader.download_cover(t2, size="600x600")

    out = capsys.readouterr().out
    assert out.count("⚠️ Обложка") == 1
    assert "максимум 300x300 (запрошено 600x600)" in out


def test_cover_warning_from_disk_cache_not_duplicated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Новый запуск (дисковый кэш): предупреждение снова одно, а не на каждый трек."""
    client, _ = _cover_client(png_with_size(300, 300))
    cache = tmp_path / "cache"
    CoverDownloader(client, cache_dir=cache).download_cover(
        make_track(track_id="1", cover_uri="avatars/x/album-1/%%", client=client), size="600x600"
    )
    capsys.readouterr()  # предупреждение первого прогона не учитываем

    fresh = CoverDownloader(client, cache_dir=cache)
    t1 = make_track(track_id="1", cover_uri="avatars/x/album-1/%%", client=client)
    t2 = make_track(track_id="2", cover_uri="avatars/x/album-1/%%", client=client)
    fresh.download_cover(t1, size="600x600")
    fresh.download_cover(t2, size="600x600")

    out = capsys.readouterr().out
    assert out.count("⚠️ Обложка") == 1


def test_cover_no_warning_for_original_or_large_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """'original' и источник больше запрошенного — без предупреждения."""
    client, _ = _cover_client(png_with_size(1000, 1000))
    downloader = CoverDownloader(client, cache_dir=tmp_path / "cache")
    track = make_track(cover_uri="avatars/x/%%", client=client)

    downloader.download_cover(track, size="orig")
    downloader.download_cover(
        make_track(track_id="2", cover_uri="avatars/y/%%", client=client), size="600x600"
    )

    assert "⚠️ Обложка" not in capsys.readouterr().out


# --------------------------------------------------------------------------- #
#  5. Округление битрейтов в --recheck и --raw-bitrates
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (64, 64),
        (65, 64),  # AAC-«шум» схлопывается в ~64
        (66, 64),
        (192, 192),
        (193, 192),
        (195, 192),
        (100, 96),  # ближайший узел — 96 (отклонение 4%)
        (11, 11),  # до 32 слишком далеко — не округляем
        (0, 0),
        (-1, -1),
    ],
)
def test_snap_bitrate(raw: int, expected: int) -> None:
    assert snap_bitrate(raw) == expected


def test_recheck_snaps_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_bytes(tmp_path / "a.mp3", mp3_bytes())
    monkeypatch.setattr("ymd.core.downloader.probe_bitrate", lambda _file: 66)

    groups = recheck_bitrates(str(tmp_path))

    assert set(groups) == {64}


def test_recheck_raw_bitrates_keeps_exact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_bytes(tmp_path / "a.mp3", mp3_bytes())
    monkeypatch.setattr("ymd.core.downloader.probe_bitrate", lambda _file: 66)

    groups = recheck_bitrates(str(tmp_path), raw=True)

    assert set(groups) == {66}


def test_recheck_flac_not_snapped_to_lossy_grid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lossless (.flac) не прижимается к lossy-сетке: значение остаётся точным."""
    write_bytes(tmp_path / "a.flac", flac_bytes())
    write_bytes(tmp_path / "b.mp3", mp3_bytes())
    monkeypatch.setattr("ymd.core.downloader.probe_bitrate", lambda _file: 331)

    groups = recheck_bitrates(str(tmp_path))

    # 331 для .flac остаётся 331; .mp3 331 → 320 (отклонение 3,4%)
    assert set(groups) == {331, 320}
    assert groups[331][0].suffix == ".flac"


# --------------------------------------------------------------------------- #
#  6. --dry-run: предпросмотр путей
# --------------------------------------------------------------------------- #


@pytest.fixture
def stub_client(monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    """create_client_from_config возвращает заглушку (без токена и сети)."""
    client = FakeClient()
    monkeypatch.setattr("ymd.cli.main.create_client_from_config", lambda _config: client)
    return client


def test_dry_run_flag_maps_to_config() -> None:
    _parser, config = parse_args(["--track-id", "1", "--dry-run"])
    assert config.dry_run is True

    _parser, config = parse_args(["--recheck", "--raw-bitrates"])
    assert config.raw_bitrates is True
    assert config.recheck is True


def test_raw_bitrates_requires_recheck(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--track-id", "1", "--raw-bitrates"])
    assert exc.value.code == 2
    assert "--raw-bitrates" in capsys.readouterr().err


def _dry_run_album(stub_client: FakeClient) -> Album:
    """Альбом с тремя треками: One и Three доступны, Two — нет."""
    album = make_album("1193829", title="Album X")
    t1 = make_track(track_id="1", title="One", albums=[album])
    t2 = make_track(track_id="2", title="Two", albums=[album], available=False)
    t3 = make_track(track_id="3", title="Three", albums=[album])
    full = Album(
        id=1193829,
        title="Album X",
        artists=[make_artist()],
        volumes=[[t1, t2, t3]],
    )
    stub_client.responses["albums"] = [album]
    stub_client.responses["albums_with_tracks"] = full
    return full


def test_main_dry_run_prints_plan_without_writes(
    tmp_path: Path, stub_client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    _dry_run_album(stub_client)
    out = tmp_path / "out"

    rc = main(["--album-id", "1193829", "--dry-run", "--dir", str(out)])

    assert rc == EXIT_SUCCESS
    # ни tracks_file_info, ни скачиваний, ни записи на диск
    assert "tracks_file_info" not in stub_client.names()
    assert not out.exists() or list(out.iterdir()) == []
    text = capsys.readouterr().out
    assert "Скачал бы" in text
    assert "Недоступен" in text
    assert "К скачиванию: 2" in text
    assert "Недоступно: 1" in text
    # нумерация треков применена (дефолтный шаблон альбома)
    assert "01 Artist One - One" in text


def test_main_dry_run_skip_existing(
    tmp_path: Path, stub_client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    _dry_run_album(stub_client)
    out = tmp_path / "out"
    out.mkdir()
    write_bytes(out / "One.mp3", mp3_bytes(frames=1))

    rc = main(
        [
            "--album-id",
            "1193829",
            "--dry-run",
            "--skip-existing",
            "--path-pattern",
            "{title}",
            "--dir",
            str(out),
        ]
    )

    assert rc == EXIT_SUCCESS
    text = capsys.readouterr().out
    assert "Пропустил бы (уже существует): One.mp3" in text
    assert "Скачал бы: Two" not in text  # Two недоступен
    assert "Скачал бы: Three" in text
    # nothing written: только тот файл, что тест создал сам
    assert sorted(p.name for p in out.iterdir()) == ["One.mp3"]


def test_main_dry_run_save_unavailable_writes_nothing(
    tmp_path: Path, stub_client: FakeClient
) -> None:
    """--dry-run не пишет отчёты даже с --save-unavailable (rc=0)."""
    _dry_run_album(stub_client)
    out = tmp_path / "out"

    rc = main(["--album-id", "1193829", "--dry-run", "--save-unavailable", "--dir", str(out)])

    assert rc == EXIT_SUCCESS
    assert not out.exists() or list(out.iterdir()) == []


def test_plan_download_statuses(downloader_for: Any, fake_client: FakeClient) -> None:
    """plan_download: статусы plan/skipped/unavailable без calls в tracks_file_info."""
    album = make_album("555", title="Podcast Show", year=None, genre=None)
    t1 = make_track(track_id="1", title="One", albums=[album])
    t2 = make_track(track_id="2", title="Two", albums=[album], available=False)
    downloader = downloader_for(path_pattern="{title}")

    results = downloader.plan_download([t1, t2])

    assert [r.status for r in results] == [STATUS_PLAN, STATUS_UNAVAILABLE]
    assert "tracks_file_info" not in fake_client.names()


# --------------------------------------------------------------------------- #
#  Обратная совместимость: --list-only не сломан
# --------------------------------------------------------------------------- #


def test_list_only_still_writes_tracks_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stub_client: FakeClient
) -> None:
    """--list-only печатает/сохраняет список как раньше (формат не ломаем)."""
    from ymd.api.resolver import ResolvedSource
    from ymd.core.downloader import save_tracks_list  # noqa: F401  (проверка импорта)

    class _StubDownloader(TrackDownloader):
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass  # не инициализируем клиент

    _dry_run_album(stub_client)
    monkeypatch.setattr("ymd.cli.main.TrackDownloader", _StubDownloader)
    monkeypatch.setattr(
        "ymd.cli.main._resolve_source",
        lambda _c, _cl: ResolvedSource(
            stub_client.responses["albums_with_tracks"], SourceType.ALBUM
        ),
    )
    # collect_tracks для Album вызывает downloader.album_tracks — подменяем
    monkeypatch.setattr(
        _StubDownloader,
        "album_tracks",
        lambda self, album, apply_filters=False, artist_id=None: list(
            stub_client.responses["albums_with_tracks"].volumes[0]
        ),
    )

    rc = main(["--album-id", "1193829", "--list-only", "--dir", str(tmp_path)])

    assert rc == EXIT_SUCCESS
    files = list(tmp_path.glob("tracks_list_*.txt"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "One" in text and "🚫" in text  # второй трек помечен как недоступный
