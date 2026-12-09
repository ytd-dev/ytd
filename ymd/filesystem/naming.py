"""
Формирование имен файлов и структуры каталогов по шаблону --path-pattern.

Плейсхолдеры синхронизированы с cli/parser.py и config.py:
{id}, {title}, {artists}, {artist}, {album}, {album_artist}, {track_number},
{track_number_padded}, {real_track_number}, {real_track_number_padded},
{disc_number}, {year}, {genre}, {duration}, {bitrate},
{extension}, {extension_no_dot}, {playlist}
"""

import re
from pathlib import Path
from typing import Any

from ymd.exceptions import PathError
from ymd.filesystem.paths import sanitize_filename

# Плейсхолдеры для шаблонов (должны совпадать с config.PATH_PLACEHOLDERS)
PLACEHOLDERS = {
    "{id}": "ID трека",
    "{title}": "Название трека",
    "{artists}": "Исполнители (через запятую)",
    "{artist}": "Первый исполнитель",
    "{album}": "Название альбома",
    "{album_artist}": "Исполнитель альбома",
    "{track_number}": "Номер трека (в многотомных релизах сквозной, 1..N)",
    "{track_number_padded}": "Номер трека (две цифры)",
    "{real_track_number}": "Номер трека из API (внутри тома)",
    "{real_track_number_padded}": "Номер трека из API (две цифры)",
    "{disc_number}": "Номер диска",
    "{year}": "Год выпуска",
    "{genre}": "Жанр",
    "{duration}": "Длительность (сек)",
    "{bitrate}": "Битрейт",
    "{extension}": "Расширение файла (например .mp3)",
    "{extension_no_dot}": "Расширение файла без точки (например mp3)",
    "{playlist}": "Название плейлиста (для источников-плейлистов)",
}

# Один проход подстановки: любой плейсхолдер вида {name} заменяется ровно один раз.
PLACEHOLDER_RE = re.compile(r"\{[a-z_]+\}")


