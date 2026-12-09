"""
Архив скачанных треков (--download-archive FILE).

Простой текстовый файл UTF-8 со списком ID уже скачанных треков — как в
youtube-dl/yt-dlp: одна запись на строку, ``ymd <track_id>  # <артисты> - <название>``
или просто ``ymd <track_id>`` / голый ``<track_id>``. Пустые строки и строки,
начинающиеся с ``#``, при чтении игнорируются.

ID нормализуется до числовой части: ``TrackShort.track_id`` вида ``123:456``
даёт ``123`` — так записи совпадают и с ``Track.id``, и с ``TrackShort``.

Запись — только дописывание (append) после успешного скачивания трека;
дубликаты не добавляются. Чтение ленивое: файл открывается при первой проверке.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from ymd.exceptions import FileSystemError
from ymd.filesystem.paths import ensure_directory

logger = logging.getLogger(__name__)

# Префикс строк-записей в архиве (как 'yt'/'youtube' в yt-dlp).
ARCHIVE_PREFIX = "ymd"


def normalize_track_id(value: Any) -> str:
    """
    Числовая часть ID трека: ``123:456`` → ``123``, ``789`` → ``789``.

    Track.id у Яндекса — просто числовой ID, а TrackShort.track_id может
    приходить как ``<track_id>:<album_id>``; архив хранит и сравнивает именно
    числовую часть, чтобы обе записи совпадали.
    """
    return str(value).split(":", 1)[0].strip()


def track_id_of(track: Any) -> str:
    """ID трека любого вида (Track.id или TrackShort.track_id), числовая часть."""
    value = None
    for attr in ("id", "track_id"):
        value = getattr(track, attr, None)
        if value is not None:
            break
    return "" if value is None else normalize_track_id(value)


class DownloadArchive:
    """
    Хранилище ID скачанных треков в текстовом файле.

    Args:
        path: файл архива (родительские каталоги создаются при первой записи)

    Формат строк (разделитель — произвольные пробелы)::

        # комментарий — игнорируется
        ymd 1234567  # Artist - Title
        ymd 7654321
        999999

    Чтение ленивое и happens-once: файл читается при первой проверке
    :meth:`contains`, дальше ID живут в памяти. Дописывание (:meth:`add`)
    не перечитывает и не переписывает файл — только ``open('a')``.
    """

    def __init__(self, path: str | Path) -> None:
        # '~' раскрываем и здесь: архив могут создать напрямую, минуя
        # parse_args; Path.expanduser идемпотентен и даёт консистентные
        # сепараторы на Windows.
        self.path = Path(path).expanduser()
        self._ids: set[str] | None = None

    # ---------------------------------------------------------------- чтение

    def _ensure_loaded(self) -> set[str]:
        """Лениво читает файл архива в множество нормализованных ID."""
        if self._ids is not None:
            return self._ids
        ids: set[str] = set()
        self._ids = ids
        if not self.path.is_file():
            return ids
        try:
            # utf-8-sig: файл, отредактированный Блокнотом, может иметь BOM
            text = self.path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as e:
            logger.warning(f"Не удалось прочитать архив {self.path}: {e}")
            return ids

        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            # комментарий после '#': 'ymd 123  # Artist - Title # remix'
            head = line.split("#", 1)[0].strip()
            if not head:
                continue
            parts = head.split()
            if parts[0] == ARCHIVE_PREFIX:
                if len(parts) >= 2 and parts[1]:
                    ids.add(normalize_track_id(parts[1]))
            elif parts[0]:
                # голый ID без префикса
                ids.add(normalize_track_id(parts[0]))
        return ids

    def contains_id(self, track_id: Any) -> bool:
        """Есть ли ID (любого вида) в архиве."""
        normalized = normalize_track_id(track_id)
        return bool(normalized) and normalized in self._ensure_loaded()

    def contains(self, track: Any) -> bool:
        """Есть ли трек (Track или TrackShort) в архиве."""
        return self.contains_id(track_id_of(track))

    def __contains__(self, track: Any) -> bool:
        return self.contains(track)

    def __len__(self) -> int:
        return len(self._ensure_loaded())

    # ---------------------------------------------------------------- запись

    def add(self, track: Any, comment: str = "") -> None:
        """
        Дописывает трек в архив (без дубликатов).

        Вызывается ТОЛЬКО после успешного сохранения файла. Родительские
        каталоги создаются при записи; существующий файл не переписывается.

        Args:
            track: скачанный трек (Track или TrackShort)
            comment: необязательный комментарий '<артисты> - <название>'
        """
        normalized = track_id_of(track)
        if not normalized:
            return
        ids = self._ensure_loaded()
        if normalized in ids:
            return

        line = f"{ARCHIVE_PREFIX} {normalized}"
        note = " ".join(str(comment).split())  # без переносов строк
        if note:
            line += f"  # {note}"

        try:
            ensure_directory(self.path.parent)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except (OSError, FileSystemError) as e:
            # архив — удобство, а не обязательное условие: сбой записи не
            # отменяет уже сохранённый трек. FileSystemError (не OSError!) —
            # это ensure_directory при неудачном создании каталога.
            logger.warning(f"Не удалось дописать архив {self.path}: {e}")
            return
        ids.add(normalized)
