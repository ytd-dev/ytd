"""
Регрессионные тесты исправлений по итогам повторного код-ревью (v0.0.4).

Каждый блок соответствует пункту правок:
  1. --write-m3u: пути относительны каталога .m3u8, архивные треки,
     дедупликация одноимённых плейлистов, переносы строк в подписях;
  2. TrackShort без метаданных: ошибка одного трека вместо AttributeError;
  3. --batch-file + --recheck: recheck выполняется; dry-run даёт статистику;
  4. Токен: fchmod 0600 ДО записи; Retry-After 'inf'/'nan' не принимаются;
  5. Архив: FileSystemError при добавлении не роняет прогон;
  6. config.ini: явное чтение, пустые опциональные ключи, '--config ""',
     --help/--version не читают конфиг;
  7. --save-unavailable: clear=True между ссылками пакета; при сбое — данные
     не теряются;
  8. Отчёты (список/битрейты): сбой записи → типизированная ошибка;
  9. JPEG-парсер: серия 0xFF перед SOF, EOI/SOS обрывают поиск;
 10. Каталог кэша обложек создаётся лениво (test_metadata.py::test_cache_dir_created);
 11. Мелочи: кап битрейта --force-mp3, getattr в тегах, унификация
     RateLimitError, FFMPEG_TIMEOUT, _stem_key (регистр на Windows).

Внешнее ревью v2: POSIX-гейт проверок прав в тесте токена; мусор перед SOF
в JPEG-парсере; '~' в dir/download-archive/batch-file (config.ini и CLI);
пустой 'dir =' в конфиге — ошибка; '--no-config --config ""' — конфликт;
каталоги с аудио-суффиксом в --recheck; \xa9ART только при исполнителях;
кап битрейта AAC при --force-mp3; casefold-ключ дедупа .m3u8 на Windows.

Сеть и subprocess заблокированы автофикстурами conftest.py.
"""

import os
import stat
import struct
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from factories import (
    FakeClient,
    FakeRequest,
    fake_ffmpeg_binary,
    m4a_bytes,
    make_album,
    make_config,
    make_file_info,
    make_track,
    mp3_bytes,
    write_bytes,
)
from yandex_music import Album

from ymd.api.client import RateLimitError as ClientRateLimitError
from ymd.api.client import _parse_retry_after, _save_token_to_user_env
from ymd.cli.main import EXIT_SUCCESS, main
from ymd.cli.parser import parse_args
from ymd.config import AppConfig
from ymd.core.archive import DownloadArchive
from ymd.core.converter import FFMPEG_TIMEOUT, AudioConverter
from ymd.core.downloader import (
    STATUS_ERROR,
    STATUS_SKIPPED,
    TrackDownloader,
    recheck_bitrates,
    save_tracks_list,
    write_bitrate_report,
)
from ymd.core.quality import DownloadQuality, decide_quality
from ymd.exceptions import FileSystemError
from ymd.metadata.covers import CoverDownloader, _parse_image_dimensions
from ymd.metadata.lyrics import LyricsDownloader
from ymd.metadata.tags import TagWriter

# --------------------------------------------------------------------------- #
#  Фикстуры модуля
# --------------------------------------------------------------------------- #


@pytest.fixture
def dl_client() -> FakeClient:
    """Клиент с tracks_file_info (MP3 320) и Request, отдающим байты аудио."""
    client = FakeClient(request=FakeRequest(handler=mp3_bytes()))
    client.responses["tracks_file_info"] = lambda track_id, **kw: make_file_info(
        track_id=track_id, client=client
    )
    return client


