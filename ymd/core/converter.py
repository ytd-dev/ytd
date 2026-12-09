"""
Конвертация аудиофайлов через ffmpeg.

Политика:
  * ffmpeg проверяется лениво — только когда реально нужна конвертация
    (ошибка «ffmpeg не найден» не должна мешать скачиванию);
  * remux-only (FLAC в MP4 → FLAC) выполняется без перекодирования (-c:a copy);
  * транскодирование в MP3 идёт с точным целевым битрейтом CBR
    (-c:a libmp3lame -b:a Nk), входом может быть любой поток API:
    AAC/MP3 или lossless FLAC (в том числе FLAC в контейнере MP4);
    теги исходника переносятся во временный файл (-map_metadata 0),
    финальные теги поверх пишет metadata/tags.py;
  * сбой конвертации не прерывает загрузку: файл остаётся в исходном формате.
"""

import contextlib
import logging
import os
import shutil
import subprocess
from pathlib import Path

from ymd.core.quality import ConversionPlan
from ymd.exceptions import ConversionError
from ymd.filesystem.paths import get_unique_filename

logger = logging.getLogger(__name__)

# FFmpeg выбирает контейнер по расширению выходного файла. Результат конвертации
# пишется в промежуточный '<имя>.part' — расширение незнакомое, и ffmpeg 8.x
# наотказывается угадывать формат ('Error initializing the muxer ...: Invalid
# argument'). Поэтому контейнер задаётся явно ключом '-f' по плановому расширению.
FFMPEG_MUXERS = {
    ".mp3": "mp3",
    ".flac": "flac",
    ".m4a": "ipod",
    ".mp4": "mp4",
    ".aac": "adts",
}

# Команды установки для подсказки пользователю: без ffmpeg программа остаётся
# работоспособной, но без конвертации в MP3 и ремукса FLAC (контракт README §2.1).
FFMPEG_INSTALL_HINTS: tuple[tuple[str, str], ...] = (
    ("Windows", "winget install Gyan.FFmpeg  (или: scoop install ffmpeg)"),
    ("Linux (Debian/Ubuntu)", "sudo apt update && sudo apt install -y ffmpeg"),
    ("macOS", "brew install ffmpeg"),
)

# Таймаут одного запуска ffmpeg, секунд: FLAC-альбом на 10+ томов транскодируется
# минуты, но «часовые» проасы ffmpeg не нужны. Именованная константа — чтобы
# порог можно было найти и подкрутить, не вычитывая его из тела subprocess.run.
FFMPEG_TIMEOUT = 600


def ffmpeg_missing_message(reason: str | None = None) -> str:
    """Текст предупреждения об отсутствии ffmpeg: последствия и команды установки."""
    width = max(len(label) for label, _ in FFMPEG_INSTALL_HINTS)
    lines = [
        "⚠️  ffmpeg не найден — программа работает неполно:",
        "    конвертация в MP3 и ремукс FLAC недоступны; треки будут сохранены",
        "    в нативном формате API (.m4a/.mp4), без гарантированного .mp3/.flac.",
        "    Скачивание продолжается, прерывать прогон не нужно.",
    ]
    if reason:
        lines.append(f"    Он нужен для: {reason}.")
    lines.append("    Установка:")
    lines.extend(f"      {label:<{width}}  {command}" for label, command in FFMPEG_INSTALL_HINTS)
    return "\n".join(lines)


def _resolve_binary(path: str) -> str | None:
    """
    Проверяет явный путь к ffmpeg: существует ли исполняемый файл.

    Запускать строку из конфигурации «как есть» нельзя: файл может быть каталогом,
    отсутствовать или не иметь бита исполнения (тогда subprocess.run даёт
    непонятную OSError). Имя без разделителей ищем в PATH через shutil.which.
    """
    candidate = Path(path)
    if candidate.is_file():
        try:
            executable = os.access(candidate, os.X_OK)
        except OSError:  # недоступная статистика (сеть, права) — считаем не исполняемым
            executable = False
        return str(candidate) if executable else None
    return shutil.which(path)


