"""
Загрузка и кэширование обложек альбомов.
"""

import hashlib
import logging
import re
import struct
from collections import OrderedDict
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from yandex_music import Client, Track

logger = logging.getLogger(__name__)

# Размер обложки по умолчанию: 600x600 — 95 КБ против 250 КБ у 1000x1000 и
# 2,1 МБ у оригинала, при этом для тегов и обложек в плеерах качества хватает.
DEFAULT_COVER_SIZE = "600x600"

# Потолок in-memory кэша обложек. Обложка 600x600 — ~100 КБ, 1000x1000 — ~250 КБ,
# поэтому 12 штук укладываются в пару мегабайт. Без потолка кэш хранит обложки
# всей дискографии: на прогоне в 5000 треков это сотни мегабайт в памяти.
MAX_MEMORY_COVERS = 12

# Лимиты файлового кэша ~/.ymd/covers: после записи новой обложки старые файлы
# вытесняются по mtime, пока кэш не уложится в оба лимита одновременно.
# 500 файлов / 100 МБ — с запасом на несколько дискографий; обложка 600x600
# ~100 КБ, значит лимит байтов обычно срабатывает раньше.
MAX_DISK_CACHE_FILES = 500
MAX_DISK_CACHE_BYTES = 100 * 1024 * 1024

# Яндекс отдаёт только фиксированные квадратные превью (плюс 'orig'). Если
# запрошенного размера нет (например 500x500), API отвечает 404, а не отдаёт
# промежуточную картинку, поэтому после запрошенного размера перебираем эти.
COVER_FALLBACK_SIZES = ("1000x1000", "600x600", "300x300", "200x200", "100x100")

# Запрашиваемый числовой размер 'NxN' (для сравнения с фактическим размером
# картинки; 'orig' и нестандартные формы под правило не попадают).
_REQUESTED_SIZE_RE = re.compile(r"^(\d+)x(\d+)$")

# Маркеры JPEG, которые не несут размеров кадра (DHT, DAC, JPG) — среди SOF-диапазона.
_JPEG_SKIP_MARKERS = (0xC4, 0xC8, 0xCC)


def _parse_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """
    Размеры картинки (ширина, высота) по «сырым» байтам — чистый stdlib.

    PNG: после сигнатуры идёт чанк IHDR; ширина и высота лежат в байтах 16..24
    как big-endian uint32.
    JPEG: проход по маркерам 0xFF до первого SOF*-сегмента кадра; сегменты DHT
    (0xC4), DAC (0xCC) и JPG (0xC8) пропускаются — размеров кадра в них нет.
    Выравнивающие 0xFF перед маркером пропускаются циклом (несколько подряд —
    тоже); EOI и начало энтропийных данных (SOS) обрывают поиск — размеры
    кадра дальше недостижимы.
    Высота и ширина читаются из полезной нагрузки SOF (точность 1 байт,
    затем высота и ширина — по 2 байта).

    Returns:
        (width, height) либо None, если формат не распознан или данные обрезаны.
    """
    # PNG: \x89PNG + длина/IHDR + ширина(4) + высота(4)
    if len(data) >= 24 and data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        return int(width), int(height)

    # JPEG: SOF-маркеры 0xC0..0xCF, кроме DHT/DAC/JPG
    if len(data) >= 4 and data[0] == 0xFF and data[1] == 0xD8:
        pos = 2
        end = len(data)
        while pos < end - 1:
            # В JPEG каждый маркер начинается с 0xFF: байт без этого префикса
            # — мусор (например, случайный 0xC0 в полезной нагрузке), а не
            # маркер. Без этого скана любой не-0xFF байт принимался за маркер.
            if data[pos] != 0xFF:
                pos += 1
                continue
            # Выравнивающие 0xFF перед маркером пропускаем ЦИКОМ: прежний код
            # съедал их попарно (marker == 0xFF -> continue) и на серии из
            # трёх и более 0xFF перед SOF мог пройти мимо самого маркера.
            while pos < end and data[pos] == 0xFF:
                pos += 1
            if pos >= end - 1:
                break
            marker = data[pos]
            pos += 1
            if marker in (0x00, 0x01) or 0xD0 <= marker <= 0xD8:
                continue  # stuffed-байт / маркеры без полезной нагрузки (RSTn, TEM, SOI...)
            if marker in (0xD9, 0xDA):
                # EOI или начало энтропийных данных (SOS): заголовки дальше не искать
                return None
            if pos + 2 > end:
                break
            segment_len = struct.unpack(">H", data[pos : pos + 2])[0]
            if 0xC0 <= marker <= 0xCF and marker not in _JPEG_SKIP_MARKERS:
                # SOF*: payload = длина(2) + точность(1) + высота(2) + ширина(2)
                if pos + 7 > end or segment_len < 7:
                    return None
                height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
                return int(width), int(height)
            if segment_len < 2:
                return None
            pos += segment_len
        return None

    return None


