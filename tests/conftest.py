"""
Общие фикстуры тестов ymd.

Гарантии, которые дают автосрабатывающие фикстуры:
  * сеть недоступна (requests мгновенно падает);
  * subprocess.run не запускается (ffmpeg подменяется явно в tests/test_converter.py);
  * Path.home() указывает во временный каталог, поэтому ~/.ymd не создаётся.
"""

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import requests
from factories import (
    FakeClient,
    fake_ffmpeg_binary,
    flac_bytes,
    make_config,
    mp3_bytes,
    write_bytes,
)

from ymd.config import AppConfig
from ymd.core.converter import AudioConverter
from ymd.core.downloader import TrackDownloader
from ymd.metadata.covers import CoverDownloader
from ymd.metadata.lyrics import LyricsDownloader


@pytest.fixture(autouse=True)
def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Запрещает любые HTTP-запросы: тест, полезший в сеть, падает сразу."""

    def _blocked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Сетевые запросы в тестах запрещены")

    for name in ("get", "post", "put", "delete", "head", "options", "patch", "request"):
        monkeypatch.setattr(requests, name, _blocked)
    monkeypatch.setattr(requests.Session, "request", _blocked)


_REAL_SUBPROCESS_RUN = subprocess.run


@pytest.fixture(autouse=True)
def block_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    """Запрещает запуск реальных процессов (ffmpeg и т.п.)."""

    def _blocked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run должен быть замокирован в тесте")

    monkeypatch.setattr(subprocess, "run", _blocked)


@pytest.fixture
def real_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    """Возвращает настоящий subprocess.run — для интеграционных тестов с ffmpeg."""
    monkeypatch.setattr(subprocess, "run", _REAL_SUBPROCESS_RUN)


@pytest.fixture(autouse=True)
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Домашний каталог — временный, чтобы кэш обложек не писался в ~/.ymd."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    return home


@pytest.fixture
def fake_client() -> FakeClient:
    """Пустая заглушка yandex_music.Client (ответы настраивает тест)."""
    return FakeClient()


@pytest.fixture
def mp3_file(tmp_path: Path) -> Path:
    """Синтетический MP3 128 kbps, который читает mutagen."""
    return write_bytes(tmp_path / "source.mp3", mp3_bytes())


@pytest.fixture
def flac_file(tmp_path: Path) -> Path:
    """Синтетический FLAC (только STREAMINFO), который читает mutagen."""
    return write_bytes(tmp_path / "source.flac", flac_bytes())


@pytest.fixture
def out_dir(tmp_path: Path) -> Path:
    """Каталог назначения для тестов загрузчика."""
    path = tmp_path / "out"
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def downloader_for(fake_client: FakeClient, tmp_path: Path) -> Callable[..., TrackDownloader]:
    """
    Фабрика TrackDownloader с внедрёнными зависимостями.

    ffmpeg не ищется в системе (ffmpeg_path задан явно), кэш обложек — во временном
    каталоге, поэтому тесты не трогают ~/.ymd и не запускают процессы.
    """

    def factory(**config_overrides: Any) -> TrackDownloader:
        config: AppConfig = make_config(output_dir=str(tmp_path / "out"), **config_overrides)
        (tmp_path / "out").mkdir(parents=True, exist_ok=True)
        return TrackDownloader(
            fake_client,
            config,
            cover_downloader=CoverDownloader(fake_client, cache_dir=tmp_path / "covers"),
            lyrics_downloader=LyricsDownloader(fake_client),
            converter=AudioConverter(ffmpeg_path=fake_ffmpeg_binary(tmp_path / "bin")),
        )

    return factory