class AudioConverter:
    """
    Конвертирует загруженные файлы согласно ConversionPlan.

    Args:
        ffmpeg_path: явный путь к ffmpeg (по умолчанию ищется в PATH)
    """

    def __init__(self, ffmpeg_path: str | None = None):
        self._ffmpeg_path = ffmpeg_path
        self._resolved: str | None = None
        self._probed = False
        self._warned_missing = False

    @property
    def ffmpeg_path(self) -> str | None:
        """
        Путь к ffmpeg (None, если не найден или не исполняется).

        Результат запоминается: без этого каждый трек давал бы stat() и обход
        PATH (а при явном пути — ещё и проверку прав), что на больших прогонах
        превращается в тысячи лишних обращений к файловой системе.
        """
        if not self._probed:
            if self._ffmpeg_path:
                self._resolved = _resolve_binary(self._ffmpeg_path)
            else:
                self._resolved = shutil.which("ffmpeg")
            self._probed = True
        return self._resolved

    def ffmpeg_available(self) -> bool:
        """True, если ffmpeg доступен."""
        return self.ffmpeg_path is not None

    def warn_ffmpeg_missing(self) -> bool:
        """Печатает предупреждение с командами установки.

        Возвращает True, если ffmpeg не найден (т.е. предупреждение показано).
        Дальнейшие convert() повторяют его только в логе: текст на прогон один.
        """
        if self.ffmpeg_available():
            return False
        print(ffmpeg_missing_message())
        self._warned_missing = True
        return True

    def convert(self, input_path: Path, plan: ConversionPlan, overwrite: bool = False) -> Path:
        """
        Приводит файл к плану и возвращает итоговый путь.

        Если ffmpeg нужен, но не найден — печатает понятную ошибку и оставляет
        файл в исходном формате (загрузка продолжается).

        Args:
            input_path: скачанный файл (нативное расширение кодека API)
            plan: решение о сохранении из core.quality.decide_quality
            overwrite: перезаписывать существующий целевой файл (--overwrite).
                Без флага чужие файлы не затираются: берётся свободное имя,
                а ffmpeg вызывается с '-n' (запрет перезаписи).

        Returns:
            Финальный путь к файлу (input_path, если конвертация не нужна
            или не удалась).

        Raises:
            ConversionError: только при критическом сбое записи файла.
        """
        target = input_path.with_name(input_path.stem + plan.output_extension)

        if not plan.should_convert:
            # Просто переименовываем нативный файл в плановое расширение
            if input_path != target:
                if target.exists() and not overwrite:
                    target = get_unique_filename(target)
                try:
                    shutil.move(str(input_path), str(target))
                except OSError as e:
                    raise ConversionError(
                        f"Не удалось переименовать {input_path.name} в {target.name}: {e}"
                    ) from e
            return target

        ffmpeg = self.ffmpeg_path
        if not ffmpeg:
            # предупреждение — одно на прогон: его печатает ещё main() до начала
            # закачки (warn_ffmpeg_missing), иначе пользователь узнавал бы об
            # отсутствии ffmpeg только на первом же треке
            if not self._warned_missing:
                print(ffmpeg_missing_message(plan.reason))
                self._warned_missing = True
            logger.warning("ffmpeg не найден — файл остаётся в исходном формате")
            return input_path

        # '-y' только когда пользователь явно разрешил перезапись (--overwrite);
        # иначе '-n' — ffmpeg не имеет права затирать существующий файл.
        # FFmpeg пишет в соседний '.part', а готовый результат атомарно
        # переставляется в target (os.replace) — см. конец метода.
        partial = target.with_name(target.name + ".part")
        self._cleanup_partial(partial)  # мусор от прошлого прерванного запуска
        args = [ffmpeg, "-y" if overwrite else "-n", "-i", str(input_path), "-vn"]

        if plan.remux_only:
            args += ["-map", "0:a:0", "-c:a", "copy"]
        else:
            # v0.0.2: входом может быть любой поток API — AAC/MP3 или lossless
            # FLAC (в том числе FLAC в контейнере MP4). libmp3lame с -b:a Nk
            # даёт ровно CBR; '-map_metadata 0' переносит теги исходника во
            # временный файл (финальные теги поверх пишет metadata/tags.py).
            args += ["-c:a", "libmp3lame"]
            if plan.target_bitrate:
                args += ["-b:a", f"{plan.target_bitrate}k"]
            args += ["-map_metadata", "0"]
            logger.info(f"[FFmpeg] Транскодирование: {plan.ffmpeg_action()}")

        # Контейнер задаётся явно: ffmpeg не умеет угадывать его по '.part'.
        muxer = FFMPEG_MUXERS.get(plan.output_extension)
        if muxer:
            args += ["-f", muxer]
        args += [str(partial)]

        logger.debug(f"ffmpeg: {' '.join(args)}")

        # Файл, который существовал ДО запуска ffmpeg, не считается результатом
        # конвертации: при '-n' ffmpeg не пишет в target. Более того, ffmpeg 9.x
        # на существующем файле с '-n' возвращает код 0 («already exists. Exiting»),
        # поэтому успех проверяем и по коду возврата, и по признаку «файл был создан
        # сейчас». Иначе чужой target остался бы, а входной файл был бы удалён зря.
        # Исключение — конвертация на месте (MP3 320 -> MP3 192): здесь target и есть
        # наш только что скачанный вход, и «существовал до» не защищает чужой файл.
        target_existed_before = target.exists() and target != input_path

        try:
            result = subprocess.run(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=FFMPEG_TIMEOUT,
                check=False,  # код возврата разбирается ниже: нужен '.part', а не исключение
            )
        except subprocess.TimeoutExpired:
            logger.error("ffmpeg: превышен таймаут конвертации")
            self._cleanup_partial(partial)
            return input_path
        except OSError as e:
            logger.error(f"ffmpeg: не удалось запустить процесс: {e}")
            self._cleanup_partial(partial)
            return input_path
        except BaseException:
            # Ctrl+C внутри ffmpeg: в целевой папке не должен оставаться
            # ни частичный '.part', ни недописанный целевой файл (§1.3).
            self._cleanup_partial(partial)
            raise

        conversion_ok = result.returncode == 0 and partial.exists() and partial.stat().st_size > 0
        if conversion_ok and target_existed_before and not overwrite:
            # Пользователь не разрешил перезапись — чужой target не трогаем.
            conversion_ok = False

        if not conversion_ok:
            if target_existed_before and not overwrite:
                logger.warning(f"ffmpeg: целевой файл уже существует, не перезаписываем: {target}")
                print(
                    f"  ⚠️ Файл уже существует (без --overwrite не перезаписываем): "
                    f"{target.name}, оставляем исходник {input_path.name}"
                )
            else:
                stderr = (result.stderr or b"").decode("utf-8", "replace")
                logger.error(f"ffmpeg завершися с ошибкой {result.returncode}: {stderr[-400:]}")
                print(
                    f"  ⚠️  Конвертация не удалась, сохраняем в исходном формате: {input_path.name}"
                )
            self._cleanup_partial(partial)
            return input_path

        # Успех: частичный файл становится целевым одной атомарной операцией.
        # Пока ffmpeg писал, целевого файла не существовало — читатель (плеер,
        # --skip-existing, --recheck) не может увидеть половину работы.
        try:
            os.replace(partial, target)
        except OSError as e:
            self._cleanup_partial(partial)
            raise ConversionError(f"Не удалось завершить конвертацию в {target}: {e}") from e

        # Успех — удаляем исходник. При конвертации на месте (input_path == target)
        # исходник и есть результат: os.replace уже записал туда новый поток, и
        # unlink() удал бы только что готовый файл.
        if input_path != target:
            with contextlib.suppress(OSError):
                input_path.unlink()

        logger.debug(f"Конвертировано: {input_path.name} → {target.name}")
        return target

    def _cleanup_partial(self, path: Path) -> None:
        """Удаляет незавершённый выходной файл."""
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            logger.warning(f"Не удалось удалить {path}: {e}")

    def ensure_ffmpeg(self) -> None:
        """
        Явная проверка ffmpeg (для --debug/предварительной проверки).

        Raises:
            ConversionError: если ffmpeg не найден.
        """
        if not self.ffmpeg_available():
            raise ConversionError(
                "ffmpeg не найден в PATH. Установите ffmpeg (https://ffmpeg.org) — "
                "он требуется для конвертации в MP3 и ремукса FLAC."
            )
