"""Parse command-line arguments for the Yandex Music downloader.

A single :func:`create_parser` defines every CLI key; :func:`parse_args`
validates values and converts the namespace into a typed
:class:`~ymd.config.AppConfig`.
"""

from __future__ import annotations

import argparse
import configparser
import os
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ymd import __version__
from ymd.config import (
    VALID_LYRICS_FORMATS,
    VALID_QUALITIES,
    AppConfig,
)
from ymd.filesystem.paths import DEFAULT_PATTERNS, SourceType

# Значения accepted by --compatibility-level (1 disables FLAC requests).
COMPATIBILITY_LEVELS = (0, 1)

if TYPE_CHECKING:  # только для аннотаций: рантайм-зависимостей не добавляем
    from _typeshed import SupportsWrite


def banner() -> str:
    """Первая строка справки: название, версия и разделитель.

    Печатается и для ``ymd -h``, и для ``ymd`` без аргументов (argparse пишет
    usage+ошибку в stderr), поэтому баннер не берётся из ``description`` —
    иначе он дублировался бы под строкой ``usage:``.
    """
    title = (
        f"YMD (v{__version__}) — Download tracks, albums, artists and playlists from Yandex Music."
    )
    # разделитель не шире терминала: на узкой консоли линия не переносится
    width = max(40, min(shutil.get_terminal_size().columns, len(title)))
    return f"{title}\n{'=' * width}\n\n"


class BannerArgumentParser(argparse.ArgumentParser):
    """``argparse.ArgumentParser``, у которого баннер — самая первая строка вывода.

    ``format_help`` отвечает за ``-h``/``--help``, ``print_usage`` — за случай
    ошибки разбора (``parser.error`` печатает usage в stderr перед текстом
    ошибки), поэтому переопределены оба.
    """

    def format_help(self) -> str:
        return banner() + super().format_help()

    def print_usage(self, file: SupportsWrite[str] | None = None) -> None:
        target: SupportsWrite[str] = sys.stdout if file is None else file
        target.write(banner())
        super().print_usage(target)


class YmdHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Справка с ровной правой колонкой описаний.

    ``RawDescriptionHelpFormatter`` сохраняет как есть ``description``/``epilog``
    (наши многострочные блоки с примерами), а ``max_help_position=42`` держит
    описания в одной строке с длинными ключами вида
    ``-q, --quality {0,1,2,192,256,320}`` и ``--cover-resolution original|N``.
    Ширина берётся из терминала (не уже 76 и не шире 100 символов), чтобы
    длинные help-тексты не превращались в одну простыню на широком терминале.
    """

    def __init__(
        self,
        prog: str,
        indent_increment: int = 2,
        max_help_position: int = 42,
        width: int | None = None,
    ) -> None:
        if width is None:
            width = max(76, min(shutil.get_terminal_size().columns - 2, 100))
        super().__init__(
            prog,
            indent_increment=indent_increment,
            max_help_position=max_help_position,
            width=width,
        )

    def _format_action_invocation(self, action: argparse.Action) -> str:
        """Формат вызова опции одинаковый на Python 3.10–3.14.

        В Python 3.10–3.12 argparse дописывает metavar/choices к КАЖДОЙ опции
        пары, из-за чего справка выглядит как
        «-q {0,1,2,192,256,320}, --quality {0,1,2,192,256,320}» и длинная
        строка ломает выравнивание правой колонки. С Python 3.13 metavar
        печатается один раз: «-q, --quality {0,1,2,192,256,320}». Фиксируем
        новый формат, чтобы -h был идентичен на всех поддерживаемых версиях.
        """
        if not action.option_strings:
            return super()._format_action_invocation(action)
        invocation = ", ".join(action.option_strings)
        if action.nargs == 0:
            return invocation
        default = self._get_default_metavar_for_optional(action)
        return f"{invocation} {self._format_args(action, default)}"


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{value}' is not an integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"'{value}' must be at least 1")
    return number


def _non_negative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{value}' is not an integer") from None
    if number < 0:
        raise argparse.ArgumentTypeError(f"'{value}' must not be negative")
    return number


def _non_negative_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{value}' is not a number") from None
    if number < 0:
        raise argparse.ArgumentTypeError(f"'{value}' must not be negative")
    return number


def _quality_arg(value: str) -> int:
    """Parse one of the accepted quality keys: 0, 1, 2, 192, 256 or 320."""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"quality must be one of {', '.join(map(str, VALID_QUALITIES))} (got '{value}')"
        ) from None
    if number not in VALID_QUALITIES:
        raise argparse.ArgumentTypeError(
            f"quality must be one of {', '.join(map(str, VALID_QUALITIES))} (got '{value}')"
        )
    return number


def _cover_resolution_arg(value: str) -> str:
    """Parse --cover-resolution: 'original' or a number of at least 100 pixels."""
    raw = str(value).strip()
    if raw.lower() in ("original", "orig"):
        return "original"
    try:
        number = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"cover resolution must be 'original' or a number not smaller than 100 (got '{value}')"
        ) from None
    if number < 100:
        raise argparse.ArgumentTypeError(
            f"cover resolution must not be smaller than 100 (got '{value}')"
        )
    return str(number)


def _lyrics_format_arg(value: str) -> str:
    """Parse --lyrics-format case-insensitively: NONE, TEXT or LRC."""
    fmt = str(value).strip().upper()
    if fmt not in VALID_LYRICS_FORMATS:
        raise argparse.ArgumentTypeError(
            f"lyrics format must be one of {', '.join(VALID_LYRICS_FORMATS)} (got '{value}')"
        )
    return fmt


def _compatibility_level_arg(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"compatibility level must be one of {COMPATIBILITY_LEVELS} (got '{value}')"
        ) from None
    if number not in COMPATIBILITY_LEVELS:
        raise argparse.ArgumentTypeError(
            f"compatibility level must be one of {COMPATIBILITY_LEVELS} (got '{value}')"
        )
    return number


# Ключи config.ini, которые задают источник: в конфиге запрещены.
_CONFIG_SOURCE_KEYS = frozenset(
    {"url", "track-id", "album-id", "artist-id", "playlist-id", "batch-file"}
)

# Опциональные строковые ключи config.ini: пустое значение ('key =')
# эквивалентен отсутствию ключа — пустой --path-pattern ломал бы форматирование
# путей, пустой --proxy — сетевые запросы, пустой --download-archive — запись архива.
_OPTIONAL_EMPTY_KEYS = frozenset({"path_pattern", "proxy", "download_archive"})

# Флаги, которые печатают справку/версию и завершают процесс: config.ini для
# них не загружается — сломанный или отсутствующий конфиг не должен мешать
# посмотреть '--help' (parser.error завершился бы с кодом 2 вместо справки).
_EXIT_EARLY_FLAGS = frozenset({"-h", "--help", "-v", "--version"})

# Поддерживаемые ключи config.ini (секция [ymd]): ключ (дефисы или
# подчёркивания) -> (имя argparse dest, обработчик значения). Обработчик:
# строка 'flag'/'str' — простой разбор, иначе — функция-валидатор CLI.
_CONFIG_FILE_KEYS: dict[str, tuple[str, Any]] = {
    "quality": ("quality", _quality_arg),
    "force-mp3": ("force_mp3", "flag"),
    "dir": ("dir", "str"),
    "path-pattern": ("path_pattern", "str"),
    "compatibility-level": ("compatibility_level", _compatibility_level_arg),
    "overwrite": ("overwrite", "flag"),
    "skip-existing": ("skip_existing", "flag"),
    "unsafe-path": ("unsafe_path", "flag"),
    "stick-to-artist": ("stick_to_artist", "flag"),
    "only-music": ("only_music", "flag"),
    "embed-cover": ("embed_cover", "flag"),
    "cover-resolution": ("cover_resolution", _cover_resolution_arg),
    "lyrics-format": ("lyrics_format", _lyrics_format_arg),
    "tries": ("tries", _positive_int),
    "retry-delay": ("retry_delay", _non_negative_int),
    "delay": ("delay", _non_negative_float),
    "timeout": ("timeout", _positive_int),
    "proxy": (
        "proxy",
        "str",
    ),  # dest у --proxy — 'proxy' (AppConfig.proxy_url берётся из args.proxy)
    "no-check-certificate": ("no_check_certificate", "flag"),
    "no-progress": ("no_progress", "flag"),
    # --limit/--reverse НАМЕРЕННО не поддерживаются в config.ini: глобальный
    # лимит, забытый в конфиге, тихо обрезал бы каждый будущий источник.
    "download-archive": ("download_archive", "str"),
    "write-m3u": ("write_m3u", "flag"),
    "raw-bitrates": ("raw_bitrates", "flag"),
}


def create_parser() -> argparse.ArgumentParser:
    """Create the one and only argument parser of the CLI."""
    parser = BannerArgumentParser(
        prog="ymd",
        formatter_class=YmdHelpFormatter,
        description=(
            "qualities: 0 = AAC 64kbps (.m4a), 1 = AAC 192kbps (.m4a),\n"
            "2 = maximum available (FLAC remuxed to .flac when possible, MP3 otherwise),\n"
            "192/256/320 = strict MP3 at that bitrate: if the track has FLAC, the\n"
            "lossless stream is downloaded and transcoded to MP3 (CBR); a lossy\n"
            "source is never upscaled above the bitrate the API reports."
        ),
        epilog=(
            "if --token is absent the YANDEX_MUSIC_TOKEN environment variable\n"
            "is used, then YANDEX_MUSIC_TOKEN from a local .env file or from\n"
            "~/.ymd/.env; when all of that is absent too the interactive Yandex\n"
            "device flow (OAuth) is started (the received token is then stored\n"
            "in ~/.ymd/.env automatically).\n"
            "\n"
            "MP3 conversion requires FFmpeg; --recheck reads bitrates with mutagen.\n"
            "\n"
            "examples:\n"
            "  one track in the best available quality: .flac when the track has a\n"
            "  lossless stream (otherwise .mp3), with tags and an embedded cover\n"
            "    ymd --url https://music.yandex.ru/album/16554671/track/81924969 -q 2\n"
            "\n"
            "  whole album as MP3 320, files already on disk are skipped, so a\n"
            "  repeated run costs no traffic and no API calls\n"
            "    ymd --url https://music.yandex.ru/album/24070292 -q 320 --skip-existing\n"
            "\n"
            "  playlist without downloading anything: only a text list of its\n"
            "  tracks, no traffic and no tags touched\n"
            "    ymd --playlist-id likes --list-only\n"
            "\n"
            "  audit the real bitrates of files already downloaded, offline\n"
            "    ymd --recheck --dir ~/Music"
        ),
    )

    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="show program's version number and exit",
    )

    group = parser.add_argument_group("source", "what to download")
    sources = group.add_mutually_exclusive_group()
    sources.add_argument(
        "--url", help="link to a track, album, artist or playlist on music.yandex.ru"
    )
    sources.add_argument(
        "--track-id",
        dest="track_id",
        type=_positive_int,
        metavar="ID",
        help="numeric track ID to download (positive integer)",
    )
    sources.add_argument(
        "--album-id",
        dest="album_id",
        type=_positive_int,
        metavar="ID",
        help="numeric album ID to download (positive integer)",
    )
    sources.add_argument(
        "--artist-id",
        dest="artist_id",
        type=_positive_int,
        metavar="ID",
        help="all discography of the artist with this numeric ID (positive integer)",
    )
    sources.add_argument(
        "--playlist-id",
        dest="playlist_id",
        metavar="PLAYLIST",
        help="playlist ID ('owner/kind' or UUID), or 'likes' for the 'My Music' playlist",
    )
    sources.add_argument(
        "--batch-file",
        dest="batch_file",
        metavar="FILE",
        help=(
            "file with one link per line (UTF-8, '#' at line start = comment); "
            "all links are processed sequentially with a single client"
        ),
    )
    group.add_argument(
        "--clear-cache",
        dest="clear_cache",
        action="store_true",
        help=(
            "delete the contents of ~/.ymd/covers (cover cache only; .env and "
            "config.ini are never touched) and exit, or clean it before "
            "downloading when combined with a source"
        ),
    )
    group.add_argument(
        "--recheck",
        action="store_true",
        help=(
            "scan --dir for audio files (.mp3, .m4a, .mp4, .flac) and write a report "
            "of their real bitrates (read with mutagen); can be used on its own, "
            "without a source"
        ),
    )
    group.add_argument(
        "--raw-bitrates",
        dest="raw_bitrates",
        action="store_true",
        help=(
            "with --recheck, group by the exact bitrates reported by mutagen without "
            "rounding (by default lossy bitrates snap to the standard grid: "
            "64/65/66 -> ~64, 192/195 -> ~192)"
        ),
    )

    group = parser.add_argument_group("download options")
    group.add_argument(
        "-q",
        "--quality",
        dest="quality",
        type=_quality_arg,
        default=0,
        metavar="{0,1,2,192,256,320}",
        help=(
            "download/conversion quality: 0, 1, 2, 192, 256 or 320 "
            "(with 192/256/320 a FLAC stream is used as the MP3 source when "
            "the track has one; default: 0 = AAC 64kbps)"
        ),
    )
    group.add_argument(
        "--force-mp3",
        action="store_true",
        help="with quality 0 or 1, convert the AAC stream to MP3 (default: keep .m4a)",
    )
    group.add_argument(
        "--dir",
        dest="dir",
        default=".",
        metavar="PATH",
        help="root directory for downloaded files (default: current directory)",
    )
    group.add_argument(
        "--path-pattern",
        dest="path_pattern",
        default=None,
        metavar="PATTERN",
        help=(
            "where files land inside --dir, placeholders: {id}, {title}, "
            "{artists}, {artist}, {album}, {album_artist}, {track_number}, "
            "{track_number_padded}, {real_track_number}, "
            "{real_track_number_padded}, {disc_number}, {year}, {genre}, "
            "{duration}, {bitrate}, {extension}, {extension_no_dot}, "
            "{playlist} (default: chosen automatically by source type: "
            f"track -> '{DEFAULT_PATTERNS[SourceType.TRACK]}', "
            f"album -> '{DEFAULT_PATTERNS[SourceType.ALBUM]}', "
            f"artist -> '{DEFAULT_PATTERNS[SourceType.ARTIST_DISCOGRAPHY]}', "
            f"playlist -> '{DEFAULT_PATTERNS[SourceType.PLAYLIST]}')"
        ),
    )
    group.add_argument(
        "--compatibility-level",
        dest="compatibility_level",
        type=_compatibility_level_arg,
        default=0,
        metavar="{0,1}",
        help=(
            "level 1: never request FLAC (neither with quality 2 nor with "
            "192/256/320) and write ID3v2.3 instead of v2.4 (default: 0)"
        ),
    )
    group.add_argument(
        "--overwrite",
        action="store_true",
        help=(
            "download a file even when the target path already exists "
            "(ignored for tracks matched by --skip-existing, which wins)"
        ),
    )
    group.add_argument(
        "--skip-existing",
        dest="skip_existing",
        action="store_true",
        help=(
            "scan the output directory before downloading and skip every track "
            "whose file name is already there (takes precedence over --overwrite)"
        ),
    )
    group.add_argument(
        "--unsafe-path",
        dest="unsafe_path",
        action="store_true",
        help=(
            "disable the filename sanitizer that removes characters forbidden "
            "by Windows and POSIX (for file servers)"
        ),
    )
    group.add_argument(
        "--list-only",
        dest="list_only",
        action="store_true",
        help="save the names of all found tracks to a file without downloading anything",
    )
    group.add_argument(
        "--download-archive",
        dest="download_archive",
        metavar="FILE",
        help=(
            "keep the IDs of downloaded tracks in FILE (text, UTF-8) and skip "
            "tracks already listed there before any API request (yt-dlp style)"
        ),
    )
    group.add_argument(
        "--write-m3u",
        dest="write_m3u",
        action="store_true",
        help=(
            "after downloading a source, write its playlist as UTF-8 .m3u8 "
            "(#EXTM3U / #EXTINF) next to the tracks: into the subdirectory when "
            "all files land in one folder, otherwise into --dir"
        ),
    )
    group.add_argument(
        "--limit",
        dest="limit",
        type=_positive_int,
        default=None,
        metavar="N",
        help=(
            "process at most the first N tracks of each source (applied after "
            "filters; combine with --reverse to take the last N added tracks)"
        ),
    )
    group.add_argument(
        "--reverse",
        dest="reverse",
        action="store_true",
        help=(
            "reverse the source track order before --limit (convenient for "
            "grabbing the newest tracks of a playlist or 'My Music')"
        ),
    )
    group.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help=(
            "preview mode: resolve the source, apply filters, number the tracks and "
            "print the planned path of each track (download / skip / unavailable) "
            "without tracks_file_info requests, audio downloads and any file writes"
        ),
    )
    group.add_argument(
        "--save-unavailable",
        dest="save_unavailable",
        action="store_true",
        help=(
            "write 'unavailable_tracks_TIMESTAMP.txt' listing the skipped tracks "
            "(with --list-only the report is built from the found tracks)"
        ),
    )
    group.add_argument(
        "--stick-to-artist",
        dest="stick_to_artist",
        action="store_true",
        help="with an artist source, skip albums and tracks where the artist is not primary",
    )
    group.add_argument(
        "--only-music",
        dest="only_music",
        action="store_true",
        help="with an artist source, skip podcasts, audioplays and other non-music releases",
    )

    group = parser.add_argument_group("metadata options")
    group.add_argument(
        "--embed-cover",
        dest="embed_cover",
        action="store_true",
        help="embed the album cover into the tags of the downloaded files (default)",
    )
    group.add_argument(
        "--no-embed-cover",
        dest="embed_cover",
        action="store_false",
        help=(
            "do not embed the cover; save it next to the track as cover.jpg "
            "instead (embedding is on by default)"
        ),
    )
    # Встраивание обложки включено по умолчанию (как в PR8 по умолчанию качало
    # обложку, но здесь она ещё и пишется в теги). --no-embed-cover отключает.
    parser.set_defaults(embed_cover=True)
    group.add_argument(
        "--cover-resolution",
        dest="cover_resolution",
        type=_cover_resolution_arg,
        default="600",
        metavar="original|N",
        help=(
            "cover preview to download: 'original' or a number of pixels not "
            "smaller than 100. Yandex serves square previews 100/200/300/600/1000; "
            "a size it does not have (for example 500) falls back to the available "
            "ones (default: 600)"
        ),
    )
    group.add_argument(
        "--lyrics-format",
        dest="lyrics_format",
        type=_lyrics_format_arg,
        default="NONE",
        metavar="{NONE,TEXT,LRC}",
        help=(
            "lyrics behaviour: NONE = do not fetch (default), "
            "TEXT = plain text embedded in the tags, "
            "LRC = .lrc file alongside the track (nothing embedded); "
            "when no synced lyrics exist, LRC embeds plain text"
        ),
    )

    group = parser.add_argument_group("connection options")
    group.add_argument(
        "-t",
        "--token",
        dest="token",
        help=(
            "Yandex Music OAuth token; when absent the YANDEX_MUSIC_TOKEN "
            "environment variable is read, then a local .env file or "
            "~/.ymd/.env, and without all of that the interactive device "
            "flow (OAuth) is started"
        ),
    )
    group.add_argument(
        "--tries",
        type=_positive_int,
        default=20,
        metavar="N",
        help="how many times a failed network request is retried (default: 20)",
    )
    group.add_argument(
        "--retry-delay",
        dest="retry_delay",
        type=_non_negative_int,
        default=5,
        metavar="SEC",
        help="pause between failed network requests in seconds (default: 5)",
    )
    group.add_argument(
        "--delay",
        type=_non_negative_float,
        default=0.0,
        metavar="SEC",
        help="pause between downloaded tracks (default: 0)",
    )
    group.add_argument(
        "--timeout",
        type=_positive_int,
        default=20,
        metavar="SEC",
        help="single request/download timeout in seconds, at least 1 (default: 20)",
    )
    group.add_argument(
        "--proxy",
        dest="proxy",
        help="proxy URL, for example socks5://127.0.0.1:1080",
    )
    group.add_argument(
        "--no-check-certificate",
        dest="no_check_certificate",
        action="store_true",
        help="disable TLS certificate verification",
    )
    group.add_argument(
        "--no-progress",
        dest="no_progress",
        action="store_true",
        help=(
            "disable the single-line download progress bar (it is already off "
            "when stdout is redirected; this also silences it on a terminal)"
        ),
    )

    group = parser.add_argument_group("config file options")
    group.add_argument(
        "--config",
        dest="config",
        metavar="PATH",
        help=(
            "read settings from this INI file ([ymd] section) instead of the "
            "default ~/.ymd/config.ini; command-line flags still win"
        ),
    )
    group.add_argument(
        "--no-config",
        dest="no_config",
        action="store_true",
        help="ignore the default ~/.ymd/config.ini completely",
    )

    group = parser.add_argument_group("logging options")
    group.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="print the full Python traceback of any error",
    )

    return parser


def _load_env_token() -> str | None:
    """Search YANDEX_MUSIC_TOKEN in a local .env or in the global ~/.ymd/.env.

    Files are read with the standard library only (no python-dotenv):
    plain ``KEY=value`` lines, ``#`` comments, optional single/double
    quotes around the value. The local ``./.env`` has priority over
    ``~/.ymd/.env``.
    """
    candidates = [
        Path.cwd() / ".env",
        Path.home() / ".ymd" / ".env",
    ]
    for env_path in candidates:
        if env_path.is_file():
            try:
                # utf-8-sig: файл, созданный Блокнотом или PowerShell, может быть
                # с BOM — без его снятия первая строка не распознаётся как ключ
                for raw in env_path.read_text(encoding="utf-8-sig").splitlines():
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith("YANDEX_MUSIC_TOKEN="):
                        val = line.split("=", 1)[1].strip()
                        val = val.strip("'\"")
                        if val:
                            return val
            except OSError:
                pass
    return None


def _prescan_config_args(
    argv: Sequence[str], parser: argparse.ArgumentParser
) -> tuple[str | None, bool]:
    """Ищет --config PATH / --config=PATH / --no-config до основного разбора.

    Нужен, чтобы defaults парсера (значения из config.ini) были установлены
    до parse_args: приоритет CLI > config.ini > значения по умолчанию
    тогда обеспечивается самим argparse (явный флаг перекрывает default).
    """
    config_path: str | None = None
    no_config = False
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--no-config":
            no_config = True
        elif arg == "--config":
            if index + 1 >= len(argv):
                parser.error("--config требует путь к файлу")
            config_path = argv[index + 1]
            index += 1
        elif arg.startswith("--config="):
            config_path = arg.split("=", 1)[1]
        index += 1
    return config_path, no_config


def _config_bool(name: str, raw: str) -> bool:
    """Разбирает булево значение config.ini ('true/false', '1/0', 'yes/no', 'on/off')."""
    value = str(raw).strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise argparse.ArgumentTypeError(f"{name} must be a boolean (true/false, got '{raw}')")


def _load_config_file(path: Path, parser: argparse.ArgumentParser) -> dict[str, Any]:
    """
    Читает секцию [ymd] INI-файла и возвращает {argparse dest: значение}.

    Ключи допускаются с дефисами и подчёркиваниями (skip-existing ==
    skip_existing); значения проходят те же валидаторы, что и CLI. Любая
    ошибка разбора — parser.error() (rc=2) с понятным текстом. Ключ 'token'
    запрещён: печатается WARNING, значение НЕ читается и не попадает в конфиг.
    """
    cp = configparser.ConfigParser(interpolation=None)
    try:
        # Явное открытие вместо cp.read(): read() МОЛЧА пропускает нечитаемый
        # файл (права доступа), и пользователь остался бы в уверенности, что
        # конфиг применён. utf-8-sig: файл из Блокнота может иметь BOM;
        # interpolation=None — URL прокси с '%' не должен ломать разбор.
        with path.open(encoding="utf-8-sig") as handle:
            cp.read_file(handle)
    except OSError as e:
        parser.error(f"не удалось прочитать конфиг {path}: {e}")
    except (configparser.Error, UnicodeDecodeError) as e:
        parser.error(f"не удалось разобрать конфиг {path}: {e}")
    if not cp.has_section("ymd"):
        return {}

    values: dict[str, Any] = {}
    for key, raw in cp.items("ymd"):
        name = key.strip().replace("_", "-").lower()
        if name == "token":
            # Значение намеренно не читаем и не печатаем — только напоминание.
            print(
                "WARNING: ключ 'token' в config.ini запрещён — храните токен в "
                "~/.ymd/.env (YANDEX_MUSIC_TOKEN); значение проигнорировано."
            )
            continue
        if name in _CONFIG_SOURCE_KEYS:
            parser.error(
                f"источники в config.ini не задаются: [{name}] в секции [ymd] "
                "(укажите --url/--track-id/--album-id/--artist-id/--playlist-id/"
                "--batch-file в командной строке)"
            )
        spec = _CONFIG_FILE_KEYS.get(name)
        if spec is None:
            parser.error(f"неизвестный ключ config.ini: {key} (секция [ymd])")
        dest, kind = spec
        try:
            if kind == "flag":
                values[dest] = _config_bool(name, raw)
            elif kind == "str":
                value = str(raw)
                if dest == "dir" and not value.strip():
                    # Пустой --dir ломал бы все пути: файлы легли бы в каталог
                    # с пустым именем. Это не опциональный ключ — ошибка.
                    parser.error(
                        f"ключ 'dir' в конфиге {path}: пустое значение — укажите "
                        "каталог или уберите ключ"
                    )
                if dest in _OPTIONAL_EMPTY_KEYS and not value.strip():
                    # Пустое значение опционального ключа — как если бы ключа не было
                    values[dest] = None
                else:
                    values[dest] = value
            else:
                values[dest] = kind(str(raw))
        except argparse.ArgumentTypeError as e:
            parser.error(f"неверное значение ключа '{name}' в конфиге {path}: {e}")
    return values


def _resolve_config_path(argv: Sequence[str], parser: argparse.ArgumentParser) -> Path | None:
    """Путь к config.ini по --config/--no-config или None (файла нет вовсе)."""
    config_path, no_config = _prescan_config_args(argv, parser)
    # 'is not None', а не просто truthy: '--config ""' — тоже явный запрос
    # файла, конфликт с --no-config должен ловиться и с пустым значением.
    if no_config and config_path is not None:
        parser.error("--no-config несовместим с --config")
    if no_config:
        return None
    if config_path is not None:
        # '--config ""' — явный запрос своего файла: пустой путь это ошибка,
        # а не тихий откат к ~/.ymd/config.ini. '~' раскрываем сами: cmd.exe
        # на Windows не раскрывает тильде.
        if not config_path.strip():
            parser.error("--config: пустой путь к файлу")
        path = Path(config_path).expanduser()
        if not path.is_file():
            parser.error(f"--config: файл не найден: {config_path}")
        return path
    default_path = Path.home() / ".ymd" / "config.ini"
    return default_path if default_path.is_file() else None


def parse_args(
    argv: Sequence[str] | None = None,
) -> tuple[argparse.ArgumentParser, AppConfig]:
    """Parse ``argv`` and return the parser together with an :class:`AppConfig`.

    The source arguments stay optional here so that ``--recheck`` alone and
    ``--help`` keep working; the caller (``main``) reports the missing source
    through ``parser.error`` and exits with code 2.
    """
    if argv is None:
        argv = sys.argv[1:]

    parser = create_parser()

    # Конфиг-файл: значения из [ymd] становятся defaults парсера, поэтому
    # приоритет CLI > config.ini > значения по умолчанию соблюдается.
    # --help/--version конфиг НЕ загружают: сломанный config.ini не должен
    # мешать посмотреть справку (parser.error завершился бы с кодом 2).
    if not any(arg in _EXIT_EARLY_FLAGS for arg in argv):
        config_path = _resolve_config_path(argv, parser)
        if config_path is not None:
            parser.set_defaults(**_load_config_file(config_path, parser))

    args = parser.parse_args(argv)

    # Иерархия токена: флаг --token > переменная окружения YANDEX_MUSIC_TOKEN >
    # YANDEX_MUSIC_TOKEN из .env (локальный ./.env, затем ~/.ymd/.env).
    token = args.token or os.environ.get("YANDEX_MUSIC_TOKEN") or _load_env_token()

    config = AppConfig(
        url=args.url,
        track_id=args.track_id,
        album_id=args.album_id,
        playlist_id=args.playlist_id,
        artist_id=args.artist_id,
        batch_file=args.batch_file,
        token=token,
        output_dir=args.dir,
        path_pattern=args.path_pattern,
        unsafe_path=args.unsafe_path,
        quality=args.quality,
        force_mp3=args.force_mp3,
        compatibility_level=args.compatibility_level,
        stick_to_artist=args.stick_to_artist,
        only_music=args.only_music,
        skip_existing=args.skip_existing,
        overwrite=args.overwrite,
        save_unavailable=args.save_unavailable,
        list_only=args.list_only,
        recheck=args.recheck,
        raw_bitrates=args.raw_bitrates,
        dry_run=args.dry_run,
        download_archive=args.download_archive,
        write_m3u=args.write_m3u,
        clear_cache=args.clear_cache,
        limit=args.limit,
        reverse=args.reverse,
        no_progress=args.no_progress,
        embed_cover=args.embed_cover,
        cover_resolution=args.cover_resolution,
        lyrics_format=args.lyrics_format,
        tries=args.tries,
        retry_delay=args.retry_delay,
        delay=args.delay,
        timeout=args.timeout,
        proxy_url=args.proxy,
        no_check_certificate=args.no_check_certificate,
        debug=args.debug,
    )

    # '~' раскрываем в единой точке: и CLI-флаги, и значения config.ini
    # приходят через argparse-десты, поэтому одна обработка покрывает оба
    # источника (cmd.exe на Windows тильде не раскрывает). Path.expanduser
    # даёт консистентные сепараторы на Windows (без смешанных '\' и '/');
    # уже раскрытые пути не меняются.
    config.output_dir = str(Path(config.output_dir).expanduser())
    if config.download_archive:
        config.download_archive = str(Path(config.download_archive).expanduser())
    if config.batch_file:
        config.batch_file = str(Path(config.batch_file).expanduser())

    return parser, config
