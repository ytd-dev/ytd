"""
Утилиты для работы с путями и файлами.

Здесь же — словари шаблонов по умолчанию для каждого типа источника
(см. task §3: контекстный выбор --path-pattern).
"""

import re
import unicodedata
from enum import Enum
from pathlib import Path

from ymd.exceptions import FileSystemError


class SourceType(str, Enum):
    """Тип распознанного источника (определяет LinkResolver, см. api/resolver.py)."""

    TRACK = "track"  # одиночный трек (--track-id, /track/<id>)
    ALBUM = "album"  # альбом целиком (--album-id, /album/<id>)
    ARTIST_DISCOGRAPHY = "artist_discography"  # дискография артиста (/artist/<id>)
    ARTIST_TRACKS = "artist_tracks"  # треки артиста (/artist/<id>/tracks, ar.<uuid>)
    ARTIST_PODCASTS = "artist_podcasts"  # подкасты артиста (/artist/<id>/podcasts)
    PLAYLIST = "playlist"  # любой плейлист (UUID, lk., старый формат, likes)


# Шаблоны --path-pattern по умолчанию: выбираются по типу источника,
# когда пользователь НЕ передал --path-pattern явно.
DEFAULT_PATTERNS = {
    SourceType.TRACK: "{artists} - {title}",
    SourceType.ALBUM: "{artists} - {album}/{track_number_padded} {artists} - {title}",
    SourceType.ARTIST_DISCOGRAPHY: "{artists}/{album}/{track_number_padded} {artists} - {title}",
    SourceType.ARTIST_TRACKS: "{artists}/{artists} - {title}",
    SourceType.ARTIST_PODCASTS: "{artists}/{artists} - {title}",
    SourceType.PLAYLIST: "{playlist}/{artists} - {title}",
}

# Как печатать тип источника в консоли (сообщение о выбранном шаблоне).
SOURCE_TYPE_LABELS = {
    SourceType.TRACK: "трек",
    SourceType.ALBUM: "альбом",
    SourceType.ARTIST_DISCOGRAPHY: "дискография артиста",
    SourceType.ARTIST_TRACKS: "треки артиста",
    SourceType.ARTIST_PODCASTS: "подкасты артиста",
    SourceType.PLAYLIST: "плейлист",
}

# Зарезервированные имена Windows: проверяется и голое имя, и имя с расширением
# («CON.txt» тоже недопустимо). Регистронезависимо.
_WINDOWS_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.IGNORECASE)

# Максимум БАЙТ в одном компоненте имени (лимит ext4 — 255 байт). Запас нужен под
# расширение (.flac) и временный суффикс '.part'.
MAX_COMPONENT_BYTES = 240


def _truncate_bytes(name: str, limit: int = MAX_COMPONENT_BYTES) -> str:
    """Обрезает строку по границе UTF-8, не разрывая многобайтовые символы."""
    raw = name.encode("utf-8")
    if len(raw) <= limit:
        return name
    return raw[:limit].decode("utf-8", errors="ignore")


def select_default_pattern(source_type: SourceType | str) -> str:
    """
    Возвращает шаблон пути по умолчанию для типа источника.

    Неизвестный тип трактуется как альбом (исторически ближайший шаблон v0.0.1).
    """
    try:
        return DEFAULT_PATTERNS[SourceType(source_type)]
    except (ValueError, KeyError):
        return DEFAULT_PATTERNS[SourceType.ALBUM]


def sanitize_filename(filename: str, replacement: str = "_") -> str:
    """
    Очищает имя файла от недопустимых символов.

    Args:
        filename: Исходное имя файла
        replacement: Символ для замены недопустимых

    Returns:
        Очищенное имя файла
    """
    # Нормализуем Unicode
    filename = unicodedata.normalize("NFKC", filename)

    # Удаляем управляющие символы
    filename = re.sub(r"[\x00-\x1f\x7f]", "", filename)

    # Оставляем только допустимые символы
    # Windows: \ / : * ? " < > |
    filename = re.sub(r'[<>:"/\\|?*]', replacement, filename)

    # Убираем хвостовые точки и пробелы вместе: Windows молча отбрасывает и то,
    # и другое, из-за чего «name.» и «name» становятся одним и тем же файлом.
    filename = filename.rstrip(" .").strip()

    # Ограничиваем длину по байтам UTF-8: лимит ext4 — 255 БАЙТ на компонент,
    # а не символов. 240 оставляет запас под расширение (.flac) и суффикс '.part'.
    filename = _truncate_bytes(filename).rstrip(" .").strip()

    # Зарезервированные имена Windows (CON, NUL, COM1...) недопустимы и с расширением:
    # файл «CON.mp3» создаётся, но читается только через \\?\ — для нас это битый путь.
    if _WINDOWS_RESERVED.match(filename):
        filename = "_" + filename

    return filename if filename else "untitled"


def sanitize_path(path: Path, replacement: str = "_") -> Path:
    """
    Очищает все компоненты пути.

    Args:
        path: Исходный путь
        replacement: Символ для замены

    Returns:
        Очищенный путь
    """
    parts = []
    for part in path.parts:
        clean_part = sanitize_filename(part, replacement)
        if clean_part:
            parts.append(clean_part)

    return Path(*parts) if parts else Path(".")


def ensure_directory(path: Path) -> None:
    """
    Создает директорию, если она не существует.

    Args:
        path: Путь к директории

    Raises:
        FileSystemError: Если не удалось создать директорию
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise FileSystemError(f"Не удалось создать директорию {path}: {e}") from e


def get_unique_filename(path: Path) -> Path:
    """
    Возвращает уникальное имя файла, добавляя число к дубликатам.

    Args:
        path: Исходный путь к файлу

    Returns:
        Уникальный путь к файлу
    """
    if not path.exists():
        return path

    parent = path.parent
    stem = path.stem
    suffix = path.suffix

    counter = 1
    while True:
        new_path = parent / f"{stem} ({counter}){suffix}"
        if not new_path.exists():
            return new_path
        counter += 1


def get_file_size(path: Path) -> int:
    """
    Возвращает размер файла.

    Args:
        path: Путь к файлу

    Returns:
        Размер файла в байтах

    Raises:
        FileSystemError: Если файл не существует или не удалось получить размер
    """
    try:
        return path.stat().st_size
    except OSError as e:
        raise FileSystemError(f"Не удалось получить размер файла {path}: {e}") from e


def format_size(size_bytes: int) -> str:
    """
    Форматирует размер в человекочитаемый вид.

    Args:
        size_bytes: Размер в байтах

    Returns:
        Отформатированная строка
    """
    size = float(size_bytes)
    for unit in ["B", "KB", "MB", "GB"]:
        if size < 1024.0:
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} TB"
