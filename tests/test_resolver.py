"""
Тесты разрешателя ссылок (ymd/api/resolver.py): форматы URL, типы источников,
пагинация, плейлисты «Мне нравится», ошибки.

Клиент — заглушка FakeClient; сетевые вызовы заблокированы фикстурой block_network,
поэтому HTML-fallback никогда не уходит в сеть.
"""

from typing import Any

import pytest
import yandex_music.exceptions
from factories import (
    FakeClient,
    make_album,
    make_artist,
    make_artist_albums,
    make_artist_tracks,
    make_playlist,
    make_track,
    make_track_short,
    make_tracks_list,
    make_user,
)
from yandex_music import ArtistAlbums, ArtistTracks

from ymd.api.resolver import AlbumsSource, LikedPlaylist, LinkResolver, TrackListSource
from ymd.exceptions import ResolveError
from ymd.filesystem.paths import SourceType

UUID = "deadbeef-0000-1111-2222-333344445555"


@pytest.fixture
def resolver(fake_client: FakeClient) -> LinkResolver:
    return LinkResolver(fake_client)


# --------------------------------------------------------------------------- #
#  Трек
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "url",
    [
        "https://music.yandex.ru/track/123456",
        "http://music.yandex.ru/track/123456",
        "music.yandex.ru/track/123456",
        "/track/123456",
        "https://music.yandex.ru/track/123456/?utm_source=vk&algo=abc#player",
        "https://music.yandex.ru/users/x/playlists/y/track/123456",
        "123456",
    ],
)
def test_track_urls_resolve_to_track(
    resolver: LinkResolver, fake_client: FakeClient, url: str
) -> None:
    fake_client.responses["tracks"] = [make_track(track_id="123456")]

    resolved = resolver.resolve_source(url)

    assert resolved.source_type == SourceType.TRACK
    assert str(resolved.source.id) == "123456"
    assert fake_client.args_of("tracks")[0] == [123456]


def test_album_track_url_prefers_track(resolver: LinkResolver, fake_client: FakeClient) -> None:
    """https://music.yandex.ru/album/<id>/track/<id> — это трек, не альбом."""
    fake_client.responses["tracks"] = [make_track(track_id="789")]

    resolved = resolver.resolve_source("https://music.yandex.ru/album/123/track/789")

    assert resolved.source_type == SourceType.TRACK
    assert fake_client.names() == ["tracks"]


