"""
Интеграционные тесты конвертера с НАСТОЯЩИМ ffmpeg.

Юнит-тесты (tests/test_converter.py) подменяют subprocess.run и проверяют
аргументы команды. Здесь же проверяется, что реальный ffmpeg действительно
выдаёт ожидаемый поток: ремукс FLAC из MP4, транскод AAC→MP3, смена битрейта
MP3→MP3 «на месте» (input_path == target) и то, что после работы не остаётся
временных '.part' файлов.

Тесты пропускаются, если ffmpeg не установлен.
"""

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from mutagen import MutagenError
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4

from ymd.core.converter import AudioConverter
from ymd.core.downloader import probe_bitrate
from ymd.core.quality import ConversionPlan

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="нужен установленный ffmpeg"
)


def run_ffmpeg(*args: str) -> None:
    """Прогон ffmpeg с проверкой кода возврата (генерация исходников)."""
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *args], capture_output=True, check=False
    )
    if result.returncode != 0:
        raise AssertionError(
            f"ffmpeg не сгенерировал файл: {result.stderr.decode('utf-8', 'replace')[-400:]}"
        )


def make_source(tmp_path: Path, name: str, *codec_args: str) -> Path:
    """Генерирует реальный аудиофайл в каталоге теста (имя уникально на тест)."""
    target = tmp_path / name
    run_ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=2", *codec_args, str(target))
    return target


@pytest.fixture
def mp3_source(tmp_path: Path, real_subprocess: None) -> Path:
    return make_source(tmp_path, "src.mp3", "-c:a", "libmp3lame", "-b:a", "128k")


@pytest.fixture
def m4a_source(tmp_path: Path, real_subprocess: None) -> Path:
    return make_source(tmp_path, "src.m4a", "-c:a", "aac", "-b:a", "128k")


@pytest.fixture
def flac_source(tmp_path: Path, real_subprocess: None) -> Path:
    return make_source(tmp_path, "src.flac", "-c:a", "flac")


@pytest.fixture
def mp4_flac_source(tmp_path: Path, real_subprocess: None) -> Path:
    """lossless FLAC в контейнере MP4 — то, что API отдаёт на '-q 2'."""
    return make_source(tmp_path, "src.mp4", "-c:a", "flac")


@pytest.fixture
def converter() -> AudioConverter:
    """Конвертер с ffmpeg из PATH (как в реальном запуске без --ffmpeg-path)."""
    return AudioConverter()


def plan_transcode(bitrate: int, **overrides: Any) -> ConversionPlan:
    plan = ConversionPlan(
        should_convert=True,
        output_extension=".mp3",
        target_codec="mp3",
        target_bitrate=bitrate,
        remux_only=False,
        reason="транскод в MP3",
    )
    for key, value in overrides.items():
        setattr(plan, key, value)
    return plan


def plan_remux(**overrides: Any) -> ConversionPlan:
    plan = ConversionPlan(
        should_convert=True,
        output_extension=".flac",
        target_codec="flac",
        target_bitrate=None,
        remux_only=True,
        reason="ремукс FLAC",
    )
    for key, value in overrides.items():
        setattr(plan, key, value)
    return plan


def no_part_files(directory: Path) -> None:
    """Ни '.part', ни мусора от прерванной конвертации не остаётся."""
    assert list(directory.glob("**/*.part")) == []


# --------------------------------------------------------------------------- #
#  Ремукс FLAC (MP4 → FLAC): поток копируется, битрейт остаётся lossless
# --------------------------------------------------------------------------- #


def test_flac_in_mp4_remuxes_to_flac(mp4_flac_source: Path, converter: AudioConverter) -> None:
    source = mp4_flac_source
    assert isinstance(MP4(source), MP4)

    result = converter.convert(source, plan_remux(source_container="mp4", source_codec="FLAC"))

    assert result.name == "src.flac"
    audio = FLAC(result)
    assert audio.info.length == pytest.approx(2.0, abs=0.2)
    assert audio.info.sample_rate == 44100
    # ремукс не перекодирует: исходный MP4 удалён, а FLAC читается
    assert not source.exists()
    no_part_files(result.parent)


# --------------------------------------------------------------------------- #
#  Транскод AAC (M4A) → MP3: на выходе CBR запрошенного битрейта
# --------------------------------------------------------------------------- #


def test_m4a_transcodes_to_mp3(m4a_source: Path, converter: AudioConverter) -> None:
    source = m4a_source

    result = converter.convert(
        source,
        plan_transcode(192, source_container="mp4", source_codec="aac", source_bitrate=128),
    )

    assert result.name == "src.mp3"
    assert isinstance(MP3(result), MP3)
    assert probe_bitrate(result) == pytest.approx(192, abs=12)
    assert not source.exists()
    no_part_files(result.parent)


# --------------------------------------------------------------------------- #
#  FLAC → MP3: lossless-источник становится CBR 320 (режим -q 320)
# --------------------------------------------------------------------------- #


def test_flac_transcodes_to_mp3(flac_source: Path, converter: AudioConverter) -> None:
    source = flac_source

    result = converter.convert(
        source, plan_transcode(320, source_container="flac", source_codec="FLAC")
    )

    assert result.name == "src.mp3"
    assert probe_bitrate(result) == pytest.approx(320, abs=12)
    assert not source.exists()
    no_part_files(result.parent)


# --------------------------------------------------------------------------- #
#  MP3 → MP3 «на месте»: input_path == target (битрейт меняется без потери файла)
# --------------------------------------------------------------------------- #


def test_mp3_bitrate_change_in_place(mp3_source: Path, converter: AudioConverter) -> None:
    source = mp3_source
    before = probe_bitrate(source)
    assert before == pytest.approx(128, abs=12)

    result = converter.convert(
        source,
        plan_transcode(192, source_container="mp3", source_codec="mp3", source_bitrate=128),
    )

    # файл не удалён и не задвоен: результат лежит по тому же пути
    assert result == source
    assert result.exists()
    assert probe_bitrate(result) == pytest.approx(192, abs=12)
    assert list(result.parent.glob("src*.mp3")) == [source]
    no_part_files(result.parent)


# --------------------------------------------------------------------------- #
#  probe_bitrate (--recheck) читает реальные файлы всех форматов
# --------------------------------------------------------------------------- #


def test_probe_bitrate_reads_real_files(
    mp3_source: Path, m4a_source: Path, flac_source: Path
) -> None:
    assert probe_bitrate(mp3_source) == pytest.approx(128, abs=12)
    assert probe_bitrate(m4a_source) == pytest.approx(128, abs=20)
    # у реального FLAC mutagen считает битрейт по размеру и длительности
    assert probe_bitrate(flac_source) > 0


def test_probe_bitrate_rejects_garbage(tmp_path: Path) -> None:
    broken = tmp_path / "broken.mp3"
    broken.write_bytes(b"not an mp3 at all")

    with pytest.raises(MutagenError):
        probe_bitrate(broken)
