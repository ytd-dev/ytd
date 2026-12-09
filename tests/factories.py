"""
Фабрики моделей yandex_music, заглушка Client и синтетические аудио-файлы.

Всё офлайн: ни один хелпер не обращается в сеть и не запускает внешние процессы.
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

from yandex_music import (
    Album,
    Artist,
    ArtistAlbums,
    ArtistTracks,
    Client,
    Cover,
    FileDownloadInfo,
    FileInfo,
    LyricsInfo,
    LyricsMajor,
    Pager,
    Playlist,
    Track,
    TrackLyrics,
    TrackPosition,
    TrackShort,
    TracksList,
    User,
)

from ymd.config import AppConfig

# --------------------------------------------------------------------------- #
#  Модели Yandex Music
# --------------------------------------------------------------------------- #


def make_artist(artist_id: int = 1, name: str = "Artist One", **kwargs: Any) -> Artist:
    """Артист с минимально достаточным набором полей."""
    return Artist(id=artist_id, name=name, **kwargs)


def make_album(
    album_id: Any = "1193829",
    title: str = "Album X",
    artists: list[Artist] | None = None,
    year: int | None = 2015,
    genre: str | None = "rock",
    volume: int = 1,
    index: int = 1,
    **kwargs: Any,
) -> Album:
    """Альбом; `volume`/`index` задают track_position (диск и номер на диске)."""
    return Album(
        id=album_id,
        title=title,
        artists=artists if artists is not None else [make_artist()],
        year=year,
        genre=genre,
        track_position=TrackPosition(volume=volume, index=index),
        **kwargs,
    )


def make_track(
    track_id: str = "10994777",
    title: str = "Sapphire",
    artists: list[Artist] | None = None,
    albums: list[Album] | None = None,
    duration_ms: int = 251270,
    cover_uri: str | None = "avatars.yandex.net/get-music-content/28589/daef4251.a.1193829-1/%%",
    available: bool = True,
    **kwargs: Any,
) -> Track:
    """Полноценный Track (то, что возвращает client.tracks())."""
    return Track(
        id=track_id,
        title=title,
        artists=artists if artists is not None else [make_artist()],
        albums=albums if albums is not None else [make_album()],
        duration_ms=duration_ms,
        cover_uri=cover_uri,
        available=available,
        **kwargs,
    )


def make_track_short(
    track_id: str = "10994777",
    album_id: str = "1193829",
    client: Any = None,
    **kwargs: Any,
) -> TrackShort:
    """Короткая запись плейлиста: `id` + `album_id` → `track_id` вида 'id:album_id'.

    Поля `title` у TrackShort нет — именно поэтому ymd раскрывает короткие записи
    через client.tracks(). `client` нужен, чтобы работал fetch_track().
    """
    return TrackShort(id=track_id, timestamp="0", album_id=album_id, client=client, **kwargs)


def make_user(uid: int = 777, login: str = "mylogin") -> User:
    """Пользователь (владелец плейлиста)."""
    return User(uid=uid, login=login)


def make_playlist(
    kind: Any = "deadbeef-0000-1111-2222-333344445555",
    title: str = "My Playlist",
    owner: User | None = None,
) -> Playlist:
    """Плейлист пользователя (обязательное поле cover)."""
    return Playlist(
        cover=Cover(uri="avatars.yandex.net/get-music-content/x/%%", dir="x", version="1"),
        kind=kind,
        title=title,
        uid=777,
        owner=owner if owner is not None else make_user(),
        track_count=2,
    )


def make_tracks_list(short_tracks: list[TrackShort], uid: int = 777) -> TracksList:
    """Ответ client.users_likes_tracks(): TracksList с короткими треками."""
    return TracksList(uid=uid, revision=1, tracks=short_tracks)


def make_pager(total: Any, page: int = 0, per_page: int = 100) -> Pager:
    """Пагинатор. Реальный API отдаёт `total` строкой — herе можно передать и строку."""
    return Pager(total=total, page=page, per_page=per_page)


def make_pager_from_api(total: str, page: int = 0, per_page: int = 100) -> Pager:
    """Пагинатор «как из API»: total — строка (проверка _get_pager_total)."""
    raw: Any = total
    return Pager(total=raw, page=page, per_page=per_page)


def make_artist_albums(albums: list[Album], total: Any = None) -> ArtistAlbums:
    """Ответ client.albums_with_tracks."""
    return ArtistAlbums(
        albums=albums, pager=make_pager(total if total is not None else len(albums))
    )


def make_artist_tracks(tracks: list[Track], total: Any = None) -> ArtistTracks:
    """Ответ client.artists_tracks."""
    return ArtistTracks(
        tracks=tracks, pager=make_pager(total if total is not None else len(tracks))
    )


def make_lyrics_info(has_text: bool = True, has_sync: bool = False) -> LyricsInfo:
    """Наличие текстов у трека (поле `lyrics_info`)."""
    return LyricsInfo(has_available_text_lyrics=has_text, has_available_sync_lyrics=has_sync)


def make_track_lyrics(
    download_url: str = "https://example.invalid/lyrics.txt", client: Any = None
) -> TrackLyrics:
    """Ответ client.tracks_lyrics(): fetch_lyrics() качает текст по download_url."""
    return TrackLyrics(
        download_url=download_url,
        lyric_id=1,
        external_lyric_id="genius-1",
        writers=["Author"],
        major=LyricsMajor(id=1, name="genius", pretty_name="Genius"),
        client=client,
    )


def make_file_info(
    codec: str = "mp3",
    bitrate: int = 320,
    quality: str = "lossless",
    transport: str = "raw",
    track_id: str = "10994777",
    client: Any = None,
    url: str = "https://example.invalid/file",
) -> FileInfo:
    """Ответ client.tracks_file_info (в yandex-music 3.x download_info — один объект).

    `client` обязателен, если тест вызывает download_bytes(): FileDownloadInfo
    качает по url через client.request.retrieve().
    """
    return FileInfo(
        download_info=FileDownloadInfo(
            track_id=track_id,
            quality=quality,
            codec=codec,
            bitrate=bitrate,
            transport=transport,
            url=url,
            urls=[url],
            client=client,
        )
    )


# --------------------------------------------------------------------------- #
#  Заглушка Client
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
#  Заглушка Request (сеть: обложки, тексты, аудиофайлы)
# --------------------------------------------------------------------------- #


class FakeRequest:
    """
    Заглушка yandex_music Request: перехватывает retrieve()/download().

    Через него библиотека скачивает обложки (Track.download_cover_bytes),
    тексты (TrackLyrics.fetch_lyrics) и аудио (FileDownloadInfo.download_bytes),
    поэтому URL строятся настоящим кодом yandex_music — тесты видят их как есть.

    handler: bytes (отдавать всегда), исключение (поднимать),
    callable(url, timeout) -> bytes, либо список ответов по порядку.
    """

    def __init__(self, handler: Any = b"") -> None:
        self.handler: Any = handler
        self.calls: list[tuple[str, Any]] = []

    @property
    def urls(self) -> list[str]:
        return [url for url, _timeout in self.calls]

    def _next(self, url: str, timeout: Any) -> Any:
        handler = self.handler
        if isinstance(handler, list):
            index = len(self.calls) - 1
            handler = handler[index] if index < len(handler) else b""
        if isinstance(handler, BaseException):
            raise handler
        if callable(handler):
            return handler(url, timeout)
        return handler

    def retrieve(self, url: str, timeout: Any = None, **kwargs: Any) -> Any:
        self.calls.append((url, timeout))
        return self._next(url, timeout)

    def download(self, url: str, filename: str, timeout: Any = None, **kwargs: Any) -> None:
        self.calls.append((url, timeout))
        data = self._next(url, timeout)
        Path(filename).write_bytes(data if isinstance(data, bytes) else b"")


class FakeClient(Client):
    """
    Заглушка yandex_music.Client (наследник — чтобы проходить аннотации `client: Client`).

    Конструктор реального Client не вызывается: нет токена, нет сети, нет баннера версии.
    Каждый метод возвращает значение из `responses` (или `default`) и пишет вызов
    в `calls`: список кортежей (имя_метода, args, kwargs).
    Значение в `responses` может быть исключением (тогда оно поднимается) или
    callable (тогда вызывается с теми же аргументами).
    """

    def __init__(
        self,
        responses: dict[str, Any] | None = None,
        default: Any = None,
        request: FakeRequest | None = None,
    ) -> None:
        self.responses: dict[str, Any] = dict(responses or {})
        self.default = default
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.token = "fake-token"
        self.account_uid: Any = 777
        self._request: Any = request if request is not None else FakeRequest()

    @property
    def request(self) -> Any:
        """Заглушка Request (у настоящего Client это свойство)."""
        return self._request

    # --- инфраструктура -------------------------------------------------- #

    def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((name, args, kwargs))
        if name in self.responses:
            value = self.responses[name]
            if isinstance(value, BaseException):
                raise value
            if callable(value):
                return value(*args, **kwargs)
            return value
        return self.default

    def names(self) -> list[str]:
        """Имена вызванных методов (в порядке вызова)."""
        return [name for name, _args, _kwargs in self.calls]

    def kwargs_of(self, name: str, index: int = 0) -> dict[str, Any]:
        """kwargs n-го вызова метода."""
        return [c for c in self.calls if c[0] == name][index][2]

    def args_of(self, name: str, index: int = 0) -> tuple[Any, ...]:
        """args n-го вызова метода."""
        return [c for c in self.calls if c[0] == name][index][1]

    def call_count(self, name: str) -> int:
        """Сколько раз вызывали метод."""
        return sum(1 for c in self.calls if c[0] == name)

    # --- методы, которые использует ymd ---------------------------------- #

    def tracks(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("tracks", *args, **kwargs)

    def tracks_file_info(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("tracks_file_info", *args, **kwargs)

    def album(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("album", *args, **kwargs)

    def albums(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("albums", *args, **kwargs)

    def artist(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("artist", *args, **kwargs)

    def artists(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("artists", *args, **kwargs)

    def albums_with_tracks(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("albums_with_tracks", *args, **kwargs)

    def artists_direct_albums(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("artists_direct_albums", *args, **kwargs)

    def artists_tracks(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("artists_tracks", *args, **kwargs)

    def playlist(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("playlist", *args, **kwargs)

    def users_playlists(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("users_playlists", *args, **kwargs)

    def users_playlists_list(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("users_playlists_list", *args, **kwargs)

    def users_likes_tracks(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("users_likes_tracks", *args, **kwargs)

    def users(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("users", *args, **kwargs)

    def tracks_lyrics(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("tracks_lyrics", *args, **kwargs)


def call_names(client: FakeClient) -> list[str]:
    """Список имён вызванных методов заглушки."""
    return client.names()


# --------------------------------------------------------------------------- #
#  Синтетические аудио-файлы (без ffmpeg)
# --------------------------------------------------------------------------- #


def mp3_bytes(frames: int = 6) -> bytes:
    """Каркас MPEG-1 Layer III 128 kbps / 44.1 kHz / stereo (читается mutagen)."""
    header = bytes([0xFF, 0xFB, 0x90, 0x00])
    return (header + b"\x00" * 413) * frames


def flac_bytes(sample_rate: int = 44100, total_samples: int = 44100) -> bytes:
    """Минимальный FLAC: 'fLaC' + последний блок STREAMINFO (теги добавит mutagen)."""

    def pack(values: list[int], widths: list[int]) -> bytes:
        out = 0
        for value, width in zip(values, widths, strict=True):
            out = (out << width) | value
        return out.to_bytes((sum(widths) + 7) // 8, "big")

    stream_info = struct.pack(">HH", 4096, 4096)
    stream_info += (0).to_bytes(3, "big") + (0).to_bytes(3, "big")
    stream_info += pack([sample_rate, 1, 15, total_samples], [20, 3, 5, 36])
    stream_info += b"\x00" * 16
    block = bytes([0x80]) + len(stream_info).to_bytes(3, "big") + stream_info
    return b"fLaC" + block


def m4a_bytes() -> bytes:
    """Минимальный корректный M4A (ftyp + moov/mvhd) — читается и правится mutagen."""

    def atom(name: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", 8 + len(payload)) + name + payload

    body = (
        b"\x00" * 4
        + struct.pack(">II", 0, 0)
        + struct.pack(">II", 1000, 0)
        + struct.pack(">I", 0x00010000)
        + struct.pack(">H", 0x0100)
        + b"\x00" * 10
        + struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
        + b"\x00" * 24
        + struct.pack(">I", 2)
    )
    ftyp = atom(b"ftyp", b"M4A " + b"\x00\x00\x00\x00" + b"M4A " + b"mp42")
    return ftyp + atom(b"moov", atom(b"mvhd", body))


def make_config(**overrides: Any) -> AppConfig:
    """AppConfig со значениями по умолчанию + переопределениями теста."""
    return AppConfig(**overrides)


def jpeg_bytes(payload: int = 32) -> bytes:
    """Минимальный «JPEG»: SOI + произвольные байты (для детекта MIME)."""
    return b"\xff\xd8\xff" + bytes(range(payload % 256)) * (payload // 256 + 1) + b"\xff\xd9"


def png_bytes() -> bytes:
    """Минимальный PNG (подпись + IHDR)."""
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * 20


def webp_bytes() -> bytes:
    """Минимальный WEBP (RIFF....WEBP)."""
    return b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 16


def write_bytes(path: Path, data: bytes) -> Path:
    """Записывает байты в файл и возвращает путь."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def fake_ffmpeg_binary(directory: Path) -> str:
    """
    Путь к «исполняемому» ffmpeg-пустышке для офлайн-тестов.

    _resolve_binary проверяет явный путь как is_file() + os.access(X_OK):
    достаточно пустого файла (на Windows os.access(X_OK) сводится к проверке
    существования, расширение .exe не требуется; на POSIX нужен бит исполнения).
    Процесс в таких тестах всё равно мокается (FakeFFmpeg), содержимое не важно.
    Пустышка убирает зависимость тестов от реального ffmpeg в PATH: на машине
    без ffmpeg в PATH голый AudioConverter(ffmpeg_path="ffmpeg") через
    shutil.which() получил бы None и конвертация «молча» не запустилась бы.
    """
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / "ffmpeg"
    binary.write_bytes(b"")
    binary.chmod(0o755)
    return str(binary)
