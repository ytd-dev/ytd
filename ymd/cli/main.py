"""Orchestrates the command line interface of the downloader."""

from __future__ import annotations

import argparse
import contextlib
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from yandex_music import Album, Artist, ArtistAlbums, Track

from ymd import __version__
from ymd.api.client import create_client_from_config
from ymd.api.resolver import (
    AlbumsSource,
    LinkResolver,
    ResolvedSource,
)
from ymd.cli.parser import parse_args
from ymd.config import AppConfig
from ymd.core.downloader import (
    STATUS_ERROR,
    STATUS_PLAN,
    STATUS_SKIPPED,
    STATUS_UNAVAILABLE,
    DownloadStats,
    TrackDownloader,
    recheck_bitrates,
    save_tracks_list,
    write_bitrate_report,
)
from ymd.core.quality import mode_description
from ymd.exceptions import (
    APIError,
    AuthenticationError,
    ConversionError,
    DownloadError,
    FileSystemError,
    MetadataError,
    PathError,
    QualityError,
    ResolveError,
)
from ymd.filesystem.paths import (
    SOURCE_TYPE_LABELS,
    SourceType,
    select_default_pattern,
)
from ymd.metadata.covers import clear_cover_cache

logger = logging.getLogger("ymd")

EXIT_SUCCESS = 0
EXIT_ERROR = 1
EXIT_INTERRUPTED = 130


def _configure_stdio() -> None:
    """Делает stdout/stderr пригодными для кириллицы и эмодзи в консоли Windows.

    По умолчанию Python в Windows кодирует вывод в кодовой странице консоли
    (cp866/cp1251), и ``print('🚫 Недоступен')`` или ``📊 СТАТИСТИКА`` упали бы с
    UnicodeEncodeError, оборвав загрузку (особенно при перенаправлении в файл).
    UTF-8 с errors='replace' таких падений не допускает.
    """
    for stream in (sys.stdout, sys.stderr):
        # reconfigure есть не у всех потоков (заменённый sys.stdout в тестах)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(ValueError, OSError):  # нестандартный поток — не страшно
            reconfigure(encoding="utf-8", errors="replace")


def _setup_logging(config: AppConfig) -> None:
    """Configure the root logging used for progress and diagnostics."""
    level = logging.DEBUG if config.debug else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(levelname)s: %(message)s",
        stream=sys.stdout,
    )


def _fail(exc: BaseException, config: AppConfig, *, prefix: str = "ОШИБКА") -> int:
    """Print ``exc`` (with a traceback under ``--debug``) and return exit code 1."""
    if config.debug:
        logger.exception(prefix)
    else:
        print(f"{prefix}: {exc}")
    return EXIT_ERROR


# --------------------------------------------------------------- source


def _source_provided(config: AppConfig) -> bool:
    """True when one of the source keys (--url/--track-id/.../--batch-file) is set."""
    return any(
        getattr(config, attr, None) not in (None, "")
        for attr in ("url", "track_id", "album_id", "playlist_id", "artist_id", "batch_file")
    )


def _source_description(config: AppConfig) -> str:
    """Human-readable description of the configured source."""
    if config.batch_file:
        return f"файл со ссылками {config.batch_file}"
    if config.url:
        return str(config.url)
    if config.track_id is not None:
        return f"https://music.yandex.ru/track/{config.track_id}"
    if config.album_id is not None:
        return f"https://music.yandex.ru/album/{config.album_id}"
    if config.artist_id is not None:
        return f"https://music.yandex.ru/artist/{config.artist_id}"
    if config.playlist_id is not None:
        pid = str(config.playlist_id).strip()
        if pid.lower() in ("likes", "liked") or pid.lower().startswith("lk"):
            return "плейлист «Мне нравится»"
        if "/" in pid:
            return f"https://music.yandex.ru/users/{pid}"
        return f"https://music.yandex.ru/playlists/{pid}"
    return ""


def _resolve_source(config: AppConfig, client) -> ResolvedSource:
    """
    Resolve the configured source into a yandex-music model object.

    Возвращает ResolvedSource: объект источника + его тип (для контекстного
    шаблона --path-pattern) + название плейлиста (для {playlist}).
    """
    resolver = LinkResolver(client)
    if config.url:
        return resolver.resolve_source(config.url)
    if config.track_id is not None:
        return ResolvedSource(resolver.resolve_track_id(config.track_id), SourceType.TRACK)
    if config.album_id is not None:
        return ResolvedSource(resolver.resolve_album_id(config.album_id), SourceType.ALBUM)
    if config.artist_id is not None:
        return ResolvedSource(
            resolver.resolve_artist_id(config.artist_id), SourceType.ARTIST_DISCOGRAPHY
        )
    if config.playlist_id is not None:
        return resolver.resolve_playlist_source(config.playlist_id)
    return ResolvedSource(None, SourceType.ALBUM)


