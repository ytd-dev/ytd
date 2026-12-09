"""
Тесты этапа v0.0.4 (Этап 2): архив скачиваний --download-archive, конфиг
~/.ymd/config.ini (--config/--no-config), пакетный режим --batch-file и
генерация плейлиста --write-m3u.

Всё офлайн: клиент — FakeClient, сеть и subprocess заблокированы conftest.
"""

from collections.abc import Callable
from pathlib import Path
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
    write_bytes,
)
from yandex_music import Album

from ymd.cli.main import EXIT_ERROR, EXIT_SUCCESS, main
from ymd.cli.parser import create_parser, parse_args
from ymd.config import AppConfig
from ymd.core.archive import DownloadArchive, normalize_track_id
from ymd.core.converter import AudioConverter
from ymd.core.downloader import STATUS_SKIPPED, TrackDownloader
from ymd.metadata.covers import CoverDownloader
from ymd.metadata.lyrics import LyricsDownloader

# --------------------------------------------------------------------------- #
#  Фикстуры (офлайн-заглушки, как в test_downloader.py)
# --------------------------------------------------------------------------- #


@pytest.fixture
def audio_request() -> FakeRequest:
    """Request-заглушка: тело аудио — синтетический MP3 (читает mutagen)."""
    return FakeRequest(handler=mp3_bytes())


@pytest.fixture
def dl_client(audio_request: FakeRequest) -> FakeClient:
    """Клиент с tracks_file_info и Request для скачивания."""
    client = FakeClient(request=audio_request)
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


@pytest.fixture
def make_downloader(dl_client: FakeClient, tmp_path: Path) -> Callable[..., TrackDownloader]:
    """Фабрика загрузчиков с отдельным out-каталогом на вызов."""

    counter = {"n": 0}

    def factory(**overrides: Any) -> TrackDownloader:
        counter["n"] += 1
        out_dir = tmp_path / f"out{counter['n']}"
        out_dir.mkdir(parents=True, exist_ok=True)
        return make_dl(dl_client, out_dir, tmp_path / f"covers{counter['n']}", **overrides)

    return factory


# --------------------------------------------------------------------------- #
#  1. DownloadArchive: чтение/запись, нормализация ID
# --------------------------------------------------------------------------- #


def test_normalize_track_id() -> None:
    assert normalize_track_id("123:456") == "123"
    assert normalize_track_id("789") == "789"
    assert normalize_track_id(42) == "42"
    assert normalize_track_id("  55  ") == "55"


def test_archive_reads_comments_blanks_and_both_forms(tmp_path: Path) -> None:
    path = tmp_path / "arch.txt"
    path.write_text(
        "# комментарий\n"
        "\n"
        "   \n"
        "ymd 111  # Artist One - One\n"
        "ymd 222:999  # Artist One - Two\n"
        "333\n"
        "ymd 444  # A # B\n",
        encoding="utf-8",
    )
    archive = DownloadArchive(path)
    assert archive.contains_id(111)
    assert archive.contains_id("222:999")
    assert archive.contains_id(333)
    assert archive.contains_id("444")
    assert not archive.contains_id(999)
    assert len(archive) == 4


