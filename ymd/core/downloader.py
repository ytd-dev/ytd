"""
Загрузка треков: получение signed-ссылок через tracks_file_info, сохранение,
конвертация по плану, теги/обложки/тексты, статистика и отчёты.
"""

import contextlib
import logging
import os
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yandex_music.exceptions
from yandex_music import Client, FileDownloadInfo, Track

from ymd.config import AppConfig
from ymd.core.archive import DownloadArchive
from ymd.core.converter import AudioConverter
from ymd.core.quality import (
    NATIVE_EXTENSIONS,
    ConversionPlan,
    DownloadQuality,
    describe_available,
    select_download_info,
)
from ymd.exceptions import (
    AuthenticationError,
    ConversionError,
    DownloadError,
    FileSystemError,
)
from ymd.filesystem.naming import FileNamer
from ymd.filesystem.paths import (
    SourceType,
    ensure_directory,
    get_unique_filename,
    sanitize_filename,
    select_default_pattern,
)
from ymd.metadata.covers import CoverData, CoverDownloader
from ymd.metadata.lyrics import LyricsDownloader
from ymd.metadata.tags import TagWriter

logger = logging.getLogger(__name__)

# Размер страницы пагинации артиста (API отдаёт не больше).
ALBUMS_PAGE_SIZE = 100

# Расширения, которые считаются «уже скачанным треком» для --skip-existing.
AUDIO_SUFFIXES = (".mp3", ".m4a", ".flac", ".mp4")

# Плейсхолдеры, значение которых зависит от ответа API (выбранного потока).
# Пока шаблона пути их не содержит, целевое имя файла известно до запроса
# tracks_file_info — и --skip-existing работает без сети.
SELECTION_PLACEHOLDERS = ("{bitrate}", "{extension}", "{extension_no_dot}")

STATUS_DOWNLOADED = "downloaded"
STATUS_SKIPPED = "skipped"


class _ProgressReporter:
    """
    Компактный однострочный прогресс загрузки через '\\r' (--no-progress выключает).

    Обновление не чаще раза в 0.1 с (промежуточные порции пропускаются, но
    финальное обновление с downloaded == total проходит всегда), перед каждой
    перерисовкой строка чисто стирается пробелами. После завершения или ошибки
    вызывающий код обязан вызвать clear() — чтобы FFmpeg-вывод и последующие
    логи не прилипали к хвосту прогресса.
    """

    PROGRESS_INTERVAL = 0.1

    def __init__(self, stream: Any | None = None) -> None:
        # stream —=sys.stdout (заменяется в тестах через monkeypatch sys.stdout)
        self._stream = stream if stream is not None else sys.stdout
        self._start = time.monotonic()
        self._last_render = 0.0
        self._last_len = 0

    def update(self, downloaded: int, total: int | None) -> None:
        """Перерисовать строку прогресса (с троттлингом промежуточных кадров)."""
        now = time.monotonic()
        finished = total is not None and total > 0 and downloaded >= total
        if not finished and now - self._last_render < self.PROGRESS_INTERVAL:
            return
        self._last_render = now
        elapsed = max(now - self._start, 1e-6)
        speed_mbs = downloaded / elapsed / 1e6
        megabytes = downloaded / 1e6
        if total and total > 0:
            percent = downloaded * 100 // total
            text = f"  {megabytes:.1f} / {total / 1e6:.1f} MB ({percent}%) • {speed_mbs:.1f} MB/s"
        else:
            text = f"  {megabytes:.1f} MB • {speed_mbs:.1f} MB/s"
        self._clear()
        self._stream.write(text)
        with contextlib.suppress(ValueError, OSError):
            self._stream.flush()
        self._last_len = len(text)

    def clear(self) -> None:
        """Чисто стереть строку прогресса (вызывается в finally загрузки)."""
        self._clear()
        self._last_len = 0

    def _clear(self) -> None:
        if self._last_len:
            self._stream.write("\r" + " " * self._last_len + "\r")
            with contextlib.suppress(ValueError, OSError):
                self._stream.flush()


def _make_progress_reporter(config: AppConfig) -> _ProgressReporter | None:
    """
    Прогресс-репортёр, если он уместен: не --no-progress и stdout — терминал.

    При перенаправлении вывода (isatty() == False) прогресс не рисуем: '\\r'
    и перерисовки только замусорили бы лог/файл.
    """
    if config.no_progress:
        return None
    isatty = getattr(sys.stdout, "isatty", None)
    if isatty is None or not isatty():
        return None
    return _ProgressReporter()


STATUS_UNAVAILABLE = "unavailable"
STATUS_ERROR = "error"
# --dry-run: трек запланирован к скачиванию (файл при этом НЕ создаётся).
STATUS_PLAN = "plan"

# Стандартная сетка lossy-битрейтов (кбит/с), к которой приводятся фактические
# значения в --recheck: AAC 64/65/66 схлопываются в ~64, 192/195 — в ~192.
LOSSY_BITRATE_GRID = (32, 48, 64, 96, 128, 160, 192, 256, 320)

# Допуск схлопывания к сетке: значение берётся с ближайшим узлом сетки, только
# если отклонение не больше этой доли (12% — 66→64, но 11 не станет 32).
BITRATE_SNAP_TOLERANCE = 0.12


@dataclass
class DownloadResult:
    """Результат обработки одного трека."""

    status: str
    track: Track | None = None
    path: Path | None = None
    message: str = ""


@dataclass
class DownloadStats:
    """Итоговая статистика загрузки."""

    downloaded: int = 0
    skipped: int = 0
    unavailable: int = 0
    errors: int = 0
    total: int = 0

    def add(self, result: DownloadResult) -> None:
        """Учитывает результат трека."""
        self.total += 1
        if result.status == STATUS_DOWNLOADED:
            self.downloaded += 1
        elif result.status == STATUS_SKIPPED:
            self.skipped += 1
        elif result.status == STATUS_UNAVAILABLE:
            self.unavailable += 1
        else:
            self.errors += 1

    def print_summary(self) -> None:
        """Печатает блок итоговой статистики."""
        print("\n📊 СТАТИСТИКА ЗАГРУЗКИ:")
        print(f"✅ Скачано: {self.downloaded}")
        print(f"⏭️ Пропущено (уже есть): {self.skipped}")
        print(f"🚫 Недоступно: {self.unavailable}")
        print(f"❌ Ошибки: {self.errors}")
        print(f"📝 Всего: {self.total}")


def _timestamp() -> str:
    """Метка времени для имён отчётов."""
    return datetime.now().strftime("%Y%m%d_%H%M%S")