def _source_title(source: object) -> str:
    """Название источника (плейлист/альбом) — имя файла --write-m3u по умолчанию."""
    return str(getattr(source, "title", "") or "")


def _apply_path_pattern(config: AppConfig, resolved: ResolvedSource) -> None:
    """
    Контекстный выбор шаблона сохранения (task §3).

    Если пользователь НЕ передал --path-pattern явно (config.path_pattern is
    None), шаблон берётся из filesystem.paths.DEFAULT_PATTERNS по типу
    распознанного источника. Явный шаблон пользователя не трогаем.
    """
    if config.path_pattern is None:
        config.path_pattern = select_default_pattern(resolved.source_type)
        label = SOURCE_TYPE_LABELS.get(resolved.source_type, str(resolved.source_type))
        print(f"Шаблон пути выбран по типу источника ({label}):")
    else:
        print("Шаблон пути (указан пользователем):")
    print(f"  {config.path_pattern}")


# ------------------------------------------------------------- collection


def _playlist_items(source: object) -> list | None:
    """List of tracks carried by a playlist-like object (duck-typed)."""
    if not (hasattr(source, "tracks") or hasattr(source, "list")):
        return None
    items = getattr(source, "tracks", None)
    if items is None:
        items = getattr(source, "list", None)
    return [t for t in (items or []) if t is not None]


def collect_tracks(source: object, downloader) -> list:
    """Expand any resolved source into the flat list of tracks to download."""
    if source is None:
        return []

    if isinstance(source, Track):
        return [source]

    if isinstance(source, Artist):
        albums = downloader.artist_albums(source.id)
        return _tracks_of_albums(albums, downloader, artist_id=source.id)

    if isinstance(source, ArtistAlbums):
        albums = getattr(source, "albums", None) or []
        artist = getattr(source, "artist", None)
        return _tracks_of_albums(list(albums), downloader, artist_id=getattr(artist, "id", None))

    # Подкасты артиста (AlbumsSource): тот же поток, что и дискография.
    if isinstance(source, AlbumsSource):
        return _tracks_of_albums(
            list(source.albums or []),
            downloader,
            artist_id=getattr(getattr(source, "artist", None), "id", None),
        )

    if isinstance(source, Album):
        # Прямой источник «альбом» (--album-id / ссылка на альбом):
        # --only-music и --stick-to-artist описаны для источника «артист» и здесь
        # могут отсечь все треки явно указанного релиза.
        return downloader.album_tracks(source, apply_filters=False)

    items = _playlist_items(source)
    if items is not None:
        expand = getattr(downloader, "expand_short_tracks", None)
        return expand(items) if expand is not None else items

    if isinstance(source, (list, tuple)):
        plain = [t for t in source if t is not None]
        shorts = [t for t in plain if not isinstance(t, Track)]
        full = [t for t in plain if isinstance(t, Track)]
        expand = getattr(downloader, "expand_short_tracks", None)
        return full + (expand(shorts) if expand is not None else shorts)

    raise ResolveError(f"Не удалось понять, что именно удалось найти: {source!r}")


def _tracks_of_albums(albums: Sequence, downloader, artist_id=None) -> list:
    """Collect tracks of several albums (artist discography flow)."""
    tracks: list = []
    for album in albums:
        tracks.extend(downloader.album_tracks(album, apply_filters=True, artist_id=artist_id))
    return tracks


# ---------------------------------------------------------------- reports


def _run_recheck(config: AppConfig) -> int:
    """--recheck: scan --dir for audio files (mp3/m4a/mp4/flac) and report real bitrates."""
    # По умолчанию lossy-битрейты приводятся к стандартной сетке (AAC 64/65/66
    # схлопываются в ~64); --raw-bitrates возвращает точные значения mutagen.
    groups = recheck_bitrates(config.output_dir, raw=config.raw_bitrates)
    if not groups:
        print("Аудиофайлы не найдены")
        return EXIT_SUCCESS
    write_bitrate_report(groups, config.output_dir)
    return EXIT_SUCCESS