def test_archive_add_appends_without_duplicates(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "dir" / "arch.txt"
    archive = DownloadArchive(path)
    track = make_track(track_id="123", title="One", cover_uri=None)

    archive.add(track, comment="Artist One - One")
    archive.add(track, comment="Artist One - One")  # дубликат игнорируется

    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines == ["ymd 123  # Artist One - One"]
    assert archive.contains_id("123")
    # перечитанный файл тоже отдаёт тот же ID
    assert DownloadArchive(path).contains_id(123)


def test_archive_add_bare_id_without_comment(tmp_path: Path) -> None:
    path = tmp_path / "arch.txt"
    archive = DownloadArchive(path)
    archive.add(make_track(track_id="7", cover_uri=None))
    assert path.read_text(encoding="utf-8") == "ymd 7\n"


# --------------------------------------------------------------------------- #
#  1. Архив в загрузчике: 0 запросов, запись только после успеха, dry-run
# --------------------------------------------------------------------------- #


def test_archive_skips_before_file_info(
    make_downloader, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Треки из архива пропускаются до tracks_file_info и до проверки диска."""
    arch = tmp_path / "arch.txt"
    arch.write_text("ymd 10994777\n", encoding="utf-8")
    downloader = make_downloader(download_archive=str(arch))

    done = make_track(track_id="10994777", title="Sapphire", cover_uri=None)
    fresh = make_track(track_id="11000001", title="Fresh", cover_uri=None)
    stats = downloader.download_tracks([done, fresh])

    assert downloader.client.call_count("tracks_file_info") == 1  # только для Fresh
    assert stats.skipped == 1
    assert stats.downloaded == 1
    assert "Пропущено (в архиве)" in capsys.readouterr().out


def test_archive_written_after_success_and_not_on_error(
    make_downloader, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arch = tmp_path / "arch.txt"
    downloader = make_downloader(download_archive=str(arch))

    good = make_track(track_id="10994777", title="Sapphire", cover_uri=None)
    broken = make_track(track_id="11000002", title="Broken", cover_uri=None)

    def file_info(track_id, **kw):
        if str(track_id) == "11000002":
            raise yandex_music.exceptions.NetworkError("boom")
        return make_file_info(track_id=str(track_id), client=downloader.client)

    downloader.client.responses["tracks_file_info"] = file_info
    downloader.download_tracks([good, broken])

    out = capsys.readouterr().out
    assert "Пропущено (в архиве)" not in out  # архив был пуст на старте
    text = arch.read_text(encoding="utf-8")
    assert "ymd 10994777" in text  # успешный трек записан
    assert "11000002" not in text  # упавший — не записан


def test_archive_read_only_in_dry_run(make_downloader, tmp_path: Path) -> None:
    """--dry-run читает архив (пропуск), но файл не создаёт и не изменяет."""
    arch = tmp_path / "arch.txt"
    arch.write_text("ymd 10994777\n", encoding="utf-8")
    before = arch.read_bytes()
    downloader = make_downloader(download_archive=str(arch))

    done = make_track(track_id="10994777", title="Sapphire", cover_uri=None)
    fresh = make_track(track_id="11000001", title="Fresh", cover_uri=None)
    results = downloader.plan_download([done, fresh])

    assert results[0].status == STATUS_SKIPPED
    assert results[1].status == "plan"
    assert arch.read_bytes() == before  # ни создания, ни изменения

    # отсутствующий архив в dry-run тоже не создаётся
    missing = tmp_path / "new-arch.txt"
    downloader2 = make_downloader(download_archive=str(missing))
    downloader2.plan_download([fresh])
    assert not missing.exists()


# --------------------------------------------------------------------------- #
#  2. config.ini: приоритеты, --config/--no-config, валидация, token
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def clean_token_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Переменная окружения не должна влиять на тесты разбора аргументов."""
    monkeypatch.delenv("YANDEX_MUSIC_TOKEN", raising=False)


def write_home_config(home: Path, text: str) -> Path:
    config_dir = home / ".ymd"
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / "config.ini"
    path.write_text(text, encoding="utf-8")
    return path


def test_default_config_ini_applied(fake_home: Path) -> None:
    write_home_config(fake_home, "[ymd]\nquality = 2\nskip_existing = true\n")
    _, config = parse_args(["--track-id", "1"])
    assert config.quality == 2
    assert config.skip_existing is True


def test_cli_wins_over_config_ini(fake_home: Path) -> None:
    write_home_config(fake_home, "[ymd]\nquality = 2\n")
    _, config = parse_args(["--track-id", "1", "-q", "0"])
    assert config.quality == 0  # встроенный default перекрывает конфиг... нет: CLI > конфиг


def test_defaults_lose_to_config(fake_home: Path) -> None:
    write_home_config(fake_home, "[ymd]\ntries = 7\ndelay = 0.5\n")
    _, config = parse_args(["--track-id", "1"])
    assert config.tries == 7
    assert config.delay == 0.5


def test_explicit_config_path(tmp_path: Path) -> None:
    path = tmp_path / "custom.ini"
    path.write_text("[ymd]\nquality = 320\noverwrite = yes\n", encoding="utf-8")
    _, config = parse_args(["--track-id", "1", f"--config={path}"])
    assert config.quality == 320
    assert config.overwrite is True


def test_explicit_config_missing_file_rc2(tmp_path: Path, capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_args(["--track-id", "1", "--config", str(tmp_path / "nope.ini")])
    assert exc.value.code == 2
    assert "не найден" in capsys.readouterr().err


def test_no_config_ignores_default(fake_home: Path) -> None:
    write_home_config(fake_home, "[ymd]\nquality = 320\n")
    _, config = parse_args(["--track-id", "1", "--no-config"])
    assert config.quality == 0


def test_no_config_and_config_together_rc2(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_args(["--track-id", "1", "--no-config", "--config", "x.ini"])
    assert exc.value.code == 2
    assert "--no-config" in capsys.readouterr().err


def test_invalid_quality_in_config_rc2(fake_home: Path, capsys) -> None:
    write_home_config(fake_home, "[ymd]\nquality = 7\n")
    with pytest.raises(SystemExit) as exc:
        parse_args(["--track-id", "1"])
    assert exc.value.code == 2
    assert "quality" in capsys.readouterr().err


def test_timeout_zero_in_config_rc2(fake_home: Path, capsys) -> None:
    write_home_config(fake_home, "[ymd]\ntimeout = 0\n")
    with pytest.raises(SystemExit) as exc:
        parse_args(["--track-id", "1"])
    assert exc.value.code == 2
    assert "timeout" in capsys.readouterr().err


def test_unknown_key_in_config_rc2(fake_home: Path, capsys) -> None:
    write_home_config(fake_home, "[ymd]\nmystery = 1\n")
    with pytest.raises(SystemExit) as exc:
        parse_args(["--track-id", "1"])
    assert exc.value.code == 2
    assert "mystery" in capsys.readouterr().err


def test_source_key_in_config_rc2(fake_home: Path, capsys) -> None:
    write_home_config(fake_home, "[ymd]\nurl = https://music.yandex.ru/album/1\n")
    with pytest.raises(SystemExit) as exc:
        parse_args([])
    assert exc.value.code == 2
    assert "источники" in capsys.readouterr().err.lower()


def test_token_key_ignored_with_warning(fake_home: Path, capsys) -> None:
    write_home_config(fake_home, "[ymd]\ntoken = SUPER-SECRET-VALUE\nquality = 1\n")
    _, config = parse_args(["--track-id", "1"])
    out = capsys.readouterr().out
    assert "WARNING" in out
    assert "SUPER-SECRET-VALUE" not in out
    assert config.token is None
    assert config.quality == 1  # остальные ключи продолжают работать


@pytest.mark.parametrize("key", ["skip-existing", "skip_existing"])
def test_dash_and_underscore_keys_equivalent(fake_home: Path, key: str) -> None:
    write_home_config(fake_home, f"[ymd]\n{key} = true\n")
    _, config = parse_args(["--track-id", "1"])
    assert config.skip_existing is True


def test_embed_cover_false_and_cli_override(fake_home: Path) -> None:
    write_home_config(fake_home, "[ymd]\nembed-cover = false\n")
    _, config = parse_args(["--track-id", "1"])
    assert config.embed_cover is False

    _, config2 = parse_args(["--track-id", "1", "--embed-cover"])
    assert config2.embed_cover is True


def test_proxy_with_percent_sign(fake_home: Path) -> None:
    """URL с '%' не должен ломать configparser (interpolation выключен)."""
    write_home_config(fake_home, "[ymd]\nproxy = socks5://127.0.0.1:100%\n")
    _, config = parse_args(["--track-id", "1"])
    assert config.proxy_url == "socks5://127.0.0.1:100%"


# --------------------------------------------------------------------------- #
#  3. --batch-file
# --------------------------------------------------------------------------- #


def read_links_via_parser(text: str, tmp_path: Path) -> list[str]:
    path = tmp_path / "links.txt"
    path.write_text(text, encoding="utf-8")
    from ymd.cli.main import _read_batch_links

    return _read_batch_links(str(path), create_parser())


def test_batch_file_bom_comments_and_hash_in_link(tmp_path: Path) -> None:
    links = read_links_via_parser(
        "\ufeff# комментарий\n"
        "\n"
        "   \n"
        "  # отступ и комментарий\n"
        "https://music.yandex.ru/album/1193829\n"
        "https://music.yandex.ru/users/u/playlists/likes#fragment\n",
        tmp_path,
    )
    assert links == [
        "https://music.yandex.ru/album/1193829",
        "https://music.yandex.ru/users/u/playlists/likes#fragment",
    ]


def test_batch_file_missing_and_empty_rc2(tmp_path: Path, capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--batch-file", str(tmp_path / "nope.txt")])
    assert exc.value.code == 2
    assert "не найден" in capsys.readouterr().err

    empty = tmp_path / "empty.txt"
    empty.write_text("# только комментарии\n\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["--batch-file", str(empty)])
    assert exc.value.code == 2
    assert "нет ни одной ссылки" in capsys.readouterr().err


@pytest.fixture
def batch_client(monkeypatch: pytest.MonkeyPatch, dl_client: FakeClient) -> FakeClient:
    """Два альбома: 1193829 валидный (2 трека), 2222222 — «не найден»."""
    album_one = make_album("1193829", title="Album One")
    t1 = make_track(track_id="1", title="One", albums=[album_one], cover_uri=None)
    t2 = make_track(track_id="2", title="Two", albums=[album_one], cover_uri=None)
    full_one = Album(id=1193829, title="Album One", artists=[t1.artists[0]], volumes=[[t1, t2]])

    def albums(ids):
        return [
            make_album("1193829", title="Album One") if str(i) == "1193829" else None for i in ids
        ]

    monkeypatch.setattr("ymd.cli.main.create_client_from_config", lambda _config: dl_client)
    dl_client.responses["albums"] = albums
    dl_client.responses["albums_with_tracks"] = full_one
    return dl_client


def test_batch_single_client_continues_after_error(
    batch_client: FakeClient, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Битая ссылка не прерывает прогон: остальные обрабатываются тем же Client."""
    out_dir = tmp_path / "out"
    links = tmp_path / "links.txt"
    links.write_text(
        "https://music.yandex.ru/album/1193829\nhttps://music.yandex.ru/album/2222222\n",
        encoding="utf-8",
    )

    rc = main(["--batch-file", str(links), "--dir", str(out_dir)])

    out = capsys.readouterr().out
    assert rc == EXIT_ERROR  # была ошибка одной ссылки
    assert "ОШИБКА" in out or "Ошибка на ссылке" in out
    assert "[1/2]" in out and "[2/2]" in out
    assert "Скачано: 2" in out
    # один общий клиент: albums вызывался для обеих ссылок
    assert batch_client.call_count("albums") == 2
    # второй трек реально скачан
    assert len(list(out_dir.rglob("*.mp3"))) == 2


def test_batch_dry_run_writes_nothing(
    batch_client: FakeClient, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir = tmp_path / "out"
    links = tmp_path / "links.txt"
    links.write_text("https://music.yandex.ru/album/1193829\n", encoding="utf-8")

    rc = main(["--batch-file", str(links), "--dry-run", "--dir", str(out_dir)])

    out = capsys.readouterr().out
    assert rc == EXIT_SUCCESS
    assert "ПЛАН" in out
    assert "К скачиванию: 2" in out
    assert batch_client.call_count("tracks_file_info") == 0
    assert not out_dir.exists() or list(out_dir.iterdir()) == []


def test_batch_list_only_single_combined_file(
    batch_client: FakeClient, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir = tmp_path / "out"
    links = tmp_path / "links.txt"
    links.write_text("https://music.yandex.ru/album/1193829\n", encoding="utf-8")

    rc = main(["--batch-file", str(links), "--list-only", "--dir", str(out_dir)])

    assert rc == EXIT_SUCCESS
    files = list(out_dir.glob("tracks_list_*.txt"))
    assert len(files) == 1  # один общий файл, без коллизий имён
    text = files[0].read_text(encoding="utf-8")
    assert "One" in text and "Two" in text


# --------------------------------------------------------------------------- #
#  4. --write-m3u
# --------------------------------------------------------------------------- #


def test_write_m3u_basic(make_downloader) -> None:
    downloader = make_downloader(write_m3u=True)
    t1 = make_track(track_id="1", title="One", cover_uri=None, duration_ms=251_270)
    t2 = make_track(track_id="2", title="Two", cover_uri=None, duration_ms=0)
    downloader.download_tracks([t1, t2])

    out = Path(downloader.config.output_dir)
    m3u = downloader.write_source_m3u("My List")
    assert m3u is not None
    # плоский шаблон «{artists} - {title}": все файлы в out → m3u рядом с ними
    assert m3u.parent == out
    lines = m3u.read_text(encoding="utf-8").splitlines()

    assert lines[0] == "#EXTM3U"
    assert "#EXTINF:251,Artist One - One" in lines
    assert "#EXTINF:-1,Artist One - Two" in lines  # неизвестная длительность → -1
    # порядок источника сохраняется, путь относительный с прямыми слэшами
    assert lines[2] == "Artist One - One.mp3"
    assert lines[4] == "Artist One - Two.mp3"
    assert "\\" not in "\n".join(lines)


def test_write_m3u_includes_skip_existing(make_downloader) -> None:
    downloader = make_downloader(write_m3u=True, skip_existing=True)
    out = Path(downloader.config.output_dir)

    track = make_track(track_id="1", title="One", cover_uri=None)
    # файл уже на диске — трек будет пропущен, но в m3u должен войти
    write_bytes(out / "Artist One - One.mp3", mp3_bytes())

    downloader.download_tracks([track])
    m3u = downloader.write_source_m3u("Skipped")

    assert m3u is not None
    text = m3u.read_text(encoding="utf-8")
    assert "#EXTINF:" in text
    assert "Artist One - One.mp3" in text


def test_write_m3u_multiple_dirs_goes_to_root(make_downloader) -> None:
    downloader = make_downloader(write_m3u=True, path_pattern="{album}/{title}")
    album_a = make_album("111", title="Album A")
    album_b = make_album("222", title="Album B")
    t1 = make_track(track_id="1", title="One", albums=[album_a], cover_uri=None)
    t2 = make_track(track_id="2", title="Two", albums=[album_b], cover_uri=None)
    downloader.download_tracks([t1, t2])

    m3u = downloader.write_source_m3u("Spread")
    assert m3u is not None
    assert m3u.parent == Path(downloader.config.output_dir)  # разнос по папкам → корень
    text = m3u.read_text(encoding="utf-8")
    assert "Album A/One.mp3" in text
    assert "Album B/Two.mp3" in text


def test_write_m3u_not_created_when_nothing_downloaded(make_downloader) -> None:
    downloader = make_downloader(write_m3u=True)
    unavailable = make_track(track_id="1", title="One", cover_uri=None, available=False)
    downloader.download_tracks([unavailable])

    assert downloader.write_source_m3u("Empty") is None
    assert not list(Path(downloader.config.output_dir).rglob("*.m3u8"))


def test_m3u_not_created_on_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dl_client: FakeClient
) -> None:
    album = make_album("1193829", title="Album X")
    t1 = make_track(track_id="1", title="One", albums=[album], cover_uri=None)
    full = Album(id=1193829, title="Album X", artists=[t1.artists[0]], volumes=[[t1]])
    dl_client.responses["albums"] = [album]
    dl_client.responses["albums_with_tracks"] = full
    monkeypatch.setattr("ymd.cli.main.create_client_from_config", lambda _config: dl_client)

    out_dir = tmp_path / "out"
    rc = main(["--album-id", "1193829", "--dry-run", "--write-m3u", "--dir", str(out_dir)])

    assert rc == EXIT_SUCCESS
    assert dl_client.call_count("tracks_file_info") == 0
    assert not list(tmp_path.rglob("*.m3u8"))