@dataclass
class CoverData:
    """Данные обложки."""

    data: bytes
    mime_type: str
    size: int
    hash: str

    @classmethod
    def from_bytes(cls, data: bytes, mime_type: str = "image/jpeg"):
        """Создает объект CoverData из байтов."""
        return cls(
            data=data,
            mime_type=mime_type,
            size=len(data),
            hash=hashlib.md5(data).hexdigest()[:8],
        )


def cover_candidates(size: str | None) -> list[str]:
    """
    Возвращает порядок попыток: сначала запрошенный размер, затем запасные.

    Args:
        size: запрошенный размер ('600x600', 'orig', '1000x1000', None = default)

    Returns:
        Список размеров без повторов; запрошенный — первым.
    """
    requested = (size or DEFAULT_COVER_SIZE).lower()
    candidates = [requested]
    candidates.extend(s for s in COVER_FALLBACK_SIZES if s != requested)
    return candidates


class CoverDownloader:
    """
    Загружает и кэширует обложки альбомов.

    Кэш считается по cover_uri (а не по ID трека): треки одного альбома имеют
    одну обложку, поэтому для альбома из 20 треков обложка скачивается один раз.

    In-memory кэш — LRU с ограничением по количеству: держим свежие обложки
    текущего альбома и не копим байты всех когда-либо просмотренных релизов
    (файловый кэш в ~/.ymd/covers при этом остаётся полным).
    """

    def __init__(self, client: Client, cache_dir: Path | None = None):
        self.client = client
        self.cache_dir = cache_dir or Path.home() / ".ymd" / "covers"
        # Каталог кэша создаётся ЛЕНИВО — в download_cover() перед первой
        # записью: загрузчик конструируется и для прогонов, где обложки не
        # качаются вовсе (--list-only, --dry-run, --recheck), а создавать
        # ~/.ymd/covers на диске всем им не нужно.
        self._cache: OrderedDict[str, CoverData] = OrderedDict()
        # cover_uri, для которых уже напечатано предупреждение о родном размере:
        # у треков альбома обложка одна, и из кэша предупреждение не дублируется.
        self._warned_native_sizes: set[str] = set()

    def _warn_native_size(self, cover_uri: str, size: str | None, cover: CoverData) -> None:
        """
        Предупреждение, если картинка меньше запрошенного N (один раз на cover_uri).

        Яндекс не апскелит: если у источника родной размер меньше запрошенного
        (например 300x300 при запросе 1000x1000), пользователь получает файл
        меньшего размера. Предупреждение печатается ровно один раз на обложку —
        в том числе при чтении из файлового/in-memory кэша на каждом треке альбома.
        """
        match = _REQUESTED_SIZE_RE.match((size or "").lower())
        if match is None or match.group(1) != match.group(2):
            return  # 'orig' или нестандартный размер — не сравниваем
        requested = int(match.group(1))
        if cover_uri in self._warned_native_sizes:
            return
        dims = _parse_image_dimensions(cover.data)
        if dims is None:
            return
        width, height = dims
        if max(width, height) < requested:
            self._warned_native_sizes.add(cover_uri)
            print(
                f"⚠️ Обложка: у источника максимум {width}x{height} (запрошено {requested}x{requested})"
            )

    def _remember(self, cache_key: str, cover_data: CoverData) -> None:
        """Кладёт обложку в LRU-кэш, вытесняя самую давнюю при переполнении."""
        self._cache[cache_key] = cover_data
        self._cache.move_to_end(cache_key)
        while len(self._cache) > MAX_MEMORY_COVERS:
            evicted, _ = self._cache.popitem(last=False)
            logger.debug(f"In-memory кэш обложек: вытеснен {evicted}")

    def download_cover(
        self,
        track: Track,
        size: str = DEFAULT_COVER_SIZE,
        use_cache: bool = True,
    ) -> CoverData | None:
        """
        Загружает обложку для трека.

        Args:
            track: Объект трека
            size: размер обложки ('200x200', '600x600', '1000x1000', 'orig').
                Если такого превью у Яндекса нет, берутся запасные размеры
                (см. cover_candidates), чтобы обложка всё равно была.
            use_cache: Использовать кэш

        Returns:
            CoverData или None, если обложка не найдена
        """
        try:
            cover_uri = getattr(track, "cover_uri", None)
            if not cover_uri:
                logger.debug(f"Нет обложки для трека {track.id}")
                return None

            cache_key = self._cache_key(cover_uri, size)

            # Проверяем in-memory кэш
            if use_cache and cache_key in self._cache:
                logger.debug(f"Обложка найдена в кэше: {track.id}")
                self._cache.move_to_end(cache_key)
                cached = self._cache[cache_key]
                self._warn_native_size(cover_uri, size, cached)
                return cached

            # Проверяем файловый кэш
            cache_file = self.cache_dir / f"{cache_key}.cache"
            if use_cache and cache_file.exists():
                with open(cache_file, "rb") as f:
                    data = f.read()
                if data:
                    cover_data = CoverData.from_bytes(data, self._detect_mime_type(data))
                    self._remember(cache_key, cover_data)
                    logger.debug(f"Обложка загружена из файлового кэша: {cache_file}")
                    self._warn_native_size(cover_uri, size, cover_data)
                    return cover_data

            logger.debug(f"Скачиваем обложку для трека {track.id}, размер {size}")
            for candidate in cover_candidates(size):
                cover_data = self._fetch_one(track, candidate)
                if cover_data is None:
                    continue
                if candidate != size.lower():
                    logger.debug(f"Размер {size} недоступен, взято превью {candidate}")
                if use_cache:
                    self._remember(cache_key, cover_data)
                    try:
                        # Ленивое создание каталога кэша (см. __init__).
                        self.cache_dir.mkdir(parents=True, exist_ok=True)
                        with open(cache_file, "wb") as f:
                            f.write(cover_data.data)
                    except OSError as e:
                        logger.debug(f"Не удалось сохранить кэш обложки: {e}")
                    else:
                        # лёгкая чистка после записи: держим ~/.ymd/covers в
                        # лимитах MAX_DISK_CACHE_FILES / MAX_DISK_CACHE_BYTES
                        prune_disk_cache(self.cache_dir)
                logger.debug(f"Обложка скачана: {len(cover_data.data)} байт ({candidate})")
                self._warn_native_size(cover_uri, size, cover_data)
                return cover_data

            logger.warning(f"Не удалось скачать обложку для трека {track.id}")
            return None

        except Exception as e:  # noqa: BLE001 — обложка не критична: трек скачивается без неё
            logger.error(f"Ошибка при загрузке обложки: {e}")
            return None

    def _fetch_one(self, track: Track, size: str) -> CoverData | None:
        """
        Пробует скачать одно превью заданного размера.

        Returns:
            CoverData или None, если такого превью нет (404) либо запрос не прошёл.
        """
        try:
            # Используем встроенный метод библиотеки
            cover_bytes = track.download_cover_bytes(size=size)
        except Exception as e:  # noqa: BLE001 — 404 на отсутствующее превью штатен, пробуем другой размер
            # Яндекс отвечает 404 на несуществующие превью — это штатная ситуация,
            # переходим к следующему размеру.
            logger.debug(f"Превью {size} недоступно для трека {track.id}: {e}")
            return None

        if not cover_bytes:
            return None
        return CoverData.from_bytes(cover_bytes, self._detect_mime_type(cover_bytes))

    @staticmethod
    def _cache_key(cover_uri: str, size: str | None) -> str:
        """
        Ключ кэша: обложка + запрошенный размер.

        Берётся основа cover_uri (без '%%'), поэтому все треки альбома делят одну
        запись, а разные запрошенные размеры не перекрывают друг друга.
        """
        base = cover_uri.split("%%")[0].rstrip("/")
        digest = hashlib.md5(f"{base}|{str(size or DEFAULT_COVER_SIZE).lower()}".encode())
        return digest.hexdigest()[:16]

    def _detect_mime_type(self, data: bytes) -> str:
        """Определяет MIME тип по магическим байтам."""
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data.startswith(b"\x89PNG"):
            return "image/png"
        if data.startswith(b"GIF"):
            return "image/gif"
        if data.startswith(b"RIFF") and len(data) > 12 and data[8:12] == b"WEBP":
            return "image/webp"
        return "image/jpeg"  # fallback

    def clear_cache(self):
        """Очищает кэш обложек."""
        self._cache.clear()
        if self.cache_dir.is_dir():
            for file in self.cache_dir.glob("*.cache"):
                # Файл мог исчезнуть между glob() и unlink() (или быть
                # недоступен) — чистка кэша не должна ронять вызывающий код.
                with suppress(OSError):
                    file.unlink()
        logger.debug("Кэш обложек очищен")


