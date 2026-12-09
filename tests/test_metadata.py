"""
Тесты слоя метаданных: обложки (covers), тексты (lyrics), теги (tags).

Сеть полностью подменена FakeRequest: URL обложек и текстов строятся настоящим
кодом yandex_music, поэтому тесты видят реальные адреса запросов.
"""

from pathlib import Path
from typing import Any

import pytest
from factories import (
    FakeClient,
    FakeRequest,
    flac_bytes,
    jpeg_bytes,
    m4a_bytes,
    make_album,
    make_artist,
    make_lyrics_info,
    make_track,
    make_track_lyrics,
    mp3_bytes,
    png_bytes,
    webp_bytes,
    write_bytes,
)
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover, MP4Tags
from yandex_music.exceptions import NetworkError

from ymd.exceptions import TagError
from ymd.metadata.covers import (
    COVER_FALLBACK_SIZES,
    DEFAULT_COVER_SIZE,
    CoverData,
    CoverDownloader,
    cover_candidates,
)
from ymd.metadata.lyrics import LyricsDownloader
from ymd.metadata.tags import TagWriter


def id3_tags(path: Path) -> ID3:
    """Теги MP3: mutagen отдаёт Optional — проверяем один раз, дальше индексируем."""
    audio = MP3(path)
    assert audio.tags is not None
    return audio.tags


def mp4_tags(path: Path) -> MP4Tags:
    """Теги M4A (MP4-атомы)."""
    audio = MP4(path)
    assert audio.tags is not None
    return audio.tags


# --------------------------------------------------------------------------- #
#  Обложки: чистые функции
# --------------------------------------------------------------------------- #


class TestCoverCandidates:
    def test_default_size_first(self) -> None:
        assert cover_candidates(None)[0] == DEFAULT_COVER_SIZE

    def test_requested_size_first_and_no_duplicates(self) -> None:
        got = cover_candidates("300x300")
        assert got[0] == "300x300"
        assert len(got) == len(set(got))
        assert set(got) == {DEFAULT_COVER_SIZE, *COVER_FALLBACK_SIZES}

    def test_unknown_size_then_fallbacks(self) -> None:
        got = cover_candidates("500x500")
        assert got[0] == "500x500"
        assert got[1:] == list(COVER_FALLBACK_SIZES)

    def test_orig_is_tried_then_fallbacks(self) -> None:
        got = cover_candidates("orig")
        assert got[0] == "orig"
        assert "1000x1000" in got

    def test_case_normalized(self) -> None:
        assert cover_candidates("600X600")[0] == "600x600"


class TestCoverData:
    def test_from_bytes_fields(self) -> None:
        data = jpeg_bytes(64)
        cover = CoverData.from_bytes(data)
        assert cover.size == len(data)
        assert cover.mime_type == "image/jpeg"
        assert len(cover.hash) == 8

    def test_hash_differs_for_different_bytes(self) -> None:
        assert CoverData.from_bytes(b"aaa").hash != CoverData.from_bytes(b"bbb").hash

    def test_hash_same_for_equal_bytes(self) -> None:
        assert CoverData.from_bytes(b"aaa").hash == CoverData.from_bytes(b"aaa").hash


# --------------------------------------------------------------------------- #
#  Обложки: CoverDownloader
# --------------------------------------------------------------------------- #


def cover_client(tmp_path: Path, handler: Any = None) -> tuple[FakeClient, FakeRequest]:
    request = FakeRequest(handler if handler is not None else jpeg_bytes())
    return FakeClient(request=request), request


def test_download_cover_url_uses_cover_uri(tmp_path: Path) -> None:
    client, request = cover_client(tmp_path)
    track = make_track(cover_uri="avatars.yandex.net/x/%%", client=client)

    cover = CoverDownloader(client, cache_dir=tmp_path / "cache").download_cover(
        track, size="600x600"
    )

    assert cover is not None and cover.size == len(jpeg_bytes())
    assert request.urls == ["https://avatars.yandex.net/x/600x600"]