class FileNamer:
    """
    Формирует имена файлов и структуру каталогов по шаблону.

    Args:
        unsafe_path: при True в компонентах пути сохраняются спецсимволы
            (точки, '&', '#' и т.п.), которые безопасный режим вырезает;
            '..' и управляющие символы запрещены в обоих режимах. Слеши
            внутри значений плейсхолдеров заменяются на '_' ВСЕГДА
            (см. _clean_value), независимо от unsafe_path: структуру
            каталогов задаёт только шаблон, а не значения трека.
    """

    def __init__(self, unsafe_path: bool = False):
        self.placeholders = PLACEHOLDERS
        self.unsafe_path = unsafe_path

    # Простые плейсхолдеры: плейсхолдер → (ключ track_info, значение по умолчанию)
    _SIMPLE_PLACEHOLDERS = {
        "{id}": ("id", "unknown"),
        "{title}": ("title", "Unknown Title"),
        "{album}": ("album", "Unknown Album"),
        "{year}": ("year", ""),
        "{genre}": ("genre", ""),
        "{duration}": ("duration", ""),
        "{bitrate}": ("bitrate", ""),
        "{playlist}": ("playlist", ""),
    }

    def format_filename(
        self,
        track_info: dict[str, Any],
        pattern: str,
        extension: str = ".mp3",
    ) -> str:
        """
        Форматирует путь к файлу по шаблону.

        Args:
            track_info: информация о треке (см. build_track_info)
            pattern: шаблон пути, напр. '{artists} - {album}/{track_number_padded} - {title}'
            extension: расширение итогового файла, напр. '.mp3'

        Returns:
            Относительный путь к файлу с расширением.

        Raises:
            PathError: если путь сформировать не удалось.
        """
        try:
            # extension == '' означает «нужно имя без расширения» (для --skip-existing)
            ext_with_dot = ""
            if extension:
                ext_with_dot = extension if extension.startswith(".") else f".{extension}"
            info = dict(track_info)
            info["extension"] = ext_with_dot
            info["extension_no_dot"] = ext_with_dot.lstrip(".")

            path_str = self._apply_placeholders(pattern, info)

            # Разбиваем на компоненты и очищаем каждый
            parts = [self._clean_component(part) for part in path_str.split("/") if part.strip()]
            if not parts:
                raise PathError("Пустой путь после обработки шаблона")

            # Расширение ДОБАВЛЯЕМ к последнему компоненту, а не через with_suffix
            # (with_suffix ломает названия с точками: 'Mr. Brightside' → 'Mr.mp3')
            last = parts[-1]
            if not last.lower().endswith(ext_with_dot.lower()):
                last = last + ext_with_dot
            parts[-1] = last

            return str(Path(*parts))

        except PathError:
            raise
        except Exception as e:
            raise PathError(f"Ошибка при формировании пути: {e}") from e

    def _clean_component(self, part: str) -> str:
        """
        Очищает один компонент пути с учётом флага unsafe_path.

        В безопасном режиме действуют ограничения Windows (sanitize_filename).
        В небезопасном режиме сохраняются точки и прочие символы, но убираются
        управляющие символы и обратные слеши (прямые уже разбиты split('/')).
        """
        part = part.strip()
        # '..' недопустим в обоих режимах (защита от «выхода» за output_dir)
        part = part.replace("..", "")
        if self.unsafe_path:
            part = re.sub(r"[\x00-\x1f\x7f]", "", part)
            # Оставляем «спецсимволы» (точки, & , # и т.п.), но физически невозможные
            # для Windows символы всё равно заменяем, иначе запись файла упадёт.
            # слеши здесь уже невозможны: _clean_value заменяет их в значениях,
            # _clean_path — в шаблоне, а компоненты режутся по '/' после этого.
            part = re.sub(r'[<>:"|?*]', "_", part)
            # Windows не допускает имён, оканчивающихся точкой (например '{extension}' пустой)
            return part.rstrip(".") or "unnamed"
        cleaned = sanitize_filename(part)
        return cleaned or "unnamed"

    def _clean_value(self, value: Any) -> str:
        """
        Очищает ЗНАЧЕНИЕ плейсхолдера до подстановки в шаблон.

        Подстановка выполняется ДО разбиения результата на компоненты, поэтому
        '/' или '\\\\' внутри названия («Ирано-иракская война / Уроки истории»,
        «A / B», имена артистов с дробью) иначе создали бы лишний подкаталог и
        исказили имя файла. Ограничения Windows для самих компонентов
        применяются позже (см. _clean_component), здесь убираем только
        управляющие символы и слеши.
        """
        text = str(value)
        text = re.sub(r"[\x00-\x1f\x7f]", "", text)
        text = re.sub(r"[/\\]+", "_", text)
        return text.strip()

    def _placeholder_values(self, track_info: dict[str, Any]) -> dict[str, str]:
        """
        Собирает готовое значение для каждого плейсхолдера.

        Значения считаются ОДИН раз, а затем подставляются одним проходом re.sub
        (см. _apply_placeholders): если в названии трека или имени артиста
        встречается подстрока вида '{album}', она не будет подменена повторно.
        """

        def _val(key: str, default: str = "") -> str:
            value = track_info.get(key)
            return self._clean_value(value) if value not in (None, "") else default

        values: dict[str, str] = {}
        for placeholder, (key, default) in self._SIMPLE_PLACEHOLDERS.items():
            values[placeholder] = _val(key, default)

        artists = [a for a in (track_info.get("artists") or []) if a]
        if artists:
            values["{artists}"] = ", ".join(self._clean_value(a) for a in artists)
            values["{artist}"] = self._clean_value(artists[0])
        else:
            values["{artists}"] = "Unknown Artist"
            values["{artist}"] = "Unknown Artist"

        album_artists = [a for a in (track_info.get("album_artists") or []) if a]
        values["{album_artist}"] = (
            ", ".join(self._clean_value(a) for a in album_artists)
            if album_artists
            else "Unknown Artist"
        )

        track_num = track_info.get("track_number")
        values["{track_number}"] = "" if track_num is None else str(track_num)
        values["{track_number_padded}"] = "" if track_num is None else f"{int(track_num):02d}"

        # Номер трека «как в API» (trackPosition.index): в многотомных релизах
        # это номер внутри тома, {track_number} тем временем сквозной.
        real_num = track_info.get("real_track_number", track_num)
        values["{real_track_number}"] = "" if real_num is None else str(real_num)
        values["{real_track_number_padded}"] = "" if real_num is None else f"{int(real_num):02d}"

        disc_num = track_info.get("disc_number")
        values["{disc_number}"] = "" if disc_num is None else str(disc_num)

        # Название плейлиста: заполняется только для источников-плейлистов
        # (см. ResolvedSource.playlist_title в api/resolver.py). В остальных
        # контекстах пустое значение — пустые сегменты пути убираются (_clean_path).
        values["{playlist}"] = _val("playlist")

        # Расширение (доступно и как {extension}, и как {extension_no_dot}).
        # Значения берутся «как есть»: пустая строка означает, что расширение не нужно.
        ext = track_info.get("extension")
        ext_no_dot = track_info.get("extension_no_dot")
        values["{extension}"] = str(ext) if ext is not None else ".mp3"
        values["{extension_no_dot}"] = str(ext_no_dot) if ext_no_dot is not None else "mp3"

        return values

    def _apply_placeholders(self, pattern: str, track_info: dict[str, Any]) -> str:
        """
        Подставляет значения трека в шаблон одним проходом.

        Последовательные str.replace() давали повторную подстановку: трек с
        названием «{album}» подставлялся в уже подставленный {album}, т.е. имя
        файла могло вырасти/исказиться. Неизвестный плейсхолдер остаётся текстом.
        """
        values = self._placeholder_values(track_info)
        result = PLACEHOLDER_RE.sub(lambda m: values.get(m.group(0), m.group(0)), pattern)

        return self._clean_path(result)

    def _clean_path(self, path: str) -> str:
        """Нормализует разделители и убирает пустые сегменты."""
        path = re.sub(r"[\\/]+", "/", path)
        path = path.strip("/")
        path = "/".join(p for p in path.split("/") if p.strip())
        return path

    def get_available_placeholders(self) -> dict[str, str]:
        """Возвращает список доступных плейсхолдеров."""
        return self.placeholders

    def get_base_name(self, track_info: dict[str, Any], pattern: str) -> str:
        """
        Возвращает базовое имя файла (без расширения) — используется
        для --skip-existing (сравнение по stem).
        """
        full = self.format_filename(track_info, pattern, extension="")
        return Path(full).name