def prune_disk_cache(
    cache_dir: Path,
    max_files: int | None = None,
    max_bytes: int | None = None,
) -> int:
    """
    Вытесняет самые старые файлы *.cache, пока кэш не уложится в лимиты.

    Сортировка по mtime (старые первыми); обложка перезаписывается редко, а
    mtime файла = момент его записи, поэтому LRU по времени — достаточная
    политика для дискового кэша. Ошибки ФС не пробрасываются: чистка кэша не
    должна ронять скачивание.

    Returns:
        Число удалённых файлов (0 — чистить нечего).
    """
    if max_files is None:
        max_files = MAX_DISK_CACHE_FILES
    if max_bytes is None:
        max_bytes = MAX_DISK_CACHE_BYTES
    removed = 0
    try:
        entries: list[tuple[float, int, Path]] = []
        for file in cache_dir.glob("*.cache"):
            try:
                stat = file.stat()
            except OSError:
                continue
            entries.append((stat.st_mtime, stat.st_size, file))
        total_bytes = sum(size for _mtime, size, _file in entries)
        entries.sort(key=lambda item: item[0])  # старые первыми
        while entries and (len(entries) > max_files or total_bytes > max_bytes):
            _mtime, size, file = entries.pop(0)
            try:
                file.unlink()
            except OSError as e:
                logger.debug(f"Не удалось вытеснить кэш обложки {file}: {e}")
                continue
            total_bytes -= size
            removed += 1
    except OSError as e:
        logger.debug(f"Чистка кэша обложек не удалась: {e}")
    if removed:
        logger.debug(f"Кэш обложек: вытеснено {removed} старых файлов")
    return removed


def clear_cover_cache(cache_dir: Path | None = None) -> tuple[int, int]:
    """
    --clear-cache: удаляет СОДЕРЖИМОЕ ~/.ymd/covers и возвращает (файлов, байт).

    Трогает только файлы внутри каталога кэша обложек: ~/.ymd/.env и
    ~/.ymd/config.ini — соседние файлы, под удаление не попадают никогда.
    Отсутствующий каталог — не ошибка (кэш и так пуст).
    """
    directory = cache_dir if cache_dir is not None else Path.home() / ".ymd" / "covers"
    files = 0
    total_bytes = 0
    if not directory.is_dir():
        return 0, 0
    for entry in sorted(directory.iterdir()):
        if not entry.is_file():
            continue  # подкаталоги не трогаем
        try:
            size = entry.stat().st_size
            entry.unlink()
        except OSError as e:
            logger.warning(f"Не удалось удалить {entry}: {e}")
            continue
        files += 1
        total_bytes += size
    with suppress(OSError):
        directory.rmdir()  # каталог удалится, если опустел; иначе молча оставляем
    return files, total_bytes