def _handle_resolved_source(
    config: AppConfig,
    downloader: TrackDownloader,
    resolved: ResolvedSource,
    *,
    list_sink: list | None = None,
) -> tuple[int, DownloadStats | None]:
    """
    Всё после разрешения источника: контекстный шаблон пути, сборка треков,
    --dry-run/--list-only/скачивание, --write-m3u и --save-unavailable.

    В пакетном режиме (--batch-file) при --list-only треки добавляются в
    list_sink вместо записи отдельного списка на каждую ссылку — в конце
    piшется один общий файл.

    Returns:
        (rc, DownloadStats или None в режимах dry-run/list-only).
    """
    _apply_path_pattern(config, resolved)
    # {playlist}: название источника-плейлиста прокидывается в загрузчик
    # (FileNamer очистит недопустимые символы при форматировании пути).
    downloader.playlist_title = resolved.playlist_title or ""

    tracks = collect_tracks(resolved.source, downloader)
    tracks = _apply_track_slice(config, tracks)

    if not tracks:
        print("Не найдено треков.")
        return EXIT_SUCCESS, None

    print(f"Найдено треков: {len(tracks)}")

    # --dry-run: план по каждому треку (скачивание / пропуск / недоступен)
    # без tracks_file_info, скачивания, создания папок и записи отчётов.
    if config.dry_run:
        results = downloader.plan_download(tracks)
        to_download = sum(1 for r in results if r.status == STATUS_PLAN)
        skipped = sum(1 for r in results if r.status == STATUS_SKIPPED)
        unavailable = sum(1 for r in results if r.status == STATUS_UNAVAILABLE)
        errors = sum(1 for r in results if r.status == STATUS_ERROR)
        print("\n📋 ПЛАН (--dry-run; ничего не скачано и не записано):")
        print(f"  ⬇️ К скачиванию: {to_download}")
        print(f"  ⏭️ Пропущено (уже есть): {skipped}")
        print(f"  🚫 Недоступно: {unavailable}")
        if errors:
            print(f"  ❌ Ошибки: {errors}")
        # Статистика для сводки пакета: в dry-run download_tracks не вызывается,
        # но «ИТОГИ ПАКЕТА» должны показывать число обработанных треков, а не 0.
        # DownloadStats.add() не учитывает STATUS_PLAN (он ушёл бы в «ошибки»),
        # поэтому счётчики собираем вручную.
        stats = DownloadStats(
            total=len(results), skipped=skipped, unavailable=unavailable, errors=errors
        )
        return EXIT_SUCCESS, stats

    if config.list_only:
        if list_sink is not None:
            # пакетный режим: один общий файл списков в конце прогона
            list_sink.extend(tracks)
            if config.save_unavailable:
                downloader.mark_unavailable(tracks)
            return EXIT_SUCCESS, DownloadStats(total=len(tracks))
        path = save_tracks_list(tracks, config.output_dir)
        print(f"Список сохранён: {path}")
        if config.save_unavailable:
            # При --list-only закачки нет, поэтому список недоступных
            # составляется по флагам API (available/error).
            downloader.mark_unavailable(tracks)
            report_path = downloader.save_unavailable_report()
            if report_path is not None:
                print(f"Список недоступных треков сохранён: {report_path}")
        return EXIT_SUCCESS, DownloadStats(total=len(tracks))

    stats = downloader.download_tracks(tracks)
    stats.print_summary()

    if config.write_m3u:
        m3u_path = downloader.write_source_m3u(
            resolved.playlist_title or _source_title(resolved.source)
        )
        if m3u_path is not None:
            print(f"Плейлист сохранён: {m3u_path}")

    if config.save_unavailable:
        # clear=True: в пакетном режиме (--batch-file) отчёт каждой ссылки
        # пишется своим файлом и не включает недоступные треки прошлых ссылок.
        report_path = downloader.save_unavailable_report(clear=True)
        if report_path is not None:
            print(f"Список недоступных треков сохранён: {report_path}")

    rc = EXIT_SUCCESS if stats.errors == 0 else EXIT_ERROR
    return rc, stats


def _apply_track_slice(config: AppConfig, tracks: list) -> list:
    """
    --reverse + --limit: срез списка треков ОДНОГО источника.

    Порядок: сначала --reverse (разворачиваем источник, чтобы «последние N
    добавленных» оказались первыми), затем --limit N (первые N после
    разворота). Если список обрезан — печатаем, сколько показано из скольких.
    В пакетном режиме (--batch-file) применяется к каждой ссылке отдельно
    (функция вызывается из _handle_resolved_source).
    """
    if config.reverse:
        tracks = list(reversed(tracks))
    if config.limit is not None and len(tracks) > config.limit:
        print(f"Ограничение --limit: показано {config.limit} из {len(tracks)}")
        tracks = tracks[: config.limit]
    return tracks