@pytest.fixture
def make_dl(dl_client: FakeClient, tmp_path: Path) -> Callable[..., TrackDownloader]:
    """Фабрика загрузчиков с отдельным out-каталогом на вызов."""
    counter = {"n": 0}

    def factory(**overrides: Any) -> TrackDownloader:
        counter["n"] += 1
        out_dir = tmp_path / f"out{counter['n']}"
        out_dir.mkdir(parents=True, exist_ok=True)
        overrides.setdefault("path_pattern", "{artists} - {title}")
        config: AppConfig = make_config(output_dir=str(out_dir), **overrides)
        return TrackDownloader(
            dl_client,
            config,
            cover_downloader=CoverDownloader(
                dl_client, cache_dir=tmp_path / f"covers{counter['n']}"
            ),
            lyrics_downloader=LyricsDownloader(dl_client),
            converter=AudioConverter(ffmpeg_path=fake_ffmpeg_binary(tmp_path / "bin")),
        )

    return factory


@pytest.fixture
def album_client(monkeypatch: pytest.MonkeyPatch, dl_client: FakeClient) -> FakeClient:
    """Один валидный альбом (1193829, 2 трека) для batch-тестов main()."""
    album_one = make_album("1193829", title="Album One")
    t1 = make_track(track_id="1", title="One", albums=[album_one], cover_uri=None)
    t2 = make_track(track_id="2", title="Two", albums=[album_one], cover_uri=None)
    full_one = Album(id=1193829, title="Album One", artists=[t1.artists[0]], volumes=[[t1, t2]])

    def albums(ids: Any) -> list[Any]:
        return [
            make_album("1193829", title="Album One") if str(i) == "1193829" else None for i in ids
        ]

    monkeypatch.setattr("ymd.cli.main.create_client_from_config", lambda _config: dl_client)
    dl_client.responses["albums"] = albums
    dl_client.responses["albums_with_tracks"] = full_one
    return dl_client


class BareShort:
    """Худший случай краткой записи: нет title, .track и fetch_track()."""

    id = "123456"