def test_album_from_disc_track_falls_back_to_album(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    """
    Формально документированный формат /album/<id>/from/disc/track номера трека
    не несёт: /track/<digits> не находится, поэтому разрешается альбом.
    """
    fake_client.responses["albums"] = [make_album(album_id="123")]

    resolved = resolver.resolve_source("https://music.yandex.ru/album/123/from/disc/track")

    assert resolved.source_type == SourceType.ALBUM
    assert fake_client.names() == ["albums"]


def test_track_not_found(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["tracks"] = []
    with pytest.raises(ResolveError):
        resolver.resolve_track_id(1)

    fake_client.responses["tracks"] = [None]
    with pytest.raises(ResolveError):
        resolver.resolve_source("https://music.yandex.ru/track/1")


# --------------------------------------------------------------------------- #
#  Альбом / артист
# --------------------------------------------------------------------------- #


def test_album_url(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["albums"] = [make_album(album_id="1193829")]

    resolved = resolver.resolve_source("https://music.yandex.ru/album/1193829")

    assert resolved.source_type == SourceType.ALBUM
    assert fake_client.args_of("albums")[0] == [1193829]


def test_album_not_found(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["albums"] = [None]
    with pytest.raises(ResolveError):
        resolver.resolve_album_id(1)


def test_artist_discography(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["artists"] = [make_artist(artist_id=42)]

    for url in ("https://music.yandex.ru/artist/42", "https://music.yandex.ru/artist/42/"):
        resolved = resolver.resolve_source(url)
        assert resolved.source_type == SourceType.ARTIST_DISCOGRAPHY
        assert resolved.source.id == 42

    assert fake_client.names() == ["artists", "artists"]


def test_artist_not_found(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["artists"] = []
    with pytest.raises(ResolveError):
        resolver.resolve_artist_id(42)


def test_artist_tracks_single_page(resolver: LinkResolver, fake_client: FakeClient) -> None:
    tracks = [make_track(track_id=str(i)) for i in range(3)]
    fake_client.responses["artists_tracks"] = make_artist_tracks(tracks)

    resolved = resolver.resolve_source("https://music.yandex.ru/artist/42/tracks")

    assert resolved.source_type == SourceType.ARTIST_TRACKS
    assert isinstance(resolved.source, TrackListSource)
    assert len(resolved.source) == 3
    assert resolved.source.title == ""
    kwargs = fake_client.kwargs_of("artists_tracks")
    assert kwargs == {"page": 0, "page_size": 100}


def test_artist_tracks_pagination(resolver: LinkResolver, fake_client: FakeClient) -> None:
    """total — строка из API; страницы собираются, пока не набран total."""

    def by_page(_artist: object, **kwargs: Any) -> Any:
        page = int(kwargs["page"])
        if page == 0:
            return make_artist_tracks(
                [make_track(track_id=str(i)) for i in range(100)], total="150"
            )
        return make_artist_tracks(
            [make_track(track_id=str(100 + i)) for i in range(50)], total="150"
        )

    fake_client.responses["artists_tracks"] = by_page

    source = resolver.resolve_source("https://music.yandex.ru/artist/42/tracks").source

    assert len(source) == 150
    assert [c[2]["page"] for c in fake_client.calls] == [0, 1]


def test_artist_tracks_empty_raises(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["artists_tracks"] = None
    with pytest.raises(ResolveError):
        resolver.resolve_source("https://music.yandex.ru/artist/42/tracks")


def test_artist_podcasts_filters_meta_type(resolver: LinkResolver, fake_client: FakeClient) -> None:
    albums = [
        make_album(album_id="1", meta_type="podcast"),
        make_album(album_id="2", meta_type=None),
        make_album(album_id="3", meta_type="album"),
        make_album(album_id="4", meta_type="podcast"),
    ]
    fake_client.responses["artists_direct_albums"] = make_artist_albums(albums)

    resolved = resolver.resolve_source("https://music.yandex.ru/artist/42/podcasts")

    assert resolved.source_type == SourceType.ARTIST_PODCASTS
    assert isinstance(resolved.source, AlbumsSource)
    assert [a.id for a in resolved.source.albums] == ["1", "4"]
    assert len(resolved.source) == 2


def test_artist_podcasts_without_podcasts_raises(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    fake_client.responses["artists_direct_albums"] = make_artist_albums(
        [make_album(meta_type="album")]
    )
    with pytest.raises(ResolveError):
        resolver.resolve_source("https://music.yandex.ru/artist/42/podcasts")


def test_artist_podcasts_pagination(resolver: LinkResolver, fake_client: FakeClient) -> None:
    def by_page(_artist: object, **kwargs: Any) -> Any:
        page = int(kwargs["page"])
        if page == 0:
            return make_artist_albums([make_album(album_id="1", meta_type="podcast")], total="2")
        return make_artist_albums([make_album(album_id="2", meta_type="podcast")], total="2")

    fake_client.responses["artists_direct_albums"] = by_page

    source = resolver.resolve_source("https://music.yandex.ru/artist/42/podcasts").source

    assert len(source) == 2
    assert [c[2]["page"] for c in fake_client.calls] == [0, 1]


# --------------------------------------------------------------------------- #
#  Плейлисты: новый формат URL
# --------------------------------------------------------------------------- #


def test_playlist_by_uuid(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["playlist"] = make_playlist(kind=UUID, title="Осень")

    resolved = resolver.resolve_source(f"https://music.yandex.ru/playlists/{UUID}")

    assert resolved.source_type == SourceType.PLAYLIST
    assert resolved.playlist_title == "Осень"
    assert fake_client.args_of("playlist")[0] == UUID


def test_playlist_liked_by_uuid(resolver: LinkResolver, fake_client: FakeClient) -> None:
    """playlists/lk.<uuid> — чужие «Мне нравится» как обычный плейлист по UUID."""
    kind = f"lk.{UUID}"
    fake_client.responses["playlist"] = make_playlist(kind=kind, title="Мне нравится у Ивана")

    resolved = resolver.resolve_source(f"https://music.yandex.ru/playlists/{kind}")

    assert resolved.source_type == SourceType.PLAYLIST
    assert resolved.playlist_title == "Мне нравится у Ивана"


def test_playlist_artist_auto_playlist_is_typed_as_artist_tracks(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    kind = f"ar.{UUID}"
    fake_client.responses["playlist"] = make_playlist(kind=kind, title="Автоматический плейлист")

    resolved = resolver.resolve_source(f"https://music.yandex.ru/playlists/{kind}")

    assert resolved.source_type == SourceType.ARTIST_TRACKS
    assert resolved.playlist_title == "Автоматический плейлист"


def test_playlist_title_fallback(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["playlist"] = make_playlist(kind=UUID, title="")

    resolved = resolver.resolve_source(f"https://music.yandex.ru/playlists/{UUID}")

    assert resolved.playlist_title == "Плейлист"


def test_playlist_uuid_fallback_to_own_list(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    """GET /playlist/<uuid> не сработал → ищем в своих плейлистах и берём users_playlists."""
    fake_client.responses["playlist"] = yandex_music.exceptions.NotFoundError("not found")
    fake_client.responses["users_playlists_list"] = [make_playlist(kind=UUID, title="Мой")]
    fake_client.responses["users_playlists"] = make_playlist(kind=UUID, title="Мой")

    resolved = resolver.resolve_source(f"https://music.yandex.ru/playlists/{UUID}")

    assert resolved.playlist_title == "Мой"
    assert fake_client.names() == ["playlist", "users_playlists_list", "users_playlists"]
    assert fake_client.args_of("users_playlists") == (UUID, "mylogin")


def test_playlist_not_found_raises_resolve_error(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    fake_client.responses["playlist"] = yandex_music.exceptions.NotFoundError("not found")
    fake_client.responses["users_playlists_list"] = []

    with pytest.raises(ResolveError) as exc:
        resolver.resolve_source(f"https://music.yandex.ru/playlists/{UUID}")

    assert "Плейлист не найден" in str(exc.value)
    # HTML-fallback не должен уходить в сеть (block_network) — только в ResolveError
    assert "playlist" in fake_client.names()


# --------------------------------------------------------------------------- #
#  Плейлисты: старый формат users/<login>/playlists/<kind>
# --------------------------------------------------------------------------- #


def test_legacy_numeric_kind(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["users_playlists"] = make_playlist(kind="1005", title="Рабочее")

    resolved = resolver.resolve_source("https://music.yandex.ru/users/mylogin/playlists/1005")

    assert resolved.source_type == SourceType.PLAYLIST
    assert fake_client.args_of("users_playlists") == ("1005", "mylogin")


def test_legacy_generated_kind_uses_playlist_route(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    kind = f"lk.{UUID}"
    fake_client.responses["playlist"] = make_playlist(kind=kind, title="Мне нравится")

    resolved = resolver.resolve_source(f"https://music.yandex.ru/users/mylogin/playlists/{kind}")

    assert fake_client.names() == ["playlist"]
    assert resolved.source_type == SourceType.PLAYLIST


def test_legacy_playlist_error_raises_resolve_error(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    fake_client.responses["users_playlists"] = yandex_music.exceptions.NotFoundError("nope")

    with pytest.raises(ResolveError):
        resolver.resolve_source("https://music.yandex.ru/users/mylogin/playlists/1005")

    fake_client.responses["users_playlists"] = None
    with pytest.raises(ResolveError):
        resolver.resolve_source("https://music.yandex.ru/users/mylogin/playlists/1006")


# --------------------------------------------------------------------------- #
#  «Мне нравится»
# --------------------------------------------------------------------------- #


def test_liked_keyword_in_url(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["users_likes_tracks"] = make_tracks_list(
        [make_track_short("11", "1"), make_track_short("22", "2")]
    )
    fake_client.responses["tracks"] = lambda ids: [make_track(track_id=i) for i in ids]

    resolved = resolver.resolve_source("https://music.yandex.ru/playlists/likes")

    assert resolved.source_type == SourceType.PLAYLIST
    assert isinstance(resolved.source, LikedPlaylist)
    assert resolved.playlist_title == "Мне нравится"
    assert len(resolved.source) == 2
    assert fake_client.args_of("tracks")[0] == ["11:1", "22:2"]


def test_liked_for_self_owner(resolver: LinkResolver, fake_client: FakeClient) -> None:
    # У Client нет users() — логин своего аккаунта берётся из владельцев
    # собственных плейлистов (users_playlists_list).
    fake_client.responses["users_playlists_list"] = [make_playlist()]
    fake_client.responses["users_likes_tracks"] = make_tracks_list([make_track_short("11", "1")])
    fake_client.responses["tracks"] = lambda ids: [make_track(track_id=i) for i in ids]

    for url in (
        "https://music.yandex.ru/users/me/playlists/likes",
        "https://music.yandex.ru/users/777/playlists/likes",
        "https://music.yandex.ru/users/MYLOGIN/playlists/likes",
        "https://music.yandex.ru/users/mylogin/playlists/liked",
    ):
        fake_client.calls.clear()
        resolved = resolver.resolve_source(url)
        assert len(resolved.source) == 1
        assert "users_likes_tracks" in fake_client.names()


def test_liked_for_other_owner_raises(resolver: LinkResolver, fake_client: FakeClient) -> None:
    """Чужие лайки: маршрута у API нет — понятная ошибка, а не подмена своими."""
    fake_client.responses["users"] = []
    fake_client.responses["users_playlists_list"] = []

    with pytest.raises(ResolveError) as exc:
        resolver.resolve_source("https://music.yandex.ru/users/ivan/playlists/likes")

    assert "Чужие" in str(exc.value)
    assert "users_likes_tracks" not in fake_client.names()


def test_liked_own_login_matched_via_playlists_list(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    fake_client.account_uid = None
    fake_client.responses["users"] = []
    fake_client.responses["users_playlists_list"] = [make_playlist(owner=make_user(777, "ivan"))]
    fake_client.responses["users_likes_tracks"] = make_tracks_list([make_track_short("11", "1")])
    fake_client.responses["tracks"] = lambda ids: [make_track(track_id=i) for i in ids]

    resolved = resolver.resolve_source("https://music.yandex.ru/users/ivan/playlists/likes")

    assert len(resolved.source) == 1


def test_liked_batches_of_50(resolver: LinkResolver, fake_client: FakeClient) -> None:
    shorts = [make_track_short(str(i), "1") for i in range(120)]
    fake_client.responses["users_likes_tracks"] = make_tracks_list(shorts)
    fake_client.responses["tracks"] = lambda ids: [make_track(track_id=i) for i in ids]

    source = resolver.resolve_source("https://music.yandex.ru/playlists/likes").source

    assert len(source) == 120
    batches = [c[1][0] for c in fake_client.calls if c[0] == "tracks"]
    assert [len(b) for b in batches] == [50, 50, 20]


def test_liked_keeps_short_tracks_when_expansion_fails(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    """Если client.tracks() упал, остаются краткие TrackShort (без падения)."""
    shorts = [make_track_short("11", "1"), make_track_short("22", "2")]
    fake_client.responses["users_likes_tracks"] = make_tracks_list(shorts)
    fake_client.responses["tracks"] = yandex_music.exceptions.NetworkError("boom")

    source = resolver.resolve_source("https://music.yandex.ru/playlists/likes").source

    assert len(source) == 2
    assert all(isinstance(t, type(shorts[0])) for t in source.tracks)


def test_liked_empty_raises(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["users_likes_tracks"] = make_tracks_list([])
    with pytest.raises(ResolveError) as exc:
        resolver.resolve_source("https://music.yandex.ru/playlists/likes")
    assert "Нет избранных треков" in str(exc.value)

    fake_client.responses["users_likes_tracks"] = yandex_music.exceptions.NetworkError("boom")
    with pytest.raises(ResolveError) as exc:
        resolver.resolve_source("https://music.yandex.ru/playlists/likes")
    assert "Ошибка при получении избранных треков" in str(exc.value)


# --------------------------------------------------------------------------- #
#  resolve_playlist / resolve_playlist_source (ID без URL)
# --------------------------------------------------------------------------- #


def test_resolve_playlist_owner_kind(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["users_playlists"] = make_playlist(kind="1005", title="Рабочее")

    playlist = resolver.resolve_playlist("mylogin/1005")

    assert playlist.title == "Рабочее"
    assert fake_client.args_of("users_playlists") == ("1005", "mylogin")


def test_resolve_playlist_likes_and_uuid(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["users_likes_tracks"] = make_tracks_list([make_track_short("11", "1")])
    fake_client.responses["tracks"] = lambda ids: [make_track(track_id=i) for i in ids]
    fake_client.responses["playlist"] = make_playlist(kind=UUID, title="Осень")

    assert isinstance(resolver.resolve_playlist("likes"), LikedPlaylist)
    assert resolver.resolve_playlist(UUID).title == "Осень"


def test_resolve_playlist_source_reports_type(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    fake_client.responses["playlist"] = make_playlist(kind=f"ar.{UUID}", title="Авто")

    resolved = resolver.resolve_playlist_source(f"ar.{UUID}")

    assert resolved.source_type == SourceType.ARTIST_TRACKS
    assert resolved.playlist_title == "Авто"


@pytest.mark.parametrize("bad", ["", "   "])
def test_resolve_playlist_empty_id(resolver: LinkResolver, bad: str) -> None:
    with pytest.raises(ResolveError):
        resolver.resolve_playlist(bad)
    with pytest.raises(ResolveError):
        resolver.resolve_playlist_source(bad)


# --------------------------------------------------------------------------- #
#  Некорректные ссылки и вспомогательные методы
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "не ссылка",
        "https://example.com/foo",
        "https://music.yandex.ru/label/1",
        "https://music.yandex.ru/playlists/",
        "https://music.yandex.ru/search?text=abc",
    ],
)
def test_unrecognized_links(resolver: LinkResolver, bad: str) -> None:
    with pytest.raises(ResolveError):
        resolver.resolve_source(bad)


def test_resolve_returns_source_only(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["tracks"] = [make_track(track_id="5")]
    assert str(resolver.resolve("5").id) == "5"


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("lk.abc", True),
        ("ar.abc", True),
        ("uza.abc", True),
        ("abcde.abc", True),
        ("1005", False),
        ("likes", False),
        ("a.abc", False),
        ("lkabc", False),
    ],
)
def test_is_generated_kind(kind: str, expected: bool) -> None:
    assert LinkResolver._is_generated_kind(kind) is expected


def test_resolve_id_compat(resolver: LinkResolver, fake_client: FakeClient) -> None:
    fake_client.responses["tracks"] = [make_track(track_id="7")]
    assert str(resolver._resolve_id("7").id) == "7"
    with pytest.raises(ResolveError):
        resolver._resolve_id("abc")


def test_source_wrappers_semantics() -> None:
    tracks = [make_track(track_id="1"), make_track(track_id="2")]
    source = TrackListSource(tracks, title="Трек-лист")
    assert len(source) == 2 == source.track_count
    assert source.title == "Трек-лист"

    liked = LikedPlaylist(tracks)
    assert liked.title == "Мне нравится"
    assert liked.kind == "liked"

    albums = AlbumsSource([make_album()], artist=make_artist())
    assert len(albums) == 1 == albums.album_count
    assert albums.artist is not None


# --------------------------------------------------------------------------- #
#  HTML-fallback: только через настроенный Request клиента
# --------------------------------------------------------------------------- #

HTML_STATE = (
    b"<script>window.__INITIAL_STATE__ = "
    b'{"playlist": {"kind": "abc123", "owner": {"login": "mylogin"}}};</script>'
)


def _fail_api(fake_client: FakeClient) -> None:
    """Заводит ответы так, чтобы остался только HTML-fallback."""
    fake_client.responses["playlist"] = yandex_music.exceptions.NotFoundError("404")
    fake_client.responses["users_playlists_list"] = []


def test_playlist_html_fallback_uses_client_request(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    """
    HTML берётся через client.request, а не сырым requests.get.

    Иначе --proxy, --timeout, --no-check-certificate и --tries на этом пути
    игнорировались (в тестах сырой запрос упал бы из-за фикстуры block_network).
    """
    fake_client.request.handler = HTML_STATE
    _fail_api(fake_client)
    fake_client.responses["users_playlists"] = make_playlist()

    resolver.resolve_playlist(UUID)

    assert fake_client.request.urls == [f"https://music.yandex.ru/playlists/{UUID}"]
    assert fake_client.args_of("users_playlists") == ("abc123", "mylogin")


def test_playlist_html_fallback_network_error_is_resolve_error(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    """Сетевой сбой на fallback превращается в ResolveError, а не в «плейлист не найден» с чужой причиной."""
    fake_client.request.handler = yandex_music.exceptions.NetworkError("proxy down")
    _fail_api(fake_client)

    with pytest.raises(ResolveError):
        resolver.resolve_playlist(UUID)


def test_playlist_html_fallback_bad_html_is_resolve_error(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    fake_client.request.handler = b"<html>no state here</html>"
    _fail_api(fake_client)

    with pytest.raises(ResolveError):
        resolver.resolve_playlist(UUID)


# --------------------------------------------------------------------------- #
#  Пагинация без pager/total
# --------------------------------------------------------------------------- #


def test_artist_tracks_pagination_without_pager(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    """
    pager/total недоступны → идём до неполной страницы.

    Прежняя логика «total неизвестен → остановиться» теряла хвост каталога:
    первая страница (100 треков) считалась последней.
    """
    full = [make_track(track_id=str(1000 + i)) for i in range(100)]
    tail = [make_track(track_id="2001")]

    def by_page(_artist: object, **kwargs: Any) -> Any:
        page = int(kwargs["page"])
        return ArtistTracks(tracks=full if page == 0 else tail, pager=None)

    fake_client.responses["artists_tracks"] = by_page

    source = resolver.resolve_source("https://music.yandex.ru/artist/42/tracks").source

    assert len(source) == 101
    assert fake_client.call_count("artists_tracks") == 2


def test_artist_podcasts_pagination_without_pager(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    """Подкасты ищутся по всем страницам, даже если total не пришёл."""
    full = [make_album(album_id=str(i), meta_type="podcast") for i in range(100)]
    tail = [make_album(album_id="999", meta_type="podcast")]

    def by_page(_artist: object, **kwargs: Any) -> Any:
        page = int(kwargs["page"])
        return ArtistAlbums(albums=full if page == 0 else tail, pager=None)

    fake_client.responses["artists_direct_albums"] = by_page

    source = resolver.resolve_source("https://music.yandex.ru/artist/42/podcasts").source

    assert len(source) == 101


# --------------------------------------------------------------------------- #
#  Несуществующие числовые ID: читаемая ошибка вместо ответа API
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "exc",
    [
        yandex_music.exceptions.NotFoundError("not found"),
        yandex_music.exceptions.BadRequestError("validate"),
    ],
)
def test_resolve_track_id_api_error_is_readable(
    resolver: LinkResolver, fake_client: FakeClient, exc: BaseException
) -> None:
    """404/400 от API превращаются в «Трек не найден: <id>», а не в сырой ответ."""
    fake_client.responses["tracks"] = exc

    with pytest.raises(ResolveError) as got:
        resolver.resolve_track_id(81924969)

    assert str(got.value) == "Трек не найден: 81924969"
    assert got.value.__cause__ is exc


@pytest.mark.parametrize(
    "exc",
    [
        yandex_music.exceptions.NotFoundError("not found"),
        yandex_music.exceptions.BadRequestError("validate"),
    ],
)
def test_resolve_album_id_api_error_is_readable(
    resolver: LinkResolver, fake_client: FakeClient, exc: BaseException
) -> None:
    fake_client.responses["albums"] = exc

    with pytest.raises(ResolveError) as got:
        resolver.resolve_album_id(999999999999)

    assert str(got.value) == "Альбом не найден: 999999999999"
    assert "validate" not in str(got.value)


@pytest.mark.parametrize(
    "exc",
    [
        yandex_music.exceptions.NotFoundError("not found"),
        yandex_music.exceptions.BadRequestError("validate"),
    ],
)
def test_resolve_artist_id_api_error_is_readable(
    resolver: LinkResolver, fake_client: FakeClient, exc: BaseException
) -> None:
    fake_client.responses["artists"] = exc

    with pytest.raises(ResolveError) as got:
        resolver.resolve_artist_id(999999999999)

    assert str(got.value) == "Исполнитель не найден: 999999999999"


def test_resolve_album_url_of_missing_album_is_readable(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    """Через ссылку поведение то же: код 1, текст «Альбом не найден: <id>»."""
    fake_client.responses["albums"] = yandex_music.exceptions.BadRequestError(
        "{'name': 'validate', 'message': 'Parameters requirements are not met'}"
    )

    with pytest.raises(ResolveError) as got:
        resolver.resolve_source("https://music.yandex.ru/album/999999999999")

    assert str(got.value) == "Альбом не найден: 999999999999"


def test_resolve_album_network_error_is_not_masked_as_not_found(
    resolver: LinkResolver, fake_client: FakeClient
) -> None:
    """Сетевой сбой остаётся сетевой ошибкой — его повторяют ретраи, а не «не найдено»."""
    fake_client.responses["albums"] = yandex_music.exceptions.TimedOutError()

    with pytest.raises(yandex_music.exceptions.TimedOutError):
        resolver.resolve_album_id(1)