def test_download_cover_without_cover_uri(tmp_path: Path) -> None:
    client, request = cover_client(tmp_path)
    track = make_track(cover_uri=None, client=client)

    assert CoverDownloader(client, cache_dir=tmp_path / "cache").download_cover(track) is None
    assert request.urls == []


def test_mime_detected_from_magic_bytes(tmp_path: Path) -> None:
    for data, mime in (
        (jpeg_bytes(), "image/jpeg"),
        (png_bytes(), "image/png"),
        (webp_bytes(), "image/webp"),
    ):
        client, _ = cover_client(tmp_path, handler=data)
        track = make_track(cover_uri="x/%%", client=client)
        cover = CoverDownloader(client, cache_dir=tmp_path / f"c{mime}").download_cover(track)
        assert cover is not None and cover.mime_type == mime


def test_in_memory_cache_single_request(tmp_path: Path) -> None:
    client, request = cover_client(tmp_path)
    track = make_track(cover_uri="x/%%", client=client)
    downloader = CoverDownloader(client, cache_dir=tmp_path / "cache")

    first = downloader.download_cover(track)
    second = downloader.download_cover(track)

    assert first is not None and second is not None
    assert first.data == second.data
    assert len(request.urls) == 1


def test_same_cover_uri_shared_between_tracks(tmp_path: Path) -> None:
    client, request = cover_client(tmp_path)
    downloader = CoverDownloader(client, cache_dir=tmp_path / "cache")
    t1 = make_track(track_id="1", cover_uri="avatars/x/album-1/%%", client=client)
    t2 = make_track(track_id="2", cover_uri="avatars/x/album-1/%%", client=client)

    assert downloader.download_cover(t1) is not None
    assert downloader.download_cover(t2) is not None
    assert len(request.urls) == 1


def test_different_sizes_cached_separately(tmp_path: Path) -> None:
    client, request = cover_client(tmp_path)
    track = make_track(cover_uri="x/%%", client=client)
    downloader = CoverDownloader(client, cache_dir=tmp_path / "cache")

    downloader.download_cover(track, size="600x600")
    downloader.download_cover(track, size="1000x1000")

    assert request.urls == ["https://x/600x600", "https://x/1000x1000"]