def _read_batch_links(path: str, parser: argparse.ArgumentParser) -> list[str]:
    """
    --batch-file: список ссылок из файла (UTF-8, поддержка BOM).

    Одна ссылка на строку; пустые строки и строки, начинающиеся с '#' после
    lstrip(), пропускаются. Внутри самой ссылки '#' не режется (может быть
    фрагментом URL). Отсутствующий или пустой файл — ошибка разбора (rc=2).
    """
    file_path = Path(path)
    if not file_path.is_file():
        parser.error(f"--batch-file: файл не найден: {path}")
    try:
        # utf-8-sig: файл из Блокнота может иметь BOM
        text = file_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        parser.error(f"--batch-file: не удалось прочитать {path}: {exc}")
    links: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        links.append(line)
    if not links:
        parser.error(f"--batch-file: в файле нет ни одной ссылки: {path}")
    return links


def _run_batch(config: AppConfig, client, downloader: TrackDownloader, links: Sequence[str]) -> int:
    """
    --batch-file: последовательная обработка всех ссылок ОДНИМ Client.

    Keep-Alive-соединение, кэш обложек и архив скачиваний общие для всех
    ссылок; шаблон пути выбирается контекстно по типу каждого источника.
    Ошибка одной ссылки логируется, но не прерывает остальные; в конце —
    сводная статистика, rc=1 если были ошибки.
    """
    user_pattern = config.path_pattern
    resolver = LinkResolver(client)
    list_sink: list | None = [] if config.list_only else None
    total = DownloadStats()
    failed_links = 0

    for i, link in enumerate(links, start=1):
        print(f"\n=== [{i}/{len(links)}] Ссылка: {link} ===")
        # для каждой ссылки — свой контекстный шаблон пути, если он не задан явно
        config.path_pattern = user_pattern
        try:
            resolved = resolver.resolve_source(link)
            rc, stats = _handle_resolved_source(config, downloader, resolved, list_sink=list_sink)
        except Exception as exc:  # noqa: BLE001 — ошибка ссылки ≠ падение всего прогона
            failed_links += 1
            _fail(exc, config, prefix=f"Ошибка на ссылке [{i}/{len(links)}]")
            continue
        if stats is not None:
            total.downloaded += stats.downloaded
            total.skipped += stats.skipped
            total.unavailable += stats.unavailable
            total.errors += stats.errors
            total.total += stats.total
        if rc != EXIT_SUCCESS:
            failed_links += 1

    if config.list_only and list_sink:
        path = save_tracks_list(list_sink, config.output_dir)
        print(f"\nСписок сохранён: {path}")
        if config.save_unavailable and downloader.unavailable_tracks:
            report_path = downloader.save_unavailable_report()
            if report_path is not None:
                print(f"Список недоступных треков сохранён: {report_path}")
    elif not config.list_only and not config.dry_run and total.total:
        # В dry-run «СТАТИСТИКА ЗАГРУЗКИ» (Скачано: 0) бессмысленна: план
        # каждого источника напечатан выше, в сводке пакета — только треки.
        total.print_summary()

    print(
        f"\n📦 ИТОГИ ПАКЕТА: ссылок: {len(links)}, "
        f"с ошибками: {failed_links}, треков: {total.total}"
    )
    return EXIT_ERROR if failed_links else EXIT_SUCCESS


# ------------------------------------------------------------------- main


def _warn_if_ffmpeg_needed(config: AppConfig, downloader, has_source: bool) -> None:
    """Одно предупреждение об отсутствии ffmpeg — ещё до первой закачки.

    Показываем его в шапке, а не на первом треке с конвертацией: пользователь
    должен видеть, что .mp3/.flac в этом прогоне не получится, до того как
    потрачен трафик. Прогон при этом НЕ прерывается (контракт AGENTS.md и
    README §2.1): файлы останутся в нативном контейнере API.
    """
    if config.list_only or config.dry_run or (config.recheck and not has_source):
        # --list-only и --dry-run ничего не пишут в аудио, самостоятельный
        # --recheck работает через mutagen и ffmpeg не трогает
        return
    if config.quality not in (2, 192, 256, 320) and not config.force_mp3:
        # -q 0/1 без --force-mp3 сохраняют AAC как есть — конвертация не нужна
        return
    downloader.converter.warn_ffmpeg_missing()