class TrackDownloader:
    """
    Скачивает треки с учётом качества, конвертирует и оформляет файлы.

    Args:
        client: инициализированный Client Яндекс.Музыки
        config: конфигурация приложения
        converter: конвертер (создаётся при необходимости)
        tag_writer: записчик тегов
        cover_downloader: загрузчик обложек (создаётся при необходимости)
        lyrics_downloader: загрузчик текстов (создаётся при необходимости)
    """

    def __init__(
        self,
        client: Client,
        config: AppConfig,
        converter: AudioConverter | None = None,
        tag_writer: TagWriter | None = None,
        cover_downloader: CoverDownloader | None = None,
        lyrics_downloader: LyricsDownloader | None = None,
    ):
        self.client = client
        self.config = config
        self.quality = DownloadQuality(config.quality)
        self.converter = converter or AudioConverter()
        self.tag_writer = tag_writer or TagWriter()
        self.cover_downloader = cover_downloader or CoverDownloader(client)
        self.lyrics_downloader = lyrics_downloader or LyricsDownloader(client)
        self.namer = FileNamer(unsafe_path=config.unsafe_path)

        self.unavailable_tracks: list[Track] = []
        # Сквозные номера треков многодисковых релизов: {id трека: номер 1..N}.
        # Позиция trackPosition.index у Яндекса считается внутри тома, поэтому
        # без этого нумерация (и имена файлов) в двухдисковых альбомах повторяются.
        self._global_numbers: dict[str, int] = {}
        # Пути, занятые в этом запуске: {нормализованный путь: ID трека}.
        # Нужно, чтобы разные треки не написали в один файл.
        self._taken_paths: dict[str, str] = {}
        # ID альбомов, тома которых уже догрушались (prepare_track_numbers).
        self._fetched_album_ids: set = set()
        # Содержимое посещённых каталогов: {путь: {базовое имя: фактическое имя}}.
        # --skip-existing без этого обходит папку на каждый трек (O(N²) на альбом).
        self._listing_cache: dict[Path, dict[str, str]] = {}
        # Кэш ответа «нужен ли ответ API для формирования имени файла».
        self._pattern_needs_selection: bool | None = None
        # Кэш полных объектов альбомов для обогащения метаданных
        # (подкасты/аудиокниги): {album_id: Album | None}. None означает
        # «обогащение не удалось» — повторных запросов на тот же альбом нет.
        self._album_meta_cache: dict[str, Any] = {}
        # Название плейлиста-источника для плейсхолдера {playlist}: задаёт
        # cli/main.py из ResolvedSource.playlist_title (см. api/resolver.py).
        # Вне плейлистов пусто — {playlist} раскрывается в пустую строку.
        self.playlist_title: str = ""
        # Архив скачанных треков (--download-archive FILE) либо None.
        self.archive: DownloadArchive | None = (
            DownloadArchive(config.download_archive) if config.download_archive else None
        )
        # Результаты последнего download_tracks (для --write-m3u).
        self.last_results: list[DownloadResult] = []
        # Пути уже записанных .m3u8 в этом прогоне: в пакетном режиме
        # (--batch-file) второй одноимённый плейлист не затирает первый.
        self._written_m3u_paths: set[str] = set()

    # ------------------------------------------------------------- file info

    @property
    def path_pattern(self) -> str:
        """
        Действующий шаблон пути.

        CLI проставляет его контекстно (cli/main._apply_path_pattern) уже после
        создания загрузчика, поэтому значение читается из config в момент
        форматирования. Если шаблон не задан вовсе (программу используют как
        библиотеку), берётся запасной — шаблон альбома (то же, что
        select_default_pattern даёт для неизвестного типа источника).
        """
        return self.config.path_pattern or select_default_pattern(SourceType.ALBUM)

    def fetch_file_info(self, track: Track) -> tuple[Any, ConversionPlan] | None:
        """
        Селектор потоков трека: делегирует core.quality.select_download_info.

        Returns:
            (download_info, ConversionPlan) — выбранный поток для загрузки и
            структура решения (целевой кодек, битрейт, флаг транскодирования);
            None, если у трека нет файла.
        """
        return select_download_info(
            self.client,
            track,
            self.quality,
            compatibility_level=self.config.compatibility_level,
            force_mp3=self.config.force_mp3,
        )

    # ---------------------------------------------------------------- naming

    def _build_track_info(
        self, track: Track, bitrate: int | None, track_number: int | None = None
    ) -> dict[str, Any]:
        """Собирает словарь данных трека для шаблона --path-pattern."""
        from ymd.metadata.tags import TagWriter as _TW

        # _track_field вместо прямого track.id/duration_ms: функцию вызывают и
        # для кратких треков (TrackShort без id/duration_ms) — AttributeError
        # здесь уронил бы весь прогон вместо ошибки одного трека.
        track_id = _track_field(track, "id")
        if track_number is None:
            track_number = self._global_numbers.get(str(track_id))
        base = _TW()._extract_track_info(track, explicit_track_number=track_number)
        return {
            "id": track_id,
            "title": base["title"],
            "artists": base["artists"],
            "album": base["album_title"],
            "album_artists": base["album_artists"],
            "track_number": base["track_number"],
            "real_track_number": base["real_track_number"],
            "disc_number": base["disc_number"],
            "year": base["year"],
            "genre": base["genre"],
            "duration": int((_track_field(track, "duration_ms") or 0) // 1000) or None,
            "bitrate": bitrate,
            "playlist": self.playlist_title,
        }

    @staticmethod
    def _stem_key(stem: str) -> str:
        """
        Ключ сравнения имён файлов для --skip-existing.

        На Windows файловая система нечувствительна к регистру: 'Song.mp3'
        затмевает 'song.mp3'. Без casefold повторный прогон на Windows качал
        бы трек заново вместо --skip-existing. На Linux/macOS регистр значим —
        там 'Song.mp3' и 'song.mp3' действительно разные файлы.
        """
        return stem.casefold() if os.name == "nt" else stem

    def _is_already_downloaded(self, full_path: Path) -> bool:
        """
        --skip-existing: проверяем наличие файла строго в целевой директории.

        Базовое имя (имя без расширения) ищется только в full_path.parent —
        без рекурсивного обхода всего --dir: раньше трек пропускался, если
        такое же имя встречалось в любой другой папке дискографии, из-за чего
        многодисковые и однотипные релизы терялись.

        Список каталога читается один раз на директорию и держится в памяти:
        для альбома на 30 треков это 1 обход вместо 30 (на сетевом диске
        разницу видно особенно отчётливо).
        """
        return self._stem_key(full_path.stem) in self._audio_stems(full_path.parent)

    def _existing_audio_name(self, full_path: Path) -> str | None:
        """Реальное имя уже скачанного файла с таким же базовым именем (для вывода)."""
        return self._audio_stems(full_path.parent).get(self._stem_key(full_path.stem))

    def _audio_stems(self, parent: Path) -> dict[str, str]:
        """Базовые имена аудиозаписей каталога → их фактические имена.

        Кэш — на весь прогон; значение хранит полное имя, чтобы сообщение
        «Уже существует» показывало реальный файл (`.flac`), а не плановое
        расширение, угаданное до обращения к API.
        """
        cached = self._listing_cache.get(parent)
        if cached is not None:
            return cached
        try:
            entries = list(parent.iterdir())
        except OSError as e:
            # каталог ещё не создан или недоступен — не кэшируем, чтобы
            # следующий трек того же альбома увидел появившуюся папку
            logger.debug(f"Каталог {parent} не прочитан: {e}")
            return {}
        stems = {
            self._stem_key(entry.stem): entry.name
            for entry in entries
            if entry.is_file() and entry.suffix.lower() in AUDIO_SUFFIXES
        }
        self._listing_cache[parent] = stems
        return stems

    def _register_downloaded(self, path: Path) -> None:
        """Дополняет кэш каталога свежескачанным файлом (иначе он «исчезнет» из вида)."""
        cached = self._listing_cache.get(path.parent)
        if cached is not None and path.suffix.lower() in AUDIO_SUFFIXES:
            cached[self._stem_key(path.stem)] = path.name

    def _reserve_path(self, rel_path: str, track_id: str) -> str:
        """
        Закрепляет относительный путь за треком и защищает от коллизий.

        Яндекс нумерует треки внутри тома, поэтому в многодисковом релизе два
        разных трека могут дать одинаковый путь ('02 - Sunshine Reggae' на первом
        и на втором диске). Сквозная нумерация такие совпадения обычно снимает,
        но если путь всё же повторился — берём свободное имя, а не перезатираем
        файл другого трека молча.
        """

        def normalize(value: str) -> str:
            return str(Path(value)).replace("\\", "/").casefold()

        key = normalize(rel_path)
        owner = self._taken_paths.get(key)
        if owner is None or owner == track_id:
            # путь свободен, или это тот же трек (повторное скачивание — норма)
            self._taken_paths[key] = track_id
            return rel_path

        path = Path(rel_path)
        counter = 1
        while True:
            candidate = path.parent / f"{path.stem} ({counter}){path.suffix}"
            ckey = normalize(str(candidate))
            exists = (Path(self.config.output_dir) / candidate).exists()
            if ckey not in self._taken_paths and not exists:
                self._taken_paths[ckey] = track_id
                print(
                    f"  ⚠️ Совпадение имён: {rel_path} уже занят другим треком, "
                    f"сохраняем как {candidate}"
                )
                return str(candidate)
            counter += 1

    # ------------------------------------------------------------- download

    def _fetch_audio(self, part_path: Path, info: FileDownloadInfo) -> int:
        """
        Скачивает файл в `part_path` и возвращает число записанных байтов.

        Потоковая запись (порциями, через `request.stream_to`) экономит память:
        трек на 30 МБ больше не живёт в RAM целиком, а на медленных соединениях
        порванный поток повторяется с начала, не оставляя склейки из двух ответов.

        Для `transport='encraw'` тело шифруется ключом из `key`, и библиотека
        расшифровывает его только целиком (FileDownloadInfo.download_bytes),
        поэтому там остаётся буфер в памяти.

        Returns:
            Размер скачанных данных в байтах (0 — сервер вернул пустое тело).

        Raises:
            yandex_music.exceptions.YandexMusicError: сетевые и HTTP-сбои.
            OSError: ошибки записи на диск.
        """
        request = getattr(self.client, "request", None)
        stream_to = getattr(request, "stream_to", None)
        encrypted = info.transport == "encraw" and bool(info.key)

        if stream_to is not None and not encrypted:
            progress = _make_progress_reporter(self.config)
            try:
                with part_path.open("wb") as handle:
                    return int(
                        stream_to(
                            info.url,
                            handle,
                            timeout=self.config.timeout,
                            on_progress=progress.update if progress is not None else None,
                        )
                    )
            except BaseException:
                self._discard_partial([part_path])
                raise
            finally:
                # строка прогресса стирается и при успехе, и при ошибке/Ctrl+C,
                # чтобы следующий вывод (FFmpeg, теги, логи) не прилипал к ней
                if progress is not None:
                    progress.clear()

        if encrypted:
            try:
                data = info.download_bytes(timeout=self.config.timeout)
            except (yandex_music.exceptions.YandexMusicError, ImportError) as e:
                if _is_missing_crypto(e):
                    self._discard_partial([part_path])
                    raise DownloadError(
                        "Не удалось расшифровать поток encraw: не установлен пакет "
                        "cryptography. Установите его командой "
                        'pip install "ymd[crypto]" (или pip install cryptography) '
                        "и повторите запуск."
                    ) from e
                raise
        else:
            data = info.download_bytes(timeout=self.config.timeout)
        if not data:
            return 0
        try:
            part_path.write_bytes(data)
        except BaseException:
            self._discard_partial([part_path])
            raise
        return len(data)

    @staticmethod
    def _discard_partial(paths: Iterable[Path]) -> None:
        """
        Удаляет файлы, созданные незавершённой загрузкой.

        Инвариант проекта: после ошибки или Ctrl+C не должно оставаться ни
        '.part', ни недописанного выходного файла — следующий запуск иначе
        примет мусор за скачанный трек (--skip-existing, --recheck, плееры).
        """
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError as e:
                logger.warning(f"Не удалось удалить {path}: {e}")

    def _pattern_needs_api(self) -> bool:
        """Зависит ли путь от выбранного потока (есть ли в шаблоне битрейт/расширение)."""
        if self._pattern_needs_selection is None:
            self._pattern_needs_selection = any(
                ph in self.path_pattern for ph in SELECTION_PLACEHOLDERS
            )
        return self._pattern_needs_selection

    def _early_skip_check(
        self,
        full: Track,
        index: int,
        total: int,
        track_number: int | None,
    ) -> DownloadResult | None:
        """
        --skip-existing до обращения к API (§3.7).

        Если шаблон пути не содержит {bitrate}/{extension}/{extension_no_dot},
        имя файла не зависит от выбранного потока: проверяем каталог заранее и
        не дёргаем tracks_file_info на каждый уже скачанный трек.

        Returns:
            DownloadResult(STATUS_SKIPPED) либо None — когда проверку провести
            нельзя (шаблон зависит от API) и нужен обычный путь.
        """
        if not self.config.skip_existing or self._pattern_needs_api():
            return None

        number = track_number
        if number is None:
            number = self._global_numbers.get(str(full.id))
        track_info = self._build_track_info(full, None, track_number=number)
        rel_path = self.namer.format_filename(track_info, self.path_pattern, extension=".mp3")
        rel_path = self._reserve_path(rel_path, str(full.id))
        full_path = Path(self.config.output_dir) / rel_path
        if not self._is_already_downloaded(full_path):
            return None

        shown = self._existing_audio_name(full_path) or rel_path
        print(f"[{index}/{total}] ⏭️ Уже существует: {shown}")
        return DownloadResult(
            STATUS_SKIPPED, track=full, path=full_path, message="Файл уже существует"
        )

    def download_track(
        self, track: Track | None, index: int = 0, total: int = 0, track_number: int | None = None
    ) -> DownloadResult:
        """
        Скачивает один трек целиком: file-info → bytes → конвертация → теги.

        Args:
            track: трек (или ShortTrack из плейлиста)
            index: номер трека (1-based) для прогресс-строки
            total: всего треков в батче
            track_number: сквозной номер трека в релизе. Если не передан,
                берётся из self._global_numbers (заполняется при разборе
                альбома) или из trackPosition.index (номер внутри тома).

        Returns:
            DownloadResult со статусом downloaded/skipped/unavailable/error.
        """
        if track is None:
            return DownloadResult(STATUS_ERROR, message="Трек отсутствует (None)")

        # 0. Архив (--download-archive): до раскрытия TrackShort, до проверки
        # доступности, до tracks_file_info и файловой системы — уже скачанные
        # треки стоят ноль сетевых запросов.
        if self.archive is not None and self.archive.contains(track):
            print(f"[{index}/{total}] ⏭️ Пропущено (в архиве): {_display_title(track)}")
            return DownloadResult(
                STATUS_SKIPPED, track=track, message="Трек уже в архиве (--download-archive)"
            )

        full: Track = track

        # Треки из плейлистов могут быть TrackShort (без title/artists):
        # используем встроенный полноценный .track, иначе — одиночный запрос.
        if not hasattr(full, "title"):
            short: Any = full
            inner = getattr(short, "track", None)
            fetched: Any = None
            if inner is not None and hasattr(inner, "title"):
                fetched = inner
            elif hasattr(short, "fetch_track"):
                try:
                    fetched = short.fetch_track()
                except yandex_music.exceptions.YandexMusicError as e:
                    # Молчаливый pass означал «скачиваем вслепую»: ниже трек
                    # уйдёт без title/album, имя файла получится из ID.
                    logger.warning(f"Не удалось получить полный трек: {e}")
            if fetched is not None and hasattr(fetched, "title"):
                full = fetched
            else:
                # Раскрыть краткий трек не удалось (встроенного .track нет, а
                # fetch_track()/пакетная догрузка не сработали). Без title/
                # artists не собрать ни путь, ни теги: раньше такой трек падал
                # с AttributeError в _build_track_info и ронял ВЕСЬ прогон —
                # теперь ошибка одного трека (STATUS_ERROR -> rc=1).
                return DownloadResult(
                    STATUS_ERROR, track=track, message="Не удалось получить метаданные трека"
                )

        title_line = _display_title(full)

        # 1. Доступность
        if getattr(full, "available", None) is False or getattr(full, "error", None):
            self.unavailable_tracks.append(full)
            print(f"[{index}/{total}] 🚫 Недоступен: {title_line}")
            return DownloadResult(STATUS_UNAVAILABLE, track=full, message="Трек недоступен")

        # 1b. --skip-existing без обращения к API: имя файла известно заранее,
        # если шаблон пути не зависит от выбранного потока (§3.7).
        early = self._early_skip_check(full, index, total, track_number)
        if early is not None:
            return early

        # 2. Информация о файле + решение о сохранении (селектор потоков v0.0.2:
        # для 192/256/320 запрашивается и lossless — при наличии FLAC он станет
        # источником для MP3 запрошенного битрейта).
        # Яндекс отдаёт bitrate уже в кбит/с (64/192/256/320; 0 — lossless).
        # Сетевые и авторизационные сбои здесь — это ошибка трека (STATUS_ERROR ->
        # rc=1), а не «трек недоступен» (STATUS_UNAVAILABLE -> rc=0): раньше
        # NetworkError внутри селектора превращался в None и прогон завершался с кодом 0.
        try:
            selection = self.fetch_file_info(full)
        except yandex_music.exceptions.UnauthorizedError as e:
            raise AuthenticationError(
                f"Авторизация отклонена при запросе информации о файле: {e}"
            ) from e
        except yandex_music.exceptions.YandexMusicError as e:
            logger.warning(f"Информация о файле трека {title_line} не получена: {e}")
            return DownloadResult(
                STATUS_ERROR, track=full, message=f"Ошибка запроса информации о файле: {e}"
            )
        if selection is None:
            self.unavailable_tracks.append(full)
            print(f"[{index}/{total}] 🚫 Недоступен (API не выдал ссылку): {title_line}")
            return DownloadResult(STATUS_UNAVAILABLE, track=full, message="Нет ссылки на файл")

        info, plan = selection
        bitrate_kbps = plan.source_bitrate

        # 4. Путь и skip-existing (до скачивания, чтобы не гонять трафик)
        number = track_number
        if number is None:
            number = self._global_numbers.get(str(full.id))
        track_info = self._build_track_info(
            full, bitrate_kbps or plan.target_bitrate, track_number=number
        )
        rel_path = self.namer.format_filename(
            track_info, self.path_pattern, extension=plan.output_extension
        )
        rel_path = self._reserve_path(rel_path, str(full.id))
        full_path = Path(self.config.output_dir) / rel_path
        base_name = Path(rel_path).stem

        if self.config.skip_existing and self._is_already_downloaded(full_path):
            print(f"[{index}/{total}] ⏭️ Уже существует: {rel_path}")
            return DownloadResult(
                STATUS_SKIPPED, track=full, path=full_path, message="Файл уже существует"
            )

        # 5. Прогресс (матрица v0.0.2: lossless-источник подсвечивается отдельно)
        label = describe_available(info.codec, bitrate_kbps)
        print(f"[{index}/{total}] [{label}] Загружается {rel_path}")
        print(f"  API вернул: {plan.source_description()}")
        print(f"  {plan.save_action()}: {plan.output_extension} ({plan.reason})")

        # 6. Скачивание сразу в '.part': тело трека не хранится в памяти целиком
        try:
            ensure_directory(full_path.parent)
        except FileSystemError as e:
            # права/диск/длина пути: ошибка одного трека, а не всего прогона
            # (раньше FileSystemError пробрасывался и обрывал закачку)
            return DownloadResult(
                STATUS_ERROR, track=full, message=f"Не удалось создать каталог: {e}"
            )
        native_ext = NATIVE_EXTENSIONS.get(info.codec, ".dat")
        tmp_path = full_path.parent / (base_name + native_ext)

        # Защита от перезаписи чужих файлов (если не --overwrite). Проверяем и
        # плановое имя, и нативное: при конвертации они различаются (план .flac,
        # вход .mp4). Раньше коллизия с существующим .flac'ом не замечалась
        # (нативного .mp4 ещё нет), ffmpeg с '-n' отказывался писать в target, и
        # рядом оставался «сырой» контейнер .mp4 без суффикса «(1)» и без
        # предупреждения о совпадении имён. Суффикс «(N)» берётся от коллизирующего
        # имени, чтобы нумерация « (1)» была общей для входного и итогового файла.
        renumbered = False
        if not self.config.overwrite:
            collision = (
                full_path if full_path.exists() else (tmp_path if tmp_path.exists() else None)
            )
            if collision is not None:
                # Суффикс « (N)» подбираем так, чтобы на диске не было НИ итогового
                # файла ({stem}{full_path.suffix}), НИ нативного ({stem}{native_ext}):
                # get_unique_filename проверял только одно расширение, и
                # os.replace молча перезаписывал бы чужой файл второго контейнера.
                stem = collision.stem
                counter = 1
                while True:
                    candidate_stem = f"{stem} ({counter})"
                    if not full_path.with_name(candidate_stem + full_path.suffix).exists() and not (
                        tmp_path.with_name(candidate_stem + native_ext).exists()
                    ):
                        break
                    counter += 1
                tmp_path = tmp_path.with_name(candidate_stem + native_ext)
                renumbered = True
                print(
                    f"  ⚠️ Совпадение имён: {collision.name} уже существует — сохраняем как "
                    f"{candidate_stem}{full_path.suffix}"
                )

        # Скачивание в файл-заметку '.part': недокачанный файл не выглядит
        # как аудио (его не видят --skip-existing, --recheck и плееры), а после
        # полной записи переименование в целевое имя выполняется атомарно.
        part_path = tmp_path.with_name(tmp_path.name + ".part")
        try:
            written = self._fetch_audio(part_path, info)
        except yandex_music.exceptions.UnauthorizedError as e:
            # 401/403 — не «этот трек недоступен», а сломанная авторизация
            # (отозванный/истёкший токен). Продолжать прогон бессмысленно:
            # все остальные треки дадут ту же ошибку. Пробрасываем наверх.
            raise AuthenticationError(f"Авторизация отклонена (401/403): {e}") from e
        except yandex_music.exceptions.YandexMusicError as e:
            logger.warning(f"Ошибка скачивания {title_line}: {e}")
            self._discard_partial([part_path])
            return DownloadResult(STATUS_ERROR, track=full, message=f"Ошибка скачивания: {e}")
        except OSError as e:
            # диск кончился/права/удалённый каталог: '.part' нельзя оставлять
            logger.warning(f"Ошибка записи {title_line}: {e}")
            self._discard_partial([part_path])
            return DownloadResult(STATUS_ERROR, track=full, message=f"Ошибка записи файла: {e}")
        except BaseException:
            self._discard_partial([part_path])
            raise

        if not written:
            self._discard_partial([part_path])
            return DownloadResult(STATUS_ERROR, track=full, message="Пустой ответ при скачивании")

        # 7. Запись нативного файла и конвертация по плану
        # Файлы, созданные на этом шаге: при ошибке ИЛИ прерывании (Ctrl+C)
        # они должны быть удалены — иначе остаётся мусор, который следующий
        # запуск примет за скачанный трек.
        created: list[Path] = [part_path]
        try:
            part_path.replace(tmp_path)  # os.replace: атомарно в пределах тома
            created = [tmp_path]

            final_path = self.converter.convert(tmp_path, plan, overwrite=self.config.overwrite)
            if final_path != tmp_path:
                created.append(final_path)
            if (
                final_path != tmp_path
                and not renumbered
                and final_path.exists()
                and final_path != full_path
            ):
                # после конвертации переносим в плановое имя. Флаг `renumbered`
                # пропускает перенос, если мы уже выдали файлу «(N)»: иначе
                # get_unique_filename(full_path) увидел бы наш «(1)» и выдал «(2)».
                target = full_path
                if target.exists():
                    if self.config.overwrite:
                        target.unlink()
                    else:
                        target = get_unique_filename(target)
                try:
                    final_path.rename(target)
                    final_path = target
                    created = [target]
                except OSError as e:
                    logger.warning(f"Не удалось переименовать {final_path}: {e}")

            # Файл в формате, не соответствующем плану (ffmpeg недоступен и т.п.)
            if final_path.suffix != plan.output_extension:
                logger.warning(f"Файл сохранён в исходном формате: {final_path}")
        except ConversionError as e:
            # сбой конвертации/переименования — ошибка одного трека, а не всего запуска
            self._discard_partial(created)
            return DownloadResult(STATUS_ERROR, track=full, message=str(e))
        except OSError as e:
            self._discard_partial(created)
            return DownloadResult(STATUS_ERROR, track=full, message=f"Ошибка записи файла: {e}")
        except BaseException:
            # KeyboardInterrupt / SystemExit: прежний except OSError их не ловил,
            # и после Ctrl+C оставались и .part, и недописанный выходной файл.
            self._discard_partial(created)
            raise

        # 8. Метаданные: обложка, тексты, теги
        cover_data = self._prepare_cover(full, final_path)
        lyrics_text = self._prepare_lyrics(full, final_path)

        try:
            embed_cover = cover_data if self.config.embed_cover else None
            # _prepare_lyrics уже учёл --lyrics-format: возвращает текст только тогда,
            # когда его надо встроить (TEXT, либо LRC без синхронного текста).
            self.tag_writer.write_tags(
                final_path,
                full,
                cover_data=embed_cover,
                lyrics=lyrics_text,
                track_number=number,
                compatibility_level=self.config.compatibility_level,
            )
        except Exception as e:  # noqa: BLE001 — теги не критичны: файл уже скачан
            # теги — не критично: файл скачан
            logger.warning(f"Не удалось записать теги в {final_path}: {e}")
            print(f"  ⚠️ Теги не записаны: {e}")

        self._register_downloaded(final_path)
        if self.archive is not None:
            # Дописываем в архив только после успешного сохранения файла
            self.archive.add(full, comment=_display_title(full))
        return DownloadResult(STATUS_DOWNLOADED, track=full, path=final_path)

    def download_tracks(
        self, tracks: Iterable[Track], track_numbers: dict[str, int] | None = None
    ) -> DownloadStats:
        """
        Скачивает список треков подряд (с паузой --delay между треками).

        Args:
            tracks: итерируемые треки
            track_numbers: {ID трека: сквозной номер} (см. build_track_numbers).
                Если не передан, используются номера, запомненные
                remember_album_numbers().

        Returns:
            Итоговая DownloadStats.
        """
        if track_numbers:
            self._global_numbers.update({str(k): int(v) for k, v in track_numbers.items()})
        tracks = list(tracks)
        # Метаданные подкастов/аудиокниг из листинга артиста бывают неполными:
        # один батч-запрос补齐 year/genre перед скачиванием (кэш по album_id).
        self.enrich_album_metadata(tracks)
        # Сквозные номера нужны, чтобы в многотомных релизах не повторялись
        # и номера, и имена файлов (см. prepare_track_numbers).
        self.prepare_track_numbers(tracks)
        total = len(tracks)
        stats = DownloadStats()
        self.last_results = []

        for i, track in enumerate(tracks, start=1):
            result = self.download_track(track, index=i, total=total)
            self.last_results.append(result)
            stats.add(result)
            if result.status == STATUS_ERROR:
                print(f"  ❌ {result.message}")
            # Пропущенные треки (--skip-existing/архив) не тратят трафик —
            # пауза --delay между ними не нужна: она нужна API, а не диску.
            if self.config.delay and i < total and result.status != STATUS_SKIPPED:
                time.sleep(self.config.delay)

        return stats

    # ------------------------------------------------------------- covers/lyrics

    def _prepare_cover(self, track: Track, final_path: Path) -> CoverData | None:
        """Скачивает обложку; при --embed-cover возвращает данные для встраивания,
        иначе сохраняет side-файл cover.jpg/png рядом с треком."""
        if not getattr(track, "cover_uri", None):
            return None
        try:
            cover = self.cover_downloader.download_cover(track, size=self.config.get_cover_size())
        except Exception as e:  # noqa: BLE001 — обложка не критична: файл скачан без неё
            logger.warning(f"Не удалось скачать обложку: {e}")
            return None
        if not cover:
            return None

        if self.config.embed_cover:
            return cover

        # side-файл: обложка сохраняется рядом (cover.jpg/.png), не встраивается
        ext = ".png" if cover.mime_type == "image/png" else ".jpg"
        cover_file = final_path.parent / f"cover{ext}"
        try:
            cover_file.write_bytes(cover.data)
        except OSError as e:
            logger.warning(f"Не удалось сохранить обложку {cover_file}: {e}")
        return None

    def _prepare_lyrics(self, track: Track, final_path: Path) -> str | None:
        """
        Готовит тексты согласно --lyrics-format (как в PR8):
        TEXT → только встроенный тег, LRC → side-файл .lrc (а если синхронного
        текста нет — обычный текст в теги), NONE → ничего.
        """
        fmt = self.config.get_lyrics_format()
        if fmt == "NONE":
            return None

        if fmt == "LRC":
            sync = self.lyrics_downloader.download_lyrics_sync(track)
            if sync:
                lrc_file = final_path.parent / (final_path.stem + ".lrc")
                try:
                    lrc_file.write_text(sync, encoding="utf-8")
                except OSError as e:
                    logger.warning(f"Не удалось сохранить {lrc_file}: {e}")
                return None
            # Синхронного текста нет — как в PR8, оставляем обычный в тегах.
            return self.lyrics_downloader.download_lyrics(track, format_type="TEXT")

        # TEXT: текст только встраивается в теги, отдельного файла нет (как в PR8)
        return self.lyrics_downloader.download_lyrics(track, format_type="TEXT")

    # --------------------------------------------------- metadata enrichment

    def enrich_album_metadata(self, tracks: Iterable[Any]) -> int:
        """
        Батч-обогащение метаданных треков с неполными объектами альбома.

        Треки из листинга артиста (подкасты, аудиокниги и релизы с урезанными
        объектами) иногда приходят без year/genre. Для каждого такого альбома
        (при наличии album.id) данные добираются ОДНИМ батч-запросом
        client.albums() на все ID сразу; результат кэшируется по album_id —
        на 100 выпусков одного подкаста делается 1 запрос, а не 100.

        Сетевые ошибки при обогащении не роняют загрузку: печатается WARNING,
        треки обрабатываются с исходными (неполными) объектами.

        Returns:
            Число треков, у которых удалось дополнить метаданные.
        """
        pending = self._pending_enrichment_album_ids(tracks)
        if not pending:
            return 0

        self._fetch_albums_for_enrichment(pending)

        patched = 0
        for track in tracks:
            album = _first_album(track)
            if album is None:
                continue
            album_id = str(getattr(album, "id", "") or "")
            if self._patch_track_album(album, self._album_meta_cache.get(album_id)):
                patched += 1
        return patched

    def _pending_enrichment_album_ids(self, tracks: Iterable[Any]) -> list[str]:
        """ID альбомов треков без year/genre, ещё не прошедших обогащение (без дублей)."""
        pending: list[str] = []
        seen: set[str] = set()
        for track in tracks:
            album = _first_album(track)
            if album is None:
                continue
            album_id = str(getattr(album, "id", "") or "")
            if not album_id or album_id in self._album_meta_cache or album_id in seen:
                continue
            if getattr(album, "year", None) and getattr(album, "genre", None):
                continue
            seen.add(album_id)
            pending.append(album_id)
        return pending

    @staticmethod
    def _patch_track_album(album: Any, full: Any) -> bool:
        """Дописывает в album отсутствующие year/genre из полного объекта; True, если что-то изменилось."""
        if full is None:
            return False
        changed = False
        if not getattr(album, "year", None) and getattr(full, "year", None):
            album.year = full.year
            changed = True
        if not getattr(album, "genre", None) and getattr(full, "genre", None):
            album.genre = full.genre
            changed = True
        return changed

    def _fetch_albums_for_enrichment(self, album_ids: list[str]) -> None:
        """Один батч client.albums() (пакетами по 50); ошибки — WARNING, без падения."""
        try:
            for i in range(0, len(album_ids), 50):
                chunk: list[str | int] = list(album_ids[i : i + 50])
                batch = self.client.albums(chunk) or []
                for album in batch:
                    if album is not None:
                        self._album_meta_cache[str(album.id)] = album
        except yandex_music.exceptions.YandexMusicError as e:
            # обогащение — косметика: трек скачается и без year/genre
            logger.warning(f"Метаданные альбомов не обогащены (продолжаем с исходными): {e}")
        for album_id in album_ids:
            # неудачи тоже кэшируем (None), чтобы не дёргать API повторно
            self._album_meta_cache.setdefault(album_id, None)

    # ------------------------------------------------------------- dry-run

    def plan_download(
        self, tracks: Iterable[Any], track_numbers: dict[str, int] | None = None
    ) -> list[DownloadResult]:
        """
        --dry-run: план по каждому треку без запросов tracks_file_info, скачивания
        аудио, создания папок и записи каких-либо файлов и отчётов.

        Делает только чтение: считает нумерацию треков (prepare_track_numbers),
        строит планируемые пути по --path-pattern (или контекстному шаблону) и
        проверяет --skip-existing по списку каталога. Фильтры (--only-music,
        --stick-to-artist) применяются на этапе сборки списка треков.

        Returns:
            Список DownloadResult со статусами plan/skipped/unavailable.
        """
        tracks = list(tracks)
        if track_numbers:
            self._global_numbers.update({str(k): int(v) for k, v in track_numbers.items()})
        self.prepare_track_numbers(tracks)
        total = len(tracks)
        results: list[DownloadResult] = []
        for i, track in enumerate(tracks, start=1):
            results.append(self._plan_track(track, index=i, total=total))
        return results

    def _plan_track(self, track: Any, index: int, total: int) -> DownloadResult:
        """План одного трека для --dry-run (только чтение, без записи на диск)."""
        # Архив в --dry-run только читается — и проверяется ПЕРВЫМ, как в
        # download_track(): для трека из архива путь не нужен, а план
        # «скачал бы» для уже скачанного трека вводил бы в заблуждение.
        if self.archive is not None and self.archive.contains(track):
            print(f"[{index}/{total}] ⏭️ Пропустил бы (уже в архиве): {_display_title(track)}")
            return DownloadResult(
                STATUS_SKIPPED, track=track, message="Трек уже в архиве (--download-archive)"
            )

        # TrackShort без метаданных: встроенный полный .track или ошибка этого
        # трека (как в download_track) — без AttributeError в _build_track_info.
        full: Any = track
        if not hasattr(full, "title"):
            inner = getattr(full, "track", None)
            if inner is not None and hasattr(inner, "title"):
                full = inner
            else:
                print(f"[{index}/{total}] ❌ Ошибка: не удалось получить метаданные трека")
                return DownloadResult(
                    STATUS_ERROR, track=track, message="Не удалось получить метаданные трека"
                )
        track = full

        title_line = _display_title(track)

        if getattr(track, "available", None) is False or getattr(track, "error", None):
            print(f"[{index}/{total}] 🚫 Недоступен: {title_line}")
            return DownloadResult(STATUS_UNAVAILABLE, track=track, message="Трек недоступен")

        track_id = str(_track_field(track, "id") or "?")
        number = self._global_numbers.get(track_id)
        # Битрейт и расширение без tracks_file_info неизвестны: путь строим
        # без расширения, --skip-existing сравнивает имена по stem.
        track_info = self._build_track_info(track, None, track_number=number)
        rel_path = self.namer.format_filename(track_info, self.path_pattern, extension="")
        rel_path = self._reserve_path(rel_path, track_id)

        if self.config.skip_existing:
            full_path = Path(self.config.output_dir) / rel_path
            if self._is_already_downloaded(full_path):
                shown = self._existing_audio_name(full_path) or rel_path
                print(f"[{index}/{total}] ⏭️ Пропустил бы (уже существует): {shown}")
                return DownloadResult(
                    STATUS_SKIPPED, track=track, path=full_path, message="Файл уже существует"
                )

        print(f"[{index}/{total}] ⬇️ Скачал бы: {rel_path}")
        return DownloadResult(STATUS_PLAN, track=track, message="План скачивания")

    # ------------------------------------------------------------- collections

    def expand_short_tracks(self, tracks: Iterable[Any]) -> list[Any]:
        """
        Приводит TrackShort/ShortTrack к полноценным Track.

        Если у краткого трека есть встроенный полный .track (бывает в
        плейлистах) — берём его без запроса; иначе догружаем пакетами
        по 50 ID через client.tracks() (быстрее, чем fetch_track поштучно).
        Порядок треков сохраняется.

        Args:
            tracks: трэки любого вида (Track | TrackShort | None)

        Returns:
            Список треков без None; там, где догрузить не удалось,
            остаётся исходный краткий трек.
        """
        tracks = [t for t in tracks if t is not None]
        need_ids: list[str] = []
        for t in tracks:
            if hasattr(t, "title"):
                continue
            inner = getattr(t, "track", None)
            if inner is not None and hasattr(inner, "title"):
                continue
            need_ids.append(str(getattr(t, "track_id", None) or t.id))

        mapping: dict[str, Any] = {}
        for i in range(0, len(need_ids), 50):
            try:
                for full in self.client.tracks(need_ids[i : i + 50]) or []:
                    if full is not None:
                        mapping[_track_key(full.id)] = full
            except yandex_music.exceptions.YandexMusicError as e:
                logger.warning(f"Не удалось догрузить пакет треков: {e}")

        result: list[Any] = []
        for t in tracks:
            if hasattr(t, "title"):
                result.append(t)
                continue
            inner = getattr(t, "track", None)
            if inner is not None and hasattr(inner, "title"):
                # Встроенный полноценный трек (бывает в плейлистах) — подменяем
                # сразу, даже если догружать пакетом не требовалось.
                result.append(inner)
                continue
            resolved = mapping.get(_track_key(getattr(t, "track_id", None) or t.id))
            result.append(resolved if resolved is not None else t)
        return result

    def album_tracks(
        self, album, apply_filters: bool = False, artist_id: int | None = None
    ) -> list[Track]:
        """
        Возвращает треки альбома (через albums_with_tracks).

        Args:
            album: объект Album
            apply_filters: применять --only-music/--stick-to_artist (для потока артиста)
            artist_id: ID артиста для stick_to_artist
        """
        full_album = self.client.albums_with_tracks(album.id)
        if full_album is None:
            raise DownloadError(f"Альбом {album.id} не загружен")

        if apply_filters and not self._album_matches(full_album, artist_id):
            return []

        # В yandex-music 3.x у Album нет атрибута tracks — треки лежат в
        # volumes: список дисков, каждый — список треков.
        volumes = getattr(full_album, "volumes", None)
        if volumes:
            tracks = [track for volume in volumes for track in volume]
        else:
            tracks = list(getattr(full_album, "tracks", None) or [])
        self.remember_album_numbers(full_album)
        return tracks

    def remember_album_numbers(self, album: Any) -> dict[str, int]:
        """
        Запоминает сквозные номера треков релиза (для {track_number} и тегов).

        Нужен только многодисковым релизам: tamTrackPosition.index там нумерует
        треки внутри тома, из-за чего номер 02 есть и на первом, и на втором
        диске — два разных трека получают одно имя файла.
        """
        numbers = build_track_numbers(album)
        self._global_numbers.update(numbers)
        return numbers

    def prepare_track_numbers(self, tracks: Iterable[Any]) -> None:
        """
        Гарантивает сквозные номера треков для многотомных релизов.

        Номера появляются сами при разборе альбома (album_tracks). Если же треки
        пришли из плейлиста, из --url или по --track-id, тома альбома заранее не
        известны: для каждого такого альбома (volume > 1) делаем по одному
        albums_with_tracks. Треки однотомных релизов не затрагиваем вовсе.
        """
        album_ids = set()
        for track in tracks:
            if str(_track_field(track, "id")) in self._global_numbers:
                continue
            albums = _track_field(track, "albums") or []
            album = albums[0] if albums else None
            position = getattr(album, "track_position", None) if album is not None else None
            if position is not None and (getattr(position, "volume", 0) or 0) > 1:
                album_ids.add(str(getattr(album, "id", "")))

        for album_id in sorted(album_ids):
            if not album_id or album_id in self._fetched_album_ids:
                continue
            self._fetched_album_ids.add(album_id)
            try:
                full = self.client.albums_with_tracks(album_id)
            except yandex_music.exceptions.YandexMusicError as e:
                logger.debug(f"Не удалось получить тома альбома {album_id}: {e}")
                continue
            if full is not None:
                self.remember_album_numbers(full)

    def artist_albums(self, artist_id: int) -> list[Any]:
        """
        Возвращает все прямые альбомы артиста (с пагинацией).

        У ArtistAlbums нет атрибута total — количество лежит в result.pager
        (Pager: total / page / per_page).
        """
        albums: list[Any] = []
        page = 0
        while True:
            result = self.client.artists_direct_albums(
                artist_id, page=page, page_size=ALBUMS_PAGE_SIZE
            )
            batch = list(getattr(result, "albums", None) or []) if result is not None else []
            if not batch:
                break
            albums.extend(batch)
            # Правила остановки как в resolver._paginate: пустая страница — конец;
            # total из pager'а — конец, когда выбрано не меньше него; если же
            # pager/total недоступны, идём до неполной страницы (иначе
            # теряется хвост каталога артиста).
            total = self._pager_total(result)
            if total is not None:
                if len(albums) >= total:
                    break
            elif len(batch) < ALBUMS_PAGE_SIZE:
                break
            page += 1
        return albums

    @staticmethod
    def _pager_total(result: Any) -> int | None:
        """Общее число элементов из pager'а ответа (None, если pager/total недоступны)."""
        pager = getattr(result, "pager", None)
        raw = getattr(pager, "total", None) if pager is not None else None
        if raw is None:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def _album_matches(self, album: Any, artist_id: int | None) -> bool:
        """Проверяет альбом фильтрами --only-music и --stick-to-artist."""
        if self.config.only_music:
            meta_type = getattr(album, "meta_type", None)
            if meta_type is not None and meta_type != "music":
                logger.debug(f"Пропуск не-музыкального альбома {album.id} ({meta_type})")
                return False
        if self.config.stick_to_artist and artist_id is not None:
            album_artists = getattr(album, "artists", None) or []
            first_id = getattr(album_artists[0], "id", None) if album_artists else None
            if first_id is not None and int(first_id) != int(artist_id):
                logger.debug(f"Пропуск сборника {album.id} (первый артист не {artist_id})")
                return False
        return True

    # ------------------------------------------------------------- m3u8

    def write_source_m3u(self, name_hint: str = "") -> Path | None:
        """
        --write-m3u: плейлист последнего download_tracks в формате UTF-8 .m3u8.

        Правила (ТЗ v0.0.4, пункт 4):
        - строки '#EXTM3U' + пары '#EXTINF:<сек>,<артисты> - <название>' /
          относительный путь с прямыми слэшами '/';
        - порядок треков — исходный порядок источника; в список входят и
          скачанные, и пропущенные по --skip-existing (если файл реально
          найден в целевой папке), и пропущенные по --download-archive
          (файл ищется на диске по ожидаемому пути); недоступные и упавшие
          пропускаются;
        - расположение: если все файлы в одном подкаталоге --dir — .m3u8 там,
          иначе — в --dir; пути в .m3u8 ВСЕГДА относительны каталога самого
          .m3u8 (иначе плеер не нашёл бы треки в подкаталоге);
        - имя санитайзится через sanitize_filename; в пределах одного прогона
          (в т.ч. --batch-file) одноимённый плейлист не затирает первый;
        - если на диске 0 треков источника — файл не создаётся (возврат None).

        Returns:
            Путь к созданному .m3u8 либо None (нечего писать).
        """
        output_root = Path(self.config.output_dir)
        entries: list[tuple[int, Path, str]] = []  # (сек, путь, подпись)
        for result in self.last_results:
            if result.status not in (STATUS_DOWNLOADED, STATUS_SKIPPED):
                continue
            path = result.path
            if path is None:
                # Пропуск по --download-archive: путь до проверки архива не
                # вычислялся. Если у трека есть метаданные и шаблон не зависит
                # от API, восстанавливаем ожидаемый путь и ищем реальный файл
                # на диске — иначе повторный прогон с --download-archive
                # --write-m3u терял бы весь плейлист.
                track = result.track
                if track is None or not hasattr(track, "title"):
                    continue
                if self._pattern_needs_api():
                    continue
                track_id = str(_track_field(track, "id") or "")
                number = self._global_numbers.get(track_id)
                track_info = self._build_track_info(track, None, track_number=number)
                rel_path = self.namer.format_filename(
                    track_info, self.path_pattern, extension=".mp3"
                )
                expected = output_root / rel_path
                actual = self._existing_audio_name(expected)
                if actual is None:
                    continue
                path = expected.parent / actual
            elif not path.exists():
                # Путь есть, но файла на диске там нет: имя могло разрешиться
                # иначе (регистр, суффикс коллизии) или файл перенесли после
                # скачивания. Ищем реальный файл рядом, иначе трек пропускаем,
                # чтобы в .m3u8 не попал битый путь.
                actual = self._existing_audio_name(path)
                if actual is None:
                    continue
                path = path.parent / actual
            track = result.track
            duration_ms = _track_field(track, "duration_ms") or 0
            duration_sec = int(duration_ms) // 1000 if duration_ms else -1
            # Подпись в одну строку: перенос строки в названии трека сломал бы
            # формат .m3u8 (каждая директива — на своей строке).
            label = " ".join(f"{_artists_string(track)} - {_title_string(track)}".splitlines())
            entries.append((duration_sec, path, label))

        if not entries:
            return None

        # Расположение .m3u8 — по ФАКТИЧНЫМ местам файлов: если все в одном
        # подкаталоге --dir, плейлист там (а пути в нём — относительно этого
        # подкаталога), иначе — в корне --dir.
        parents = {path.parent for _dur, path, _label in entries}
        m3u_dir = parents.pop() if len(parents) == 1 else output_root

        name = sanitize_filename(name_hint or "playlist").strip() or "playlist"
        m3u_path = m3u_dir / f"{name}.m3u8"
        # Ключ — _stem_key (casefold на Windows): там 'Hits.m3u8' и 'hits.m3u8'
        # — один и тот же файл, дедуп должен срабатывать независимо от регистра.
        if self._stem_key(str(m3u_path)) in self._written_m3u_paths:
            # Второй плейлист с тем же именем в том же прогоне (типично для
            # --batch-file с двумя плейлистами «Мои хиты») — не затираем
            # первый. На NTFS 'Hits.m3u8' и 'hits.m3u8' — один файл, а
            # get_unique_filename по регистру его не увидит: подбираем
            # кандидата по existence И по casefold-ключу этого прогона.
            counter = 1
            candidate = m3u_dir / f"{name} ({counter}).m3u8"
            while candidate.exists() or self._stem_key(str(candidate)) in self._written_m3u_paths:
                counter += 1
                candidate = m3u_dir / f"{name} ({counter}).m3u8"
            m3u_path = candidate

        lines = ["#EXTM3U"]
        for duration_sec, path, label in entries:
            lines.append(f"#EXTINF:{duration_sec},{label}")
            lines.append(self._m3u_relpath(path, m3u_dir))
        try:
            ensure_directory(m3u_path.parent)
            m3u_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except (OSError, FileSystemError) as e:
            # плейлист — справочный файл: сбой записи не должен ронять прогон,
            # в котором треки уже скачаны (FileSystemError — не OSError)
            logger.warning(f"Не удалось записать плейлист {m3u_path}: {e}")
            return None
        self._written_m3u_paths.add(self._stem_key(str(m3u_path)))
        return m3u_path

    @staticmethod
    def _m3u_relpath(path: Path, output_root: Path) -> str:
        """Относительный путь для .m3u8 с прямыми слэшами (кроссплатформенно)."""
        try:
            return path.relative_to(output_root).as_posix()
        except ValueError:
            return path.name

    # ------------------------------------------------------------- reports

    def mark_unavailable(self, tracks: Iterable[Any]) -> list[Any]:
        """
        Собирает недоступные треки без закачки (--list-only --save-unavailable):
        флаг ``available`` и ``error`` приходят из ответа API.
        """
        for track in tracks:
            if getattr(track, "available", None) is False or getattr(track, "error", None):
                self.unavailable_tracks.append(track)
        return self.unavailable_tracks

    def save_unavailable_report(self, clear: bool = False) -> Path | None:
        """
        Сохраняет список недоступных треков (--save-unavailable).

        Args:
            clear: очистить список после УСПЕШНОЙ записи. В пакетном режиме
                (--batch-file) каждый прогон отчёта относится к одной ссылке:
                без очистки отчёт следующей ссылки включал бы недоступные
                треки всех предыдущих (дубликаты в каждом последующем файле).
                При сбое записи список НЕ очищается — данные не теряются.

        Returns:
            Путь к файлу отчёта либо None (список пуст или запись не удалась).
        """
        if not self.unavailable_tracks:
            return None
        path = Path(self.config.output_dir) / f"unavailable_tracks_{_timestamp()}.txt"
        lines = []
        for i, track in enumerate(self.unavailable_tracks, start=1):
            artists = _artists_string(track)
            albums = _track_field(track, "albums") or []
            album = albums[0].title if albums and getattr(albums[0], "title", None) else "?"
            lines.append(f"{i:4}. {artists} - {_title_string(track)}")
            lines.append(f"     ID: {getattr(track, 'id', '?')}")
            lines.append(f"     Альбом: {album}")
        try:
            ensure_directory(path.parent)
            path.write_text("\n".join(lines), encoding="utf-8")
        except (OSError, FileSystemError) as e:
            # Отчёт — справочный файл: сбой записи не должен ронять прогон,
            # в котором треки уже скачаны.
            logger.warning(f"Не удалось сохранить список недоступных треков {path}: {e}")
            return None
        if clear:
            self.unavailable_tracks.clear()
        return path


def build_track_numbers(album: Any) -> dict[str, int]:
    """
    Считает сквозные номера треков релиза: {ID трека: номер 1..N}.

    В многотомных релизах Яндекс хранит позицию как volume/index, где index
    нумерует треки внутри тома. Из-за этого номера повторяются: и на первом,
    и на втором диске есть, например, трек 02 с тем же названием — два разных
    трека получают одно имя файла. Здесь номера считаются сквозными по всем
    томам, как их показывает суммарно страница релиза.

    Args:
        album: Album из albums_with_tracks (с volumes) или его dict-представление

    Returns:
        Пустой словарь, если томов нет (однотомный релиз — трогать нечего).
    """
    volumes = getattr(album, "volumes", None)
    if volumes is None and isinstance(album, dict):
        volumes = album.get("volumes")
    numbers: dict[str, int] = {}
    if not volumes:
        return numbers

    offset = 0
    for volume in volumes:
        tracks = list(volume or [])
        for position, track in enumerate(tracks, start=1):
            track_id = getattr(track, "id", None)
            if track_id is None and isinstance(track, dict):
                track_id = track.get("id")
            if track_id is not None:
                numbers[str(track_id)] = offset + position
        offset += len(tracks)
    return numbers


def _is_missing_crypto(error: BaseException) -> bool:
    """Ошибка ли это отсутствия пакета cryptography (encraw-расшифровка)."""
    if isinstance(error, ImportError):
        return True
    return "cryptography" in str(error).lower()


def _first_album(track: Any) -> Any:
    """Первый альбом трека (или None); учитывает встроенный .track у TrackShort."""
    albums = _track_field(track, "albums") or []
    return albums[0] if albums else None


def _track_field(track: Any, name: str, default: Any = None) -> Any:
    """
    Поле трека или его встроенного полноценного .track (поддержка TrackShort).
    """
    value = getattr(track, name, None)
    if value is None:
        inner = getattr(track, "track", None)
        if inner is not None:
            value = getattr(inner, name, None)
    return default if value is None else value


def _track_key(value: Any) -> str:
    """
    Ключ сопоставления краткого и полного трека: числовая часть ID.

    TrackShort.track_id == '<track_id>:<album_id>', а Track.id == '<track_id>'
    (иногда int). Прежний сопоставление `str(full.id)` против `t.track_id`
    никогда не совпадало: пакетный запрос отрабатывал впустую, и каждый трек
    всё равно догружался отдельным fetch_track().
    """
    return str(value).split(":")[0]


def _artists_string(track: Any) -> str:
    """Список исполнителей через запятую (или '?')."""
    artists = _track_field(track, "artists")
    if not artists:
        return "?"
    return ", ".join(str(getattr(a, "name", "") or getattr(a, "title", "") or "?") for a in artists)


def _title_string(track: Any) -> str:
    """Название трека (или запасной вариант по ID)."""
    title = _track_field(track, "title")
    return title or f"ID {getattr(track, 'id', '?')}"


def _album_title(album: Any) -> str:
    """Название альбома (пустая строка, если альбома нет)."""
    return str(getattr(album, "title", "") or "") if album is not None else ""


def _display_title(track: Any) -> str:
    """Строка 'Артисты — Название' для консоли и отчётов."""
    return f"{_artists_string(track)} — {_title_string(track)}"


def save_tracks_list(tracks: Iterable[Track], output_dir: str) -> Path:
    """
    Сохраняет список треков (--list-only): 'tracks_list_<ts>.txt',
    строки вида 'Альбом-артист - Название' (без отступа); недоступные помечаются 🚫.
    """
    tracks = list(tracks)
    path = Path(output_dir) / f"tracks_list_{_timestamp()}.txt"
    ensure_directory(path.parent)

    lines = []
    for track in tracks:
        if track is None:
            continue
        albums = _track_field(track, "albums") or []
        album = albums[0] if albums else None
        album_artists = ""
        if album is not None and getattr(album, "artists", None):
            album_artists = ", ".join(
                str(getattr(a, "name", "") or getattr(a, "title", "") or "?") for a in album.artists
            )
        if not album_artists:
            album_artists = _artists_string(track)
        if album_artists == "?":
            # У подкастов и аудиокниг Яндекс не отдаёт артистов ни у трека, ни у
            # альбома (artists=[]): вместо '?' показываем название релиза.
            album_artists = _album_title(album) or "?"
        title = _title_string(track)
        available = _track_field(track, "available")
        if available is False or _track_field(track, "error"):
            lines.append(f"🚫 {album_artists} - {title} (НЕДОСТУПЕН)")
        else:
            lines.append(f"{album_artists} - {title}")

    try:
        path.write_text("\n".join(lines), encoding="utf-8")
    except OSError as e:
        # Список — основной результат --list-only: сбой записи это ошибка
        # прогона, но сообщаем её типизированной ошибкой (rc=1, чистое
        # сообщение без трейсбека), а не сырым OSError.
        raise FileSystemError(f"Не удалось сохранить список треков {path}: {e}") from e
    return path


def probe_bitrate(file: Path) -> int:
    """
    Фактический битрейт аудиофайла в кбит/с по данным mutagen.

    Читается любой формат, который понимает mutagen (MP3, MP4/M4A, FLAC),
    а не только MP3: иначе проверка качества молча игнорирует половину
    скачанных файлов — те, что сохранены без транскода ('-q 0/1', remux FLAC).

    Returns:
        Битрейт в кбит/с; 0, если файл читается, но битрейт не определён
        (например, lossless-поток без метаданных о размере).

    Raises:
        Exception: файл повреждён или формат не распознан.
    """
    import mutagen

    audio = mutagen.File(str(file))
    if audio is None or getattr(audio, "info", None) is None:
        raise ValueError(f"формат не распознан: {file.name}")
    bitrate = getattr(audio.info, "bitrate", 0) or 0
    return int(bitrate // 1000)


def snap_bitrate(
    kbps: int,
    grid: tuple[int, ...] = LOSSY_BITRATE_GRID,
    tolerance: float = BITRATE_SNAP_TOLERANCE,
) -> int:
    """
    Приводит lossy-битрейт к ближайшему узлу стандартной сетки.

    AAC-потоки Яндекса отдаются с «шумом» в последних разрядах (64/65/66 —
    один и тот же ~64 kbps), из-за чего отчёт --recheck пестрит близкими
    строками. Значение схлопывается в ближайший узел сетки, только если
    отклонение не больше tolerance (доля, по умолчанию 12%): 65/66 → 64,
    195 → 192, но 11 остаётся 11 (до 32 слишком далеко).

    Args:
        kbps: фактический битрейт в кбит/с
        grid: стандартная сетка битрейтов
        tolerance: допустимое относительное отклонение от узла сетки

    Returns:
        Округлённое значение либо исходное, если рядом сетки нет.
    """
    if kbps <= 0:
        return kbps
    best = min(grid, key=lambda node: abs(kbps - node))
    return best if abs(kbps - best) <= best * tolerance else kbps


def recheck_bitrates(
    output_dir: str, threshold: int = 192, raw: bool = False
) -> dict[int, list[Path]]:
    """
    --recheck: проверяет реальные битрейты скачанных аудиофайлов (mutagen).

    По умолчанию lossy-битрейты приводятся к стандартной сетке
    (LOSSY_BITRATE_GRID, допуск ±12%): AAC 64/65/66 схлопываются в ~64,
    192/195 — в ~192. Lossless-файлы (.flac) к lossy-сетке не прижимаются:
    их битрейт попадает в отчёт как есть. --raw-bitrates (raw=True) возвращает
    точные неокруглённые значения mutagen.

    Args:
        output_dir: каталог с файлами
        threshold: минимальный «полноценный» битрейт для отбора (не влияет на учёт)
        raw: не округлять битрейты (флаг --raw-bitrates)

    Returns:
        {битрейт_кбит_с: [пути]} — сгруппированные по фактическому битрейту файлы;
        0 — битрейт не определён, -1 — файл не читается.
    """
    groups: dict[int, list[Path]] = {}
    root = Path(output_dir)
    for file in sorted(root.glob("**/*")):
        # is_file() — иначе каталог с именем 'dir.mp3/' прошёл бы фильтр по
        # суффиксу и popал в группу «ошибка чтения» (-1) как нечитаемый файл.
        if not file.is_file() or file.suffix.lower() not in AUDIO_SUFFIXES:
            continue
        try:
            kbps = probe_bitrate(file)
        except Exception as e:  # noqa: BLE001 — повреждённый файл попадает в группу «ошибка чтения»
            logger.warning(f"recheck: не удалось прочитать {file}: {e}")
            kbps = -1
        if not raw and kbps > 0 and file.suffix.lower() != ".flac":
            kbps = snap_bitrate(kbps)
        groups.setdefault(kbps, []).append(file)
    return groups


def write_bitrate_report(groups: dict[int, list[Path]], output_dir: str) -> Path:
    """Сохраняет отчёт --recheck в 'bitrate_report_<ts>.txt' и печатает гистограмму."""
    path = Path(output_dir) / f"bitrate_report_{_timestamp()}.txt"
    ensure_directory(path.parent)

    total = sum(len(v) for v in groups.values())
    lines = [f"Проверка битрейтов аудиофайлов: {total} файлов", ""]
    for bitrate in sorted(groups, reverse=True):
        count = len(groups[bitrate])
        bar = "█" * max(1, int(40 * count / total)) if total else ""
        if bitrate >= 0:
            label = f"{bitrate} kbps" if bitrate else "битрейт не определён"
        else:
            label = "ошибка чтения"
        lines.append(f"  {label}: {count} файлов {bar}")
    report = "\n".join(lines)
    print(report)
    try:
        path.write_text(report, encoding="utf-8")
    except OSError as e:
        # Отчёт — основной результат --recheck; гистограмма уже напечатана,
        # но сбой записи всё равно ошибка прогона (rc=1, чистое сообщение).
        raise FileSystemError(f"Не удалось сохранить отчёт битрейтов {path}: {e}") from e
    print(f"Отчёт сохранён: {path}")
    return path