@pytest.fixture
def fake_os_name(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Подменяет os.name ТОЛЬКО в модуле загрузчика.

    Глобальная подмена os.name на 'nt' заставила бы pathlib создавать
    WindowsPath (на Linux он недоступен), поэтому копия os-модуля
    подставляется в globals ymd.core.downloader.
    """
    import types

    import ymd.core.downloader as downloader_module

    def apply(name: str) -> None:
        fake = types.SimpleNamespace(**vars(os))
        fake.name = name
        monkeypatch.setattr(downloader_module, "os", fake)

    return apply


# --------------------------------------------------------------------------- #
#  Пункт 1: --write-m3u
# --------------------------------------------------------------------------- #


def test_m3u_paths_relative_to_m3u_dir(make_dl: Callable[..., TrackDownloader]) -> None:
    """Все треки в одном подкаталоге: .m3u8 там же, пути внутри — ОТ НЕГО.

    Раньше пути были относительны --dir, и плеер в подкаталоге не нашёл бы
    треки ('Album A/One.mp3' внутри самого 'Album A').
    """
    downloader = make_dl(path_pattern="{album}/{title}")
    album = make_album("111", title="Album A")
    t1 = make_track(track_id="1", title="One", albums=[album], cover_uri=None)
    t2 = make_track(track_id="2", title="Two", albums=[album], cover_uri=None)
    downloader.download_tracks([t1, t2])

    m3u = downloader.write_source_m3u("Album List")
    assert m3u is not None
    out = Path(downloader.config.output_dir)
    assert m3u.parent == out / "Album A"

    lines = m3u.read_text(encoding="utf-8").splitlines()
    assert "One.mp3" in lines
    assert "Two.mp3" in lines
    # пути НЕ дублируют имя подкаталога
    assert "Album A/One.mp3" not in lines


def test_m3u_includes_archive_skipped_tracks(
    make_dl: Callable[..., TrackDownloader], tmp_path: Path
) -> None:
    """Пропуск по архиву (path=None): m3u8 восстанавливает путь и находит файл."""
    archive_path = tmp_path / "arch.txt"
    archive_path.write_text("ymd 1  # Artist One - One\n", encoding="utf-8")
    downloader = make_dl(download_archive=str(archive_path))

    out = Path(downloader.config.output_dir)
    write_bytes(out / "Artist One - One.mp3", mp3_bytes())

    track = make_track(track_id="1", title="One", cover_uri=None)
    stats = downloader.download_tracks([track])
    assert stats.skipped == 1

    m3u = downloader.write_source_m3u("Archived")
    assert m3u is not None
    text = m3u.read_text(encoding="utf-8")
    assert "#EXTINF:" in text
    assert "Artist One - One.mp3" in text


def test_m3u_label_newlines_sanitized(make_dl: Callable[..., TrackDownloader]) -> None:
    """Перенос строки в названии не ломает формат .m3u8 (директива — на строке)."""
    downloader = make_dl()
    track = make_track(track_id="1", title="One\nTwo", cover_uri=None)
    downloader.download_tracks([track])

    m3u = downloader.write_source_m3u("Labels")
    assert m3u is not None
    lines = m3u.read_text(encoding="utf-8").splitlines()
    extinf = [line for line in lines if line.startswith("#EXTINF")]
    assert len(extinf) == 1
    assert "One Two" in extinf[0]


def test_m3u_same_name_not_overwritten_in_run(make_dl: Callable[..., TrackDownloader]) -> None:
    """Два одноимённых плейлиста в одном прогоне (типично для --batch-file):
    второй не затирает первый, а получает суффикс ' (N)'."""
    downloader = make_dl()
    track = make_track(track_id="1", title="One", cover_uri=None)
    downloader.download_tracks([track])

    first = downloader.write_source_m3u("Same Name")
    second = downloader.write_source_m3u("Same Name")

    assert first is not None and second is not None
    assert first != second
    assert first.exists() and second.exists()
    assert second.name == "Same Name (1).m3u8"


# --------------------------------------------------------------------------- #
#  Пункт 2: TrackShort без метаданных
# --------------------------------------------------------------------------- #


def test_download_track_unresolved_shorttrack(make_dl: Callable[..., TrackDownloader]) -> None:
    """Краткий трек без title/.track/fetch_track: ошибка одного трека (rc=1),
    а не AttributeError, роняющий ВЕСЬ прогон."""
    downloader = make_dl()
    result = downloader.download_track(BareShort())  # type: ignore[arg-type]
    assert result.status == STATUS_ERROR
    assert "метаданные" in (result.message or "")


def test_plan_track_unresolved_shorttrack(make_dl: Callable[..., TrackDownloader]) -> None:
    """--dry-run с нераскрытым TrackShort: та же ошибка трека, без AttributeError."""
    downloader = make_dl()
    result = downloader._plan_track(BareShort(), 1, 1)  # noqa: SLF001
    assert result.status == STATUS_ERROR
    assert "метаданные" in (result.message or "")


def test_build_track_info_tolerates_bare_object(make_dl: Callable[..., TrackDownloader]) -> None:
    """_build_track_info для краткого объекта: id берётся через _track_field."""
    downloader = make_dl()
    bare: Any = BareShort()
    info = downloader._build_track_info(bare, None)  # noqa: SLF001
    assert info["id"] == "123456"
    assert info["duration"] is None


# --------------------------------------------------------------------------- #
#  Пункт 3: --batch-file + --recheck, dry-run статистика
# --------------------------------------------------------------------------- #


def test_batch_file_with_recheck_runs_recheck(
    album_client: FakeClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--batch-file --recheck: recheck выполняется ПОСЛЕ пакетной закачки.

    Раньше 'return _run_batch(...)' обходил блок recheck ниже, и флаг
    молча игнорировался в пакетном режиме.
    """
    calls: list[AppConfig] = []

    def fake_recheck(config: AppConfig) -> int:
        calls.append(config)
        return EXIT_SUCCESS

    monkeypatch.setattr("ymd.cli.main._run_recheck", fake_recheck)

    links = tmp_path / "links.txt"
    links.write_text("https://music.yandex.ru/album/1193829\n", encoding="utf-8")
    out_dir = tmp_path / "out"

    rc = main(["--batch-file", str(links), "--dir", str(out_dir), "--recheck"])

    assert rc == EXIT_SUCCESS
    assert len(calls) == 1, "recheck должен быть вызван один раз после пакета"
    assert len(list(out_dir.rglob("*.mp3"))) == 2  # закачка пакета действительно прошла


def test_batch_dry_run_reports_track_count(
    album_client: FakeClient,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Dry-run пакета: сводка показывает число треков (раньше — 0,
    т.к. _handle_resolved_source возвращал None вместо статистики)."""
    links = tmp_path / "links.txt"
    links.write_text("https://music.yandex.ru/album/1193829\n", encoding="utf-8")
    out_dir = tmp_path / "out"

    rc = main(["--batch-file", str(links), "--dry-run", "--dir", str(out_dir)])
    out = capsys.readouterr().out

    assert rc == EXIT_SUCCESS
    assert "К скачиванию: 2" in out
    assert "треков: 2" in out
    # «СТАТИСТИКА ЗАГРУЗКИ» (Скачано: 0) в dry-run не печатается
    assert "СТАТИСТИКА ЗАГРУЗКИ" not in out


# --------------------------------------------------------------------------- #
#  Пункт 4: токен (fchmod до записи) и Retry-After inf/nan
# --------------------------------------------------------------------------- #


def test_retry_after_inf_nan_rejected() -> None:
    """'inf' заморозил бы time.sleep, 'nan' вернул бы из него ValueError."""
    assert _parse_retry_after("inf") is None
    assert _parse_retry_after("nan") is None
    assert _parse_retry_after("INF") is None
    # обычное поведение не сломано
    assert _parse_retry_after("120") == 120.0
    assert _parse_retry_after(None) is None


def test_save_token_fchmod_before_write(fake_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Существующий .env со старыми правами 0644: fchmod 0600 выставляется
    ДО записи — токен не лежит ни мгновения в «открытом» файле."""
    token_value = "abc123"
    env_dir = fake_home / ".ymd"
    env_dir.mkdir(parents=True, exist_ok=True)
    env_file = env_dir / ".env"
    env_file.write_text("OTHER=1\n", encoding="utf-8")
    env_file.chmod(0o644)

    real_write = os.write
    modes_seen: list[int] = []

    def spy(fd: int, data: bytes) -> int:
        modes_seen.append(os.fstat(fd).st_mode)
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", spy)
    _save_token_to_user_env(token_value)

    assert modes_seen, "os.write должен быть вызван"
    if os.name == "posix":
        # На Windows нет POSIX-прав: S_IMODE всегда 0o666, fchmod — no-op.
        # Кроссплатформенно проверяем только факт записи и содержимое файла.
        assert all(stat.S_IMODE(mode) == 0o600 for mode in modes_seen), (
            "права 0600 должны стоять УЖЕ в момент записи"
        )
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    text = env_file.read_text(encoding="utf-8")
    assert f"YANDEX_MUSIC_TOKEN={token_value}" in text
    assert "OTHER=1" in text  # существующие строки сохранены


# --------------------------------------------------------------------------- #
#  Пункт 5: архив — FileSystemError не роняет прогон
# --------------------------------------------------------------------------- #


def test_archive_add_filesystem_error_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ensure_directory может бросить FileSystemError (не OSError): add()
    должен глотать его как «архив — удобство, а не условие»."""
    import ymd.core.archive as archive_module

    archive = DownloadArchive(tmp_path / "deep" / "arch.txt")

    def boom(_path: Path) -> None:
        raise FileSystemError("нет прав на каталог")

    monkeypatch.setattr(archive_module, "ensure_directory", boom)
    track = make_track(track_id="123", cover_uri=None)

    archive.add(track, comment="Artist One - One")  # не должно бросить

    # запись не удалась — ID не запомнен (данные файла не искажены)
    assert not archive.contains_id("123")


# --------------------------------------------------------------------------- #
#  Пункт 6: config.ini
# --------------------------------------------------------------------------- #


def test_config_unreadable_file_is_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """cp.read() молча пропускал нечитаемый файл — пользователь считал, что
    конфиг применён. Теперь ошибка разбора/чтения — parser.error (rc=2)."""
    cfg = tmp_path / "config.ini"
    cfg.write_text("[ymd]\ntrack_id = 1\n", encoding="utf-8")

    real_open = Path.open

    def blocked(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == cfg:
            raise PermissionError(13, "Permission denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", blocked)

    with pytest.raises(SystemExit) as exc:
        parse_args(["--config", str(cfg)])
    assert exc.value.code == 2


def test_config_empty_optional_keys_are_none(tmp_path: Path) -> None:
    """'path-pattern =' / 'proxy =' / 'download-archive =' — как если бы
    ключа не было (пустой шаблон ломал бы пути, пустой прокси — запросы)."""
    cfg = tmp_path / "config.ini"
    cfg.write_text("[ymd]\npath-pattern =\nproxy =\ndownload-archive =\n", encoding="utf-8")

    _parser, config = parse_args(["--config", str(cfg)])

    assert config.path_pattern is None
    assert config.proxy_url is None
    assert config.download_archive is None


def test_config_empty_path_rejected() -> None:
    """'--config ""' — явный запрос своего файла: ошибка, а не тихий откат
    к ~/.ymd/config.ini."""
    with pytest.raises(SystemExit) as exc:
        parse_args(["--config", "", "--track-id", "1"])
    assert exc.value.code == 2


def test_help_works_with_broken_config(fake_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """--help не должен читать config.ini: сломанный конфиг не мешает
    посмотреть справку (parser.error завершил бы процесс кодом 2)."""
    cfg_dir = fake_home / ".ymd"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.ini").write_text("[broken\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        parse_args(["--help"])
    assert exc.value.code == 0
    assert "--track-id" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
#  Пункт 7: --save-unavailable, clear между ссылками пакета
# --------------------------------------------------------------------------- #


def test_save_unavailable_report_clear(
    make_dl: Callable[..., TrackDownloader],
) -> None:
    """clear=True: после УСПЕШНОЙ записи список очищается — отчёт следующей
    ссылки пакета не включает недоступные треки предыдущих."""
    downloader = make_dl()
    downloader.unavailable_tracks.extend(
        [
            make_track(track_id="1", title="One", cover_uri=None, available=False),
            make_track(track_id="2", title="Two", cover_uri=None, available=False),
        ]
    )

    path = downloader.save_unavailable_report(clear=True)
    assert path is not None and path.exists()
    assert downloader.unavailable_tracks == []
    # список пуст — второй вызов ничего не пишет
    assert downloader.save_unavailable_report(clear=True) is None


def test_save_unavailable_report_keeps_list_on_write_failure(
    make_dl: Callable[..., TrackDownloader], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сбой записи отчёта: warning вместо падения, данные НЕ теряются
    (список не очищается)."""
    downloader = make_dl()
    downloader.unavailable_tracks.append(make_track(track_id="1", cover_uri=None, available=False))

    def boom(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", boom)

    assert downloader.save_unavailable_report(clear=True) is None
    assert len(downloader.unavailable_tracks) == 1


# --------------------------------------------------------------------------- #
#  Пункт 8: отчёты — сбой записи типизирован
# --------------------------------------------------------------------------- #


def test_save_tracks_list_write_failure_raises_filesystem_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--list-only: сбой записи основного результата — FileSystemError
    (чистое сообщение, rc=1), а не сырой OSError с трейсбеком."""

    def boom(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", boom)

    with pytest.raises(FileSystemError):
        save_tracks_list([make_track(cover_uri=None)], str(tmp_path))


def test_write_bitrate_report_write_failure_raises_filesystem_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--recheck: гистограмма печатается, но сбой записи отчёта — ошибка
    прогона (FileSystemError)."""
    audio = write_bytes(tmp_path / "a.mp3", mp3_bytes())

    def boom(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", boom)

    with pytest.raises(FileSystemError):
        write_bitrate_report({320: [audio]}, str(tmp_path))


# --------------------------------------------------------------------------- #
#  Пункт 9: JPEG-парсер размеров
# --------------------------------------------------------------------------- #


def _sof_payload(height: int, width: int) -> bytes:
    return struct.pack(">H", 19) + struct.pack(">B", 8) + struct.pack(">HH", height, width)


def test_jpeg_triple_ff_padding_before_sof() -> None:
    """Серия из трёх 0xFF перед SOF: прежний код съедал выравнивающие байты
    попарно и проходил мимо маркера."""
    data = b"\xff\xd8" + b"\xff\xff\xff" + b"\xc0" + _sof_payload(480, 640)
    assert _parse_image_dimensions(data) == (640, 480)


def test_jpeg_eoi_before_sof_returns_none() -> None:
    """EOI до SOF: заголовки дальше не искать — размеров кадра нет."""
    data = b"\xff\xd8" + b"\xff\xd9" + b"\xff\xc0" + _sof_payload(480, 640)
    assert _parse_image_dimensions(data) is None


def test_jpeg_sos_before_sof_returns_none() -> None:
    """SOS (начало энтропийных данных) до SOF: поиск обрывается."""
    data = b"\xff\xd8" + b"\xff\xda" + struct.pack(">H", 12) + b"\x00" * 10 + b"\xff\xd9"
    assert _parse_image_dimensions(data) is None


# --------------------------------------------------------------------------- #
#  Пункт 11: мелочи
# --------------------------------------------------------------------------- #


def test_force_mp3_no_upscale_from_lower_mp3() -> None:
    """-q 1 --force-mp3 при источнике MP3 128: НЕ апскейл до 192 —
    правило min(запрошенный, источник); источник уже MP3 целевого битрейта
    → сохраняем как есть, без ffmpeg."""
    plan = decide_quality(DownloadQuality(1), "mp3", 128, force_mp3=True)
    assert plan.should_convert is False
    assert plan.output_extension == ".mp3"
    assert plan.target_bitrate is None


def test_force_mp3_downscale_from_higher_mp3() -> None:
    """-q 0 --force-mp3 при источнике MP3 320: транскод вниз до 64
    (модель качества 0 = AAC 64)."""
    plan = decide_quality(DownloadQuality(0), "mp3", 320, force_mp3=True)
    assert plan.should_convert is True
    assert plan.target_bitrate == 64


def test_force_mp3_aac_source_unchanged() -> None:
    """AAC-источник: -q 1 --force-mp3 → MP3 192 (существующее поведение)."""
    plan = decide_quality(DownloadQuality(1), "aac", 192, force_mp3=True)
    assert plan.should_convert is True
    assert plan.target_bitrate == 192
    assert plan.output_extension == ".mp3"


def test_extract_track_info_bare_object() -> None:
    """Краткий объект без albums/artists: «трек без тегов», а не AttributeError."""
    info = TagWriter()._extract_track_info(BareShort())  # type: ignore[arg-type]  # noqa: SLF001
    assert info["title"] == "Unknown Title"
    assert info["artists"] == []
    assert info["album_artists"] == []
    assert info["album_title"] == "Unknown Album"
    assert info["track_number"] is None


def test_rate_limit_error_unified() -> None:
    """ymd.RateLimitError — реально поднимаемый класс (ymd.api.client,
    наследник NetworkError), а не мёртвый дубликат из ymd.exceptions."""
    import ymd
    import ymd.exceptions

    assert ymd.RateLimitError is ClientRateLimitError
    assert not hasattr(ymd.exceptions, "RateLimitError")
    assert "RateLimitError" in ymd.__all__


def test_ffmpeg_timeout_is_named_constant() -> None:
    """Таймаут ffmpeg — именованная константа (её можно найти и подкрутить)."""
    assert FFMPEG_TIMEOUT == 600


def test_stem_key_casefold_on_windows(fake_os_name: Callable[[str], None]) -> None:
    """Ключ сравнения имён для --skip-existing: на Windows регистр не значим."""
    fake_os_name("nt")
    assert TrackDownloader._stem_key("Song") == "song"  # noqa: SLF001
    fake_os_name("posix")
    assert TrackDownloader._stem_key("Song") == "Song"  # noqa: SLF001


def test_skip_existing_case_insensitive_on_windows(
    make_dl: Callable[..., TrackDownloader], fake_os_name: Callable[[str], None]
) -> None:
    """Windows: 'Artist One - One.mp3' затмевает 'Artist One - one.mp3' —
    повторный прогон с --skip-existing должен пропустить трек, а не качать
    заново (и не дёргать tracks_file_info)."""
    fake_os_name("nt")
    downloader = make_dl(skip_existing=True)
    out = Path(downloader.config.output_dir)
    write_bytes(out / "Artist One - One.mp3", mp3_bytes())

    track = make_track(track_id="1", title="one", cover_uri=None)  # регистр имени differs
    result = downloader.download_track(track)

    assert result.status == STATUS_SKIPPED
    assert result.path is not None


# --------------------------------------------------------------------------- #
#  Внешнее ревью v2
# --------------------------------------------------------------------------- #


def test_jpeg_garbage_byte_before_sof_is_scanned() -> None:
    """Мусорный байт (не 0xFF) перед SOF: скан должен проскочить его и дойти
    до настоящего \xff\xc0 — размеры читаются."""
    data = b"\xff\xd8" + b"\x41\x42" + b"\xff\xc0" + _sof_payload(480, 640)
    assert _parse_image_dimensions(data) == (640, 480)


def test_jpeg_sof_like_bytes_without_ff_prefix_ignored() -> None:
    """0xC0 без префикса 0xFF — не маркер: размеры не читаются (None), даже
    если за ним следует правдоподобная payload-последовательность."""
    data = b"\xff\xd8" + b"\xc0" + _sof_payload(480, 640) + b"\xff\xd9"
    assert _parse_image_dimensions(data) is None


def test_config_tilde_paths_expanded(fake_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """'dir = ~/Music' и 'download-archive = ~/.ymd/archive.txt' в config.ini
    раскрываются относительно домашнего каталога, а не остаются с буквальной '~'."""
    # На Windows 3.10+ expanduser читает USERPROFILE и игнорирует HOME —
    # задаём обе, чтобы тест был герметичен на любой ОС.
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    cfg = fake_home / "config.ini"
    cfg.write_text(
        "[ymd]\ndir = ~/Music\ndownload-archive = ~/.ymd/archive.txt\n", encoding="utf-8"
    )

    _parser, config = parse_args(["--config", str(cfg)])

    assert config.output_dir == str(fake_home / "Music")
    assert config.download_archive == str(fake_home / ".ymd" / "archive.txt")


def test_cli_tilde_paths_expanded(fake_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """'~' в CLI-флагах --dir/--download-archive/--batch-file раскрывается
    так же, как в config.ini (cmd.exe на Windows тильде не раскрывает)."""
    # На Windows 3.10+ expanduser читает USERPROFILE и игнорирует HOME.
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    _parser, config = parse_args(
        [
            "--batch-file",
            "~/links.txt",
            "--dir",
            "~/Downloads",
            "--download-archive",
            "~/arch.txt",
        ]
    )

    assert config.output_dir == str(fake_home / "Downloads")
    assert config.download_archive == str(fake_home / "arch.txt")
    assert config.batch_file == str(fake_home / "links.txt")


def test_config_empty_dir_is_error(tmp_path: Path) -> None:
    """'dir =' (пустое) в config.ini — parser.error (rc=2), а не сохранение
    '': файлы легли бы в каталог с пустым именем."""
    cfg = tmp_path / "config.ini"
    cfg.write_text("[ymd]\ndir =\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        parse_args(["--config", str(cfg)])
    assert exc.value.code == 2


def test_no_config_with_empty_config_path_rejected() -> None:
    """'--no-config --config ""' — конфликт флагов и с пустым значением
    (falsy '' раньше проскакивал проверку and config_path)."""
    with pytest.raises(SystemExit) as exc:
        parse_args(["--no-config", "--config", "", "--track-id", "1"])
    assert exc.value.code == 2


def test_recheck_skips_directory_with_audio_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Подкаталог с именем 'dir.mp3/' — не файл: --recheck не должен читать
    его mutagen'ом и гнать в группу «ошибка чтения» (-1)."""
    import ymd.core.downloader as downloader_module

    out = tmp_path / "out"
    real = out / "song.mp3"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"fake-mp3")
    (out / "dir.mp3").mkdir()  # каталог с аудио-суффиксом

    probed: list[Path] = []

    def fake_probe(file: Path) -> int:
        probed.append(file)
        return 192

    monkeypatch.setattr(downloader_module, "probe_bitrate", fake_probe)
    groups = recheck_bitrates(str(out))

    assert probed == [real]  # каталог не тронут mutagen'ом
    assert all(not path.is_dir() for files in groups.values() for path in files)


def test_write_mp4_tags_empty_artists_no_tag(tmp_path: Path) -> None:
    """MP4: пустой список исполнителей не пишет \\xa9ART — как в MP3 (TPE1)
    и FLAC, где тег пишется только if info['artists']."""
    from mutagen.mp4 import MP4

    path = tmp_path / "track.m4a"
    write_bytes(path, m4a_bytes())

    # BareShort — краткий объект без полноценных полей Track: _write_mp4_tags
    # обязан пережить его через getattr-щиты _extract_track_info.
    bare: Any = BareShort()
    TagWriter()._write_mp4_tags(path, bare, None, None)  # noqa: SLF001

    tags = MP4(path)
    assert "\xa9ART" not in tags
    assert "\xa9nam" in tags  # остальные теги пишутся как раньше


@pytest.mark.parametrize("codec", ["aac", ""])
def test_force_mp3_aac_source_no_upscale(codec: str) -> None:
    """AAC 64 при -q 1 --force-mp3: без апскейла в MP3 192 — транскод в
    битрейт источника (то же правило min(запрошенный, источник)).
    codec='' — неизвестный кодек, который парсер помечает как '?'."""
    plan = decide_quality(DownloadQuality(1), codec, 64, force_mp3=True)

    assert plan.should_convert is True
    assert plan.target_bitrate == 64
    assert plan.output_extension == ".mp3"


def test_m3u_dedup_case_insensitive_on_windows(
    make_dl: Callable[..., TrackDownloader], fake_os_name: Callable[[str], None]
) -> None:
    """Windows: 'Hits.m3u8' и 'hits.m3u8' — один файл. Ключ дедупа
    _written_m3u_paths через _stem_key (casefold) не даёт второму плейлисту
    затереть первый: он уходит в 'hits (1).m3u8' с прежним содержимым."""
    fake_os_name("nt")
    downloader = make_dl()
    track = make_track(track_id="1", title="One", cover_uri=None)
    downloader.download_tracks([track])

    first = downloader.write_source_m3u("Hits")
    second = downloader.write_source_m3u("hits")

    assert first is not None
    assert second is not None
    assert first.name == "Hits.m3u8"
    assert second.name == "hits (1).m3u8"
    assert first.exists()
    assert second.exists()
    assert first.read_text(encoding="utf-8").startswith("#EXTM3U")
    assert second.read_text(encoding="utf-8").startswith("#EXTM3U")