def _run_clear_cache() -> None:
    """--clear-cache: чистит только ~/.ymd/covers и печатает итог (файлы и МБ)."""
    files, total_bytes = clear_cover_cache()
    if files == 0:
        print("Кэш обложек уже пуст")
    else:
        print(
            f"🧹 Кэш обложек очищен: {files} "
            f"{_plural_files(files)} ({total_bytes / (1024 * 1024):.1f} МБ)"
        )


def _plural_files(count: int) -> str:
    """Русское склонение: 1 файл, 2 файла, 5 файлов."""
    last_two = abs(count) % 100
    if 11 <= last_two <= 14:
        return "файлов"
    last = last_two % 10
    return "файл" if last == 1 else "файла" if 2 <= last <= 4 else "файлов"


def main(argv: Sequence[str] | None = None) -> int:
    """Run the downloader application. Returns the process exit code."""
    _configure_stdio()
    parser, config = parse_args(argv)
    _setup_logging(config)

    # --force-mp3 имеет смысл только для AAC-качеств 0/1: при -q 2/192/256/320
    # API и так отдаёт MP3, конвертация не нужна. parser.error() завершает
    # процесс с кодом 2 (ошибка разбора аргументов).
    if config.force_mp3 and config.quality not in (0, 1):
        parser.error(
            "--force-mp3 работает только с -q 0 или -q 1 "
            "(конвертация AAC в MP3); для -q 2/192/256/320 MP3 скачивается напрямую"
        )

    # --raw-bitrates — модификатор --recheck; без него флаг не на что влиять.
    if config.raw_bitrates and not config.recheck:
        parser.error("--raw-bitrates работает только вместе с --recheck")

    has_source = _source_provided(config)
    if not has_source and not config.recheck and not config.clear_cache:
        parser.error(
            "нужно указать источник: --url, --track-id, --album-id, --artist-id, "
            "--playlist-id или --batch-file (либо --recheck / --clear-cache без источника)"
        )

    # --clear-cache: чистка кэша обложек — до создания клиента и сети; может
    # работать автономно (rc=0) или вместе с источником (очистка в начале).
    if config.clear_cache:
        _run_clear_cache()
        if not has_source and not config.recheck:
            return EXIT_SUCCESS

    # --batch-file: ссылки читаются до создания клиента — битый путь к файлу
    # должен падать с понятной ошибкой, не трогая сеть.
    batch_links = _read_batch_links(config.batch_file, parser) if config.batch_file else None

    try:
        # --- recheck without a source: only scans local files, no API ---
        if config.recheck and not has_source:
            return _run_recheck(config)

        print("=" * 60)
        print(f"Загрузчик треков Yandex Music (ymd v{__version__})")
        print("=" * 60)
        print(f"Источник: {_source_description(config)}")
        print(f"Каталог: {config.output_dir}")
        # Качество печатается до закачки: это страховка от ситуаций, когда флаг
        # -q не дошёл до программы (например ссылка с & без кавычек в cmd/bash —
        # оболочка режет командную строку, и запуск уходит с -q 0 по умолчанию).
        quality_note = mode_description(
            config.quality, config.force_mp3, config.compatibility_level
        )
        print(f"Качество: {quality_note}")

        client = create_client_from_config(config)
        downloader = TrackDownloader(client, config)
        _warn_if_ffmpeg_needed(config, downloader, has_source)

        if config.batch_file and batch_links is not None:
            rc = _run_batch(config, client, downloader, batch_links)
            # --recheck после пакетной закачки: раньше return обходил проверку
            # ниже, и --batch-file --recheck молча не проверял битрейты.
            if config.recheck:
                rc = rc or _run_recheck(config)
            return rc

        resolved = _resolve_source(config, client)
        rc, _stats = _handle_resolved_source(config, downloader, resolved)

        if config.recheck:
            recheck_rc = _run_recheck(config)
            rc = rc or recheck_rc

        return rc

    except KeyboardInterrupt:
        print("\nПрервано пользователем.")
        return EXIT_INTERRUPTED
    except (
        ResolveError,
        DownloadError,
        QualityError,
        ConversionError,
        APIError,
        AuthenticationError,
        FileSystemError,
        PathError,
        MetadataError,
    ) as exc:
        return _fail(exc, config)
    except Exception as exc:  # noqa: BLE001 - unexpected failure reported cleanly
        return _fail(exc, config, prefix="Непредвиденная ошибка")


if __name__ == "__main__":
    sys.exit(main())