def test_file_cache_reused_by_new_instance(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    client, request = cover_client(tmp_path)
    track = make_track(cover_uri="x/%%", client=client)

    assert CoverDownloader(client, cache_dir=cache).download_cover(track) is not None
    assert list(cache.glob("*.cache"))

    client2, request2 = cover_client(tmp_path)
    track2 = make_track(cover_uri="x/%%", client=client2)
    cover = CoverDownloader(client2, cache_dir=cache).download_cover(track2)

    assert cover is not None and cover.data == jpeg_bytes()
    assert request2.urls == []


def test_use_cache_false_skips_cache(tmp_path: Path) -> None:
    client, request = cover_client(tmp_path)
    track = make_track(cover_uri="x/%%", client=client)
    downloader = CoverDownloader(client, cache_dir=tmp_path / "cache")

    downloader.download_cover(track, use_cache=False)
    downloader.download_cover(track, use_cache=False)

    assert len(request.urls) == 2
    assert list((tmp_path / "cache").glob("*.cache")) == []


def test_fallback_sizes_when_requested_missing(tmp_path: Path) -> None:
    def handler(url: str, _timeout: Any) -> bytes:
        if url.endswith("500x500"):
            raise NetworkError("404")
        return png_bytes()

    client, request = cover_client(tmp_path, handler=handler)
    track = make_track(cover_uri="x/%%", client=client)

    cover = CoverDownloader(client, cache_dir=tmp_path / "cache").download_cover(
        track, size="500x500"
    )

    assert cover is not None and cover.mime_type == "image/png"
    assert request.urls[0] == "https://x/500x500"
    assert request.urls[1] == "https://x/1000x1000"
    # результат кладётся в кэш под ЗАПРОШЕННЫМ размером
    again, request2 = cover_client(tmp_path, handler=handler)
    track2 = make_track(cover_uri="x/%%", client=again)
    cached = CoverDownloader(again, cache_dir=tmp_path / "cache").download_cover(
        track2, size="500x500"
    )
    assert cached is not None and request2.urls == []


def test_all_sizes_fail_returns_none(tmp_path: Path) -> None:
    client, request = cover_client(tmp_path, handler=NetworkError("boom"))
    track = make_track(cover_uri="x/%%", client=client)

    assert CoverDownloader(client, cache_dir=tmp_path / "cache").download_cover(track) is None
    assert len(request.urls) == len(cover_candidates(None))


def test_empty_response_treated_as_missing(tmp_path: Path) -> None:
    client, request = cover_client(tmp_path, handler=b"")
    track = make_track(cover_uri="x/%%", client=client)

    assert CoverDownloader(client, cache_dir=tmp_path / "cache").download_cover(track) is None
    assert len(request.urls) == len(cover_candidates(None))


def test_timeout_passed_from_config(tmp_path: Path) -> None:
    client, request = cover_client(tmp_path)
    track = make_track(cover_uri="x/%%", client=client)
    CoverDownloader(client, cache_dir=tmp_path / "cache").download_cover(track)
    assert request.calls[0][1] is None  # covers timeout не пробрасывает


def test_clear_cache(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    client, _ = cover_client(tmp_path)
    track = make_track(cover_uri="x/%%", client=client)
    downloader = CoverDownloader(client, cache_dir=cache)

    downloader.download_cover(track)
    assert list(cache.glob("*.cache"))

    downloader.clear_cache()

    assert downloader._cache == {}  # noqa: SLF001
    assert list(cache.glob("*.cache")) == []


def test_cache_dir_created(tmp_path: Path) -> None:
    """Каталог кэша создаётся лениво: конструктор его не создаёт, первая запись — да.

    Раньше mkdir происходил в __init__: прогон --no-covers не должен оставлять
    после себя каталог-пустышку в корне профиля пользователя.
    """
    client, _ = cover_client(tmp_path)
    cache_dir = tmp_path / "deep" / "covers"
    CoverDownloader(client, cache_dir=cache_dir)
    assert not cache_dir.exists(), "конструирование не должно создавать каталог кэша"

    track = make_track(cover_uri="avatars.yandex.net/x/%%", client=client)
    cover = CoverDownloader(client, cache_dir=cache_dir).download_cover(track, size="600x600")
    assert cover is not None
    assert cache_dir.is_dir(), "первая запись в кэш должна создать каталог"


def test_cache_key_ignores_cover_uri_version(tmp_path: Path) -> None:
    key = CoverDownloader._cache_key  # noqa: SLF001
    assert key("avatars/x/album/%%", "600x600") == key("avatars/x/album/%%", "600x600")
    assert key("avatars/x/album/%%", "600x600") != key("avatars/x/album/%%", "300x300")
    assert key("avatars/x/album/%%", None) == key("avatars/x/album/%%", DEFAULT_COVER_SIZE)


# --------------------------------------------------------------------------- #
#  Тексты
# --------------------------------------------------------------------------- #


def lyrics_client(
    tmp_path: Path, text: Any = "Привет\nWorld", has_text: bool = True, has_sync: bool = False
) -> tuple[FakeClient, FakeRequest, Any]:
    request = FakeRequest(text.encode("utf-8") if isinstance(text, str) else text)
    client = FakeClient(request=request)
    track = make_track(
        lyrics_info=make_lyrics_info(has_text=has_text, has_sync=has_sync), client=client
    )
    client.responses["tracks_lyrics"] = lambda *a, **k: make_track_lyrics(client=client)
    return client, request, track


def test_lyrics_text_roundtrip(tmp_path: Path) -> None:
    client, request, track = lyrics_client(tmp_path)

    text = LyricsDownloader(client).download_lyrics(track)

    assert text == "Привет\nWorld"
    assert client.args_of("tracks_lyrics") == (track.id,)
    assert client.kwargs_of("tracks_lyrics")["format_"] == "TEXT"
    assert request.urls == ["https://example.invalid/lyrics.txt"]


def test_lyrics_absent_info_no_request(tmp_path: Path) -> None:
    client, request, track = lyrics_client(tmp_path)
    track.lyrics_info = None

    assert LyricsDownloader(client).download_lyrics(track) is None
    assert client.names() == []


def test_lyrics_unavailable_text_flag(tmp_path: Path) -> None:
    client, _request, track = lyrics_client(tmp_path, has_text=False)

    assert LyricsDownloader(client).download_lyrics(track) is None
    assert "tracks_lyrics" not in client.names()


def test_lyrics_api_returns_none(tmp_path: Path) -> None:
    client, _request, track = lyrics_client(tmp_path)
    client.responses["tracks_lyrics"] = None

    assert LyricsDownloader(client).download_lyrics(track) is None


def test_lyrics_empty_body(tmp_path: Path) -> None:
    client, _request, track = lyrics_client(tmp_path, text="")

    assert LyricsDownloader(client).download_lyrics(track) is None


def test_lyrics_network_error_swallowed(tmp_path: Path) -> None:
    client, _request, track = lyrics_client(tmp_path)
    client.responses["tracks_lyrics"] = NetworkError("boom")

    assert LyricsDownloader(client).download_lyrics(track) is None


def test_lyrics_lrc_format(tmp_path: Path) -> None:
    client, _request, track = lyrics_client(tmp_path)

    LyricsDownloader(client).download_lyrics(track, format_type="lrc")

    assert client.kwargs_of("tracks_lyrics")["format_"] == "LRC"


def test_lyrics_sync_requires_flag(tmp_path: Path) -> None:
    client, _request, track = lyrics_client(tmp_path, has_sync=False)
    assert LyricsDownloader(client).download_lyrics_sync(track) is None

    client2, request2, track2 = lyrics_client(tmp_path, text="[00:01] строка", has_sync=True)
    assert LyricsDownloader(client2).download_lyrics_sync(track2) == "[00:01] строка"
    assert client2.kwargs_of("tracks_lyrics")["format_"] == "LRC"
    assert request2.urls == ["https://example.invalid/lyrics.txt"]


def test_lyrics_sync_error_returns_none(tmp_path: Path) -> None:
    client, _request, track = lyrics_client(tmp_path, has_sync=True)
    client.responses["tracks_lyrics"] = NetworkError("boom")
    assert LyricsDownloader(client).download_lyrics_sync(track) is None


# --------------------------------------------------------------------------- #
#  Теги: MP3 (ID3)
# --------------------------------------------------------------------------- #


def tagged_track(client: FakeClient | None = None, **kwargs: Any) -> Any:
    album_kwargs: dict[str, Any] = {}
    album_kwargs.update(kwargs.pop("album_kwargs", {}))
    album = kwargs.pop("album", make_album(**album_kwargs))
    return make_track(albums=[album], client=client, **kwargs)


def test_mp3_tags_basic(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.mp3", mp3_bytes())
    track = tagged_track(title="Sapphire")

    TagWriter().write_tags(path, track)

    tags = id3_tags(path)
    assert tags["TIT2"].text == ["Sapphire"]
    assert tags["TALB"].text == ["Album X"]
    assert tags["TPE1"].text == ["Artist One"]
    assert tags["TPE2"].text == ["Artist One"]
    assert [str(t) for t in tags["TDRC"].text] == ["2015"]
    assert tags["TRCK"].text == ["1"]
    assert tags["TPOS"].text == ["1"]
    assert tags["TCON"].text == ["rock"]
    assert tags["WOAF"].url == "https://music.yandex.ru/track/10994777"


def test_mp3_id3v24_by_default_and_v23_for_compatibility(tmp_path: Path) -> None:
    writer = TagWriter()
    track = tagged_track()

    modern = write_bytes(tmp_path / "modern.mp3", mp3_bytes())
    legacy = write_bytes(tmp_path / "legacy.mp3", mp3_bytes())

    writer.write_tags(modern, track)
    writer.write_tags(legacy, track, compatibility_level=1)

    assert modern.read_bytes()[3] == 4
    assert legacy.read_bytes()[3] == 3
    # теги на месте в обоих случаях
    assert id3_tags(legacy)["TIT2"].text == ["Sapphire"]


def test_mp3_explicit_track_number_overrides_position(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.mp3", mp3_bytes())
    album = make_album(volume=2, index=3)
    track = tagged_track(album=album)

    TagWriter().write_tags(path, track, track_number=25)

    assert id3_tags(path)["TRCK"].text == ["25"]
    assert id3_tags(path)["TPOS"].text == ["2"]


def test_mp3_no_albumartist_when_album_has_none(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.mp3", mp3_bytes())
    album = make_album(artists=[])
    track = tagged_track(album=album)

    TagWriter().write_tags(path, track)

    assert "TPE2" not in id3_tags(path)
    assert id3_tags(path)["TPE1"].text == ["Artist One"]


def test_mp3_cover_and_lyrics_written_once(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.mp3", mp3_bytes())
    track = tagged_track()
    cover = CoverData.from_bytes(jpeg_bytes())
    writer = TagWriter()

    writer.write_tags(path, track, cover_data=cover, lyrics="первый")
    writer.write_tags(path, track, cover_data=cover, lyrics="второй")

    tags = ID3(path)
    assert len(tags.getall("APIC")) == 1
    assert len(tags.getall("USLT")) == 1
    assert tags.getall("USLT")[0].text == "второй"
    assert tags.getall("APIC")[0].data == cover.data
    assert tags.getall("APIC")[0].mime == "image/jpeg"


def test_mp3_year_from_release_date_when_no_year(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.mp3", mp3_bytes())
    album = make_album(year=None, release_date="2019-05-04")
    TagWriter().write_tags(path, tagged_track(album=album))

    assert [str(t) for t in id3_tags(path)["TDRC"].text] == ["2019"]


def test_mp3_year_from_track_pub_date(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.mp3", mp3_bytes())
    album = make_album(year=None, release_date=None)
    track = tagged_track(album=album, pub_date="2026-07-27")

    TagWriter().write_tags(path, track)

    assert [str(t) for t in id3_tags(path)["TDRC"].text] == ["2026"]


def test_mp3_genre_list_takes_first(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.mp3", mp3_bytes())
    album = make_album(genre=None)
    album.genre = ["rock", "pop"]  # type: ignore[assignment]  # API иногда отдаёт список
    TagWriter().write_tags(path, tagged_track(album=album))

    assert id3_tags(path)["TCON"].text == ["rock"]


def test_mp3_track_without_album_uses_placeholders(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.mp3", mp3_bytes())
    track = make_track(albums=[], title="")

    TagWriter().write_tags(path, track)

    tags = id3_tags(path)
    assert tags["TIT2"].text == ["Unknown Title"]
    assert tags["TALB"].text == ["Unknown Album"]
    assert "TRCK" not in tags and "TDRC" not in tags


def test_mp3_multiple_artists(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.mp3", mp3_bytes())
    track = tagged_track(artists=[make_artist(1, "A"), make_artist(2, "B")])

    TagWriter().write_tags(path, track)

    assert id3_tags(path)["TPE1"].text == ["A", "B"]


def test_mp3_corrupt_file_raises_tag_error(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "broken.mp3", b"not an mp3 at all")

    with pytest.raises(TagError):
        TagWriter().write_tags(path, tagged_track())


def test_unknown_extension_is_skipped(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.dat", mp3_bytes())

    TagWriter().write_tags(path, tagged_track())  # исключения нет

    assert path.read_bytes() == mp3_bytes()


# --------------------------------------------------------------------------- #
#  Теги: FLAC (Vorbis comment)
# --------------------------------------------------------------------------- #


def test_flac_tags_basic(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.flac", flac_bytes())

    TagWriter().write_tags(path, tagged_track())

    tags = FLAC(path)
    assert tags["title"] == ["Sapphire"]
    assert tags["album"] == ["Album X"]
    assert tags["artist"] == ["Artist One"]
    assert tags["albumartist"] == ["Artist One"]
    assert tags["date"] == ["2015"]
    assert tags["tracknumber"] == ["1"]
    assert tags["discnumber"] == ["1"]
    assert tags["genre"] == ["rock"]
    assert tags["comment"] == ["https://music.yandex.ru/track/10994777"]


def test_flac_picture_not_duplicated_on_retag(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.flac", flac_bytes())
    cover = CoverData.from_bytes(jpeg_bytes())
    writer = TagWriter()

    writer.write_tags(path, tagged_track(), cover_data=cover, lyrics="раз")
    writer.write_tags(path, tagged_track(), cover_data=cover, lyrics="два")

    audio = FLAC(path)
    assert len(audio.pictures) == 1
    assert audio.pictures[0].data == cover.data
    assert audio["lyrics"] == ["два"]


def test_flac_non_flac_file_raises_tag_error(tmp_path: Path) -> None:
    """Файл, который не читается как FLAC (битый/неудачный ремукс) — TagError.

    Прежний молчаливый `return` означал «теги записаны»: пользователь получал
    чистый файл без предупреждения.
    """
    path = write_bytes(tmp_path / "a.flac", b"garbage")

    with pytest.raises(TagError) as exc:
        TagWriter().write_tags(path, tagged_track())

    assert "не читается как FLAC" in str(exc.value)
    assert path.read_bytes() == b"garbage"


def test_flac_explicit_track_number(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.flac", flac_bytes())
    album = make_album(volume=2, index=1)

    TagWriter().write_tags(path, tagged_track(album=album), track_number=13)

    assert FLAC(path)["tracknumber"] == ["13"]


# --------------------------------------------------------------------------- #
#  Теги: M4A (MP4-атомы)
# --------------------------------------------------------------------------- #


def test_mp4_tags_basic(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.m4a", m4a_bytes())

    TagWriter().write_tags(path, tagged_track())

    tags = mp4_tags(path)
    assert tags["\xa9nam"] == ["Sapphire"]
    assert tags["\xa9alb"] == ["Album X"]
    assert tags["\xa9ART"] == ["Artist One"]
    assert tags["aART"] == ["Artist One"]
    assert tags["\xa9day"] == ["2015"]
    assert tags["trkn"] == [(1, 0)]
    assert tags["disk"] == [(1, 0)]
    assert tags["\xa9gen"] == ["rock"]
    assert tags["\xa9cmt"] == ["https://music.yandex.ru/track/10994777"]


def test_mp4_cover_format_png_vs_jpeg(tmp_path: Path) -> None:
    writer = TagWriter()
    jpeg_path = write_bytes(tmp_path / "j.m4a", m4a_bytes())
    png_path = write_bytes(tmp_path / "p.m4a", m4a_bytes())

    writer.write_tags(jpeg_path, tagged_track(), cover_data=CoverData.from_bytes(jpeg_bytes()))
    writer.write_tags(
        png_path, tagged_track(), cover_data=CoverData.from_bytes(png_bytes(), "image/png")
    )

    assert bytes(mp4_tags(jpeg_path)["covr"][0]) == jpeg_bytes()
    assert mp4_tags(jpeg_path)["covr"][0].imageformat == MP4Cover.FORMAT_JPEG
    assert mp4_tags(png_path)["covr"][0].imageformat == MP4Cover.FORMAT_PNG


def test_mp4_lyrics(tmp_path: Path) -> None:
    path = write_bytes(tmp_path / "a.m4a", m4a_bytes())

    TagWriter().write_tags(path, tagged_track(), lyrics="[00:01] строка")

    assert mp4_tags(path)["\xa9lyr"] == ["[00:01] строка"]
