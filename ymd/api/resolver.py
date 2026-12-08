"""
Разрешение ссылок на Яндекс.Музыку в API-объекты.

Поддерживаемые форматы:
    https://music.yandex.ru/track/123456
    https://music.yandex.ru/album/123456
    https://music.yandex.ru/artist/123456
    https://music.yandex.ru/artist/123456/tracks    (все треки артиста)
    https://music.yandex.ru/artist/123456/podcasts  (подкасты артиста)
    https://music.yandex.ru/album/123456/track/789        (трек из альбома)
    https://music.yandex.ru/album/123456/from/disc/track  (номер трека из URL)
    https://music.yandex.ru/playlists/<uuid>              (плейлист по UUID)
    https://music.yandex.ru/playlists/lk.<uuid>           («Мне нравится» — по своему UUID)
    https://music.yandex.ru/playlists/ar.<uuid>           (автоплейлист треков артиста)
    https://music.yandex.ru/users/<login>/playlists/<kind> (старый формат: числовой kind,
                                                          lk.<uuid> или likes — только свои)
    Чужой плейлист «Мне нравится» доступен по его lk.<uuid>; ссылка вида
    users/<login>/playlists/likes работает только для своего аккаунта (маршрута
    для чужих лайков у API нет).
UTM-параметры (?utm_source=...), прочие query и фрагменты (#...) игнорируются.
HTML-разбор — только крайний fallback, основной путь — официальный API.

Тип распознанного источника (SourceType) определяет шаблон --path-pattern
по умолчанию (см. filesystem/paths.DEFAULT_PATTERNS) и имя для {playlist}.
"""

import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import yandex_music.exceptions
from yandex_music import Album, Artist, Client, Track

from ymd.exceptions import ResolveError
from ymd.filesystem.paths import SourceType


class TrackListSource:
    """Готовый список треков без объекта-носителя (треки артиста, лайки)."""

    def __init__(self, tracks: list, title: str = ""):
        self.tracks = tracks
        self.track_count = len(tracks)
        self.title = title

    def __len__(self) -> int:
        return self.track_count


class LikedPlaylist(TrackListSource):
    """Лёгкая обёртка плейлиста «Мне нравится» (у API нет единого объекта)."""

    def __init__(self, tracks: list):
        super().__init__(tracks, title="Мне нравится")
        self.owner = {"login": "liked"}
        self.kind = "liked"


class AlbumsSource:
    """Набор альбомов/подкастов артиста (аналог ArtistAlbums)."""

    def __init__(self, albums: list, artist: Artist | None = None):
        self.albums = albums
        self.artist = artist
        self.album_count = len(albums)

    def __len__(self) -> int:
        return self.album_count


@dataclass
class ResolvedSource:
    """Источник + его тип (для контекстного шаблона) и имя плейлиста."""

    source: Any
    source_type: SourceType
    playlist_title: str | None = None


# Автоплейлист треков артиста: kind/playlist_uuid вида 'ar.<uuid>'
_ARTIST_PLAYLIST_RE = re.compile(r"ar\.", re.IGNORECASE)


logger = logging.getLogger(__name__)

# Размер страницы пагинации артиста (API отдаёт не больше).
PAGE_SIZE = 100


class LinkResolver:
    """
    Разрешает ссылки (или одиночные ID) в объекты Яндекс.Музыки:
    Track | Album | Artist | Playlist | TrackListSource | AlbumsSource.
    resolve_source() дополнительно сообщает SourceType — от него зависит
    шаблон --path-pattern по умолчанию.
    """

    def __init__(self, client: Client):
        self.client = client

        # Регулярные выражения (по path без query/fragment)
        # track_re покрывает и /track/<id>, и /album/<id>/track/<id>,
        # и форму расшаривания /track/from/<тип>/<родитель>/<id>
        self.track_re = re.compile(r"/track(?:/from/[a-z]+/[^/]+)?/(\d+)")
        self.album_re = re.compile(r"/album/(\d+)")
        self.artist_re = re.compile(r"/artist/(\d+)(/tracks|/podcasts)?")
        # Старый формат ДО нового: users/<login>/playlists/<kind>
        self.playlist_legacy_re = re.compile(r"/users/([^/]+)/playlists/([^/?#]+)")
        self.playlist_re = re.compile(r"/playlists/([^/?#]+)")

    def resolve(self, url_or_id: str) -> Any:
        """
        Разрешает ссылку или ID в объект Яндекс.Музыки (без типа источника).

        Args:
            url_or_id: URL вида https://music.yandex.ru/album/123 или числовой ID трека

        Returns:
            Track | Album | Artist | Playlist | TrackListSource | AlbumsSource

        Raises:
            ResolveError: если ссылку разрешить не удалось.
        """
        return self.resolve_source(url_or_id).source

    def resolve_source(self, url_or_id: str) -> ResolvedSource:
        """Разрешает ссылку/ID и определяет тип источника (SourceType)."""
        raw = str(url_or_id).strip()
        if not raw:
            raise ResolveError("Пустая ссылка")

        # Одиночный числовой ID
        if raw.isdigit():
            return ResolvedSource(self.resolve_track_id(int(raw)), SourceType.TRACK)

        # «music.yandex.ru/album/1» без схемы — добавляем https://
        probe = raw if "://" in raw else f"https://{raw}"
        parsed = urlparse(probe)
        path = parsed.path or ""
        if not path.startswith("/"):
            path = "/" + path

        # URL с query (utm) и fragment (#) — query/fragment уже отрезаны urlparse

        # Трек (в т.ч. /album/<id>/track/<id> и /track/from/.../<id>) — раньше альбома
        match = self.track_re.search(path)
        if match:
            return ResolvedSource(self.resolve_track_id(int(match.group(1))), SourceType.TRACK)

        # Альбом
        match = self.album_re.search(path)
        if match:
            return ResolvedSource(self.resolve_album_id(int(match.group(1))), SourceType.ALBUM)

        # Исполнитель: дискография, треки (/tracks) или подкасты (/podcasts)
        match = self.artist_re.search(path)
        if match:
            artist_id = int(match.group(1))
            suffix = (match.group(2) or "").strip("/")
            if suffix == "tracks":
                return ResolvedSource(
                    self._resolve_artist_tracks(artist_id), SourceType.ARTIST_TRACKS
                )
            if suffix == "podcasts":
                return ResolvedSource(
                    self._resolve_artist_podcasts(artist_id), SourceType.ARTIST_PODCASTS
                )
            return ResolvedSource(self.resolve_artist_id(artist_id), SourceType.ARTIST_DISCOGRAPHY)

        # Старый формат плейлиста: users/<login>/playlists/<kind>
        # (важно: раньше общего playlists/-паттерна)
        match = self.playlist_legacy_re.search(path)
        if match:
            return self._as_playlist_resolved(
                self._resolve_owner_playlist(match.group(1), match.group(2))
            )

        # Новый формат: playlists/<uuid>, в т.ч. playlists/lk.<uuid> и ar.<uuid>
        match = self.playlist_re.search(path)
        if match:
            playlist_id = match.group(1)
            # lk.<uuid> — уникальный UUID конкретного плейлиста «Мне нравится»,
            # он резолвится через API как обычный плейлист (client.playlist).
            # Свои лайки возвращает только ключевое слово likes/liked.
            if playlist_id.lower() in ("likes", "liked"):
                return self._as_playlist_resolved(self._resolve_liked_playlist())
            # ar.<uuid> — автоплейлист треков артиста: типизируется как треки
            # артиста (шаблон {artists}/{artists} - {title}, без папки-плейлиста).
            return self._as_playlist_resolved(
                self._resolve_playlist_uuid(playlist_id), fallback_id=playlist_id
            )

        raise ResolveError(f"Не удалось распознать ссылку: {url_or_id}")

    @staticmethod
    def _as_playlist_resolved(playlist: Any, fallback_id: str = "") -> ResolvedSource:
        """
        Оборачивает плейлист в ResolvedSource: имя берём из playlist.title
        (task §3.1: title = playlist.title or 'Плейлист'). Очистка недопустимых
        символов ФС происходит позже — FileNamer вызывает sanitize_filename
        для каждого компонента пути.
        """
        title = str(getattr(playlist, "title", "") or "") or "Плейлист"
        kind = str(getattr(playlist, "kind", "") or fallback_id or "")
        # Автоплейлист треков артиста (ar.<uuid>) использует шаблон артиста, а не
        # плейлиста: папка {playlist} для него не создаётся. Префикс ищем в любом
        # из идентификаторов — API отдаёт его и в kind, и в playlist_uuid.
        identifiers = [fallback_id, kind]
        for attr in ("kind", "playlist_uuid", "uuid"):
            value = str(getattr(playlist, attr, "") or "")
            if value:
                identifiers.append(value)
        if any(_ARTIST_PLAYLIST_RE.match(str(item)) for item in identifiers):
            source_type = SourceType.ARTIST_TRACKS
        else:
            source_type = SourceType.PLAYLIST
        return ResolvedSource(playlist, source_type, playlist_title=title)

    # ------------------------------------------------------------------ IDs

    def resolve_track_id(self, track_id: int) -> Track:
        """
        Разрешает числовой ID трека в полноценный Track.

        Client.tracks() уже возвращает полные Track (у Track нет fetch_track,
        он есть только у TrackShort).

        Raises:
            ResolveError: если трека с таким ID нет (в том числе когда API
                отвечает 400/404 — иначе в консоли печатается сырой словарь
                вида {'name': 'validate', 'message': '...'}).
        """
        try:
            tracks = self.client.tracks([int(track_id)])
        except (
            yandex_music.exceptions.NotFoundError,
            yandex_music.exceptions.BadRequestError,
        ) as e:
            raise ResolveError(f"Трек не найден: {track_id}") from e
        if not tracks or tracks[0] is None:
            raise ResolveError(f"Трек не найден: {track_id}")
        return tracks[0]

    def resolve_album_id(self, album_id: int) -> Album:
        """Разрешает числовой ID альбома (несуществующий — ResolveError, а не ответ API)."""
        try:
            albums = self.client.albums([int(album_id)])
        except (
            yandex_music.exceptions.NotFoundError,
            yandex_music.exceptions.BadRequestError,
        ) as e:
            raise ResolveError(f"Альбом не найден: {album_id}") from e
        if not albums or albums[0] is None:
            raise ResolveError(f"Альбом не найден: {album_id}")
        return albums[0]

    def resolve_artist_id(self, artist_id: int) -> Artist:
        """Разрешает числовой ID исполнителя (несуществующий — ResolveError)."""
        try:
            artists = self.client.artists([int(artist_id)])
        except (
            yandex_music.exceptions.NotFoundError,
            yandex_music.exceptions.BadRequestError,
        ) as e:
            raise ResolveError(f"Исполнитель не найден: {artist_id}") from e
        if not artists or artists[0] is None:
            raise ResolveError(f"Исполнитель не найден: {artist_id}")
        return artists[0]

    def resolve_playlist(self, playlist_id: str) -> Any:
        """
        Разрешает ID плейлиста без URL: 'owner/kind', UUID или 'likes'.

        Args:
            playlist_id: 'likes', UUID плейлиста или 'owner/kind'

        Returns:
            Playlist | TrackListSource

        Raises:
            ResolveError: если плейлист не найден.
        """
        pid = str(playlist_id).strip()
        if not pid:
            raise ResolveError("Пустой ID плейлиста")

        low = pid.lower()
        if low in ("likes", "liked"):
            return self._resolve_liked_playlist()

        if "/" in pid:
            owner, kind = pid.split("/", 1)
            return self._resolve_owner_playlist(owner, kind)

        return self._resolve_playlist_uuid(pid)

    def resolve_playlist_source(self, playlist_id: str) -> ResolvedSource:
        """Как resolve_playlist, но сообщает тип источника (для шаблона путей)."""
        pid = str(playlist_id).strip()
        if not pid:
            raise ResolveError("Пустой ID плейлиста")
        if pid.lower() in ("likes", "liked"):
            return self._as_playlist_resolved(self._resolve_liked_playlist())
        return self._as_playlist_resolved(self.resolve_playlist(pid), fallback_id=pid)

    # ------------------------------------------------- Artist tracks/podcasts

    def _resolve_artist_tracks(self, artist_id: int) -> TrackListSource:
        """
        Все треки артиста: /artists/<id>/tracks с пагинацией.

        ArtistTracks отдаёт полноценные Track — догружать нечего.
        """
        tracks = self._paginate(
            lambda page: self.client.artists_tracks(artist_id, page=page, page_size=PAGE_SIZE),
            item="tracks",
        )
        if not tracks:
            raise ResolveError(f"У артиста {artist_id} нет треков")
        return TrackListSource(tracks)

    def _resolve_artist_podcasts(self, artist_id: int) -> AlbumsSource:
        """
        Подкасты артиста: прямые альбомы артиста с meta_type == 'podcast'.

        Отдельного маршрута /artists/<id>/podcasts у API нет (проверено:
        not-found), но подкаст-релизы присутствуют в /artists/<id>/direct-albums
        (meta_type='podcast'). Выпуски таких релизов — обычные треки, и скачиваются
        тем же путём, что и альбомы.
        """
        albums = self._paginate(
            lambda page: self.client.artists_direct_albums(
                artist_id, page=page, page_size=PAGE_SIZE
            ),
            item="albums",
        )
        podcasts = [a for a in albums if getattr(a, "meta_type", None) == "podcast"]
        if not podcasts:
            raise ResolveError(f"У артиста {artist_id} нет подкастов")
        return AlbumsSource(podcasts)

    def _paginate(self, fetch: Any, *, item: str) -> list[Any]:
        """
        Общий обход пагинации.

        `pager` есть не у всех ответов, а `pager.total` не читается (или равен 0),
        поэтому прежняя схема «total недоступен -> остановиться на первой
        странице» молча теряла хвост каталога. Правила остановки:
        * пустая страница — конец в любом случае;
        * total известен и выбрано не меньше него — конец;
        * total недоступен — идём, пока страница не станет короче PAGE_SIZE
          (полная страница означает, что дальше есть данные).

        Args:
            fetch: callable(page) -> ответ API
            item: имя поля со списком элементов ('tracks' / 'albums')
        """
        items: list[Any] = []
        page = 0
        while True:
            result = fetch(page)
            batch = list(getattr(result, item, None) or []) if result is not None else []
            if not batch:
                break
            items.extend(batch)
            total = self._pager_total(result)
            if total is not None:
                if len(items) >= total:
                    break
            elif len(batch) < PAGE_SIZE:
                break
            page += 1
        return items

    @staticmethod
    def _pager_total(result: Any) -> int | None:
        """Общее число элементов из pager'а ответа (None, если pager/total недоступны)."""
        pager = getattr(result, "pager", None)
        raw = getattr(pager, "total", None) if pager is not None else None
        if raw is None:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def _resolve_id(self, track_id: str) -> Any:
        """Совместимость со старым именем: разрешает числовой ID трека."""
        if str(track_id).isdigit():
            return self.resolve_track_id(int(track_id))
        raise ResolveError(f"Не удалось разрешить ID: {track_id}")

    # ------------------------------------------------------------- Playlists

    def _resolve_owner_playlist(self, owner: str, kind: str) -> Any:
        """
        Плейлист в старом формате ссылки: users/<login>/playlists/<kind>.

        kind бывает трёх видов:
          * 'likes'/'liked' — «Мне нравится»: своего аккаунта берём из
            users_likes_tracks(), чужие API не отдаёт (см. _resolve_liked_playlist);
          * числовой kind (1000, 1005, ...) — GET /users/<login>/playlists/<kind>;
          * служебный kind генерируемого плейлиста (lk.<uuid>, ar.<uuid>, ...) —
            тем маршрутом не отдаётся (not-found), берём GET /playlist/<kind>.
        """
        low = str(kind).strip()
        if low.lower() in ("likes", "liked"):
            return self._resolve_liked_playlist(owner)
        if self._is_generated_kind(low):
            return self._resolve_playlist_uuid(low)
        try:
            playlist = self.client.users_playlists(low, owner)
        except Exception as e:
            raise ResolveError(f"Плейлист не найден: {owner}/{low} ({e})") from e
        if playlist:
            return playlist
        raise ResolveError(f"Плейлист не найден: {owner}/{low}")

    @staticmethod
    def _is_generated_kind(kind: str) -> bool:
        """Служебные kind генерируемых плейлистов: lk.<uuid>, ar.<uuid>, uza.<uuid>..."""
        return bool(re.match(r"^[a-z]{2,5}\.", str(kind).lower()))

    def _is_self_owner(self, owner: str) -> bool:
        """'me', uid или логин текущего аккаунта."""
        low = str(owner).strip().lower()
        if low in ("me", ""):
            return True
        try:
            if str(getattr(self.client, "account_uid", "") or "") == low:
                return True
        except Exception:  # noqa: BLE001, S110 — атрибут клиента может отсутствовать
            pass
        own = self._own_login()
        return bool(own and low == str(own).lower())

    def _own_login(self) -> str | None:
        """
        Логин текущего аккаунта (кэшируется).

        В yandex-music нет метода «пользователь по uid», поэтому логин берётся
        из владельцев собственных плейлистов (users_playlists_list) — если
        клиент умеет users(), сначала пробуем его.
        """
        cached = getattr(self, "_own_login_cache", None)
        if cached is not None:
            return cached or None
        login = ""
        # У Client нет метода users() (проверено по справочнику yandex-music),
        # поэтому логин берётся из владельцев собственных плейлистов.
        if not login:
            try:
                for p in self.client.users_playlists_list() or []:
                    owner = getattr(p, "owner", None)
                    owner_login = str(getattr(owner, "login", "") or "")
                    if owner_login:
                        login = owner_login
                        break
            except Exception as e:  # noqa: BLE001 — не удалось узнать логин: сравниваем по uid
                logger.debug(f"Логин аккаунта через плейлисты не получен: {e}")
        self._own_login_cache = login
        return login or None

    def _resolve_playlist_uuid(self, playlist_id: str) -> Any:
        """
        Разрешает плейлист по UUID (включая lk.<uuid> и ar.<uuid>).

        Порядок: официальный API (client.playlist) → список собственных
        плейлистов пользователя → HTML только как крайний fallback.
        """
        # 1. Прямой запрос плейлиста по UUID (работает для публичных плейлистов)
        try:
            playlist = self.client.playlist(playlist_id)
            if playlist:
                return playlist
        except Exception as e:  # noqa: BLE001 — приватный плейлист: пробуем другие способы
            # 2. Ищем среди плейлистов текущего пользователя
            last_error = e
            try:
                my_playlists = self.client.users_playlists_list() or []
                for p in my_playlists:
                    kind = str(getattr(p, "kind", ""))
                    # У Playlist нет .uuid — полный UUID хранится в playlist_uuid.
                    # Совпадение проверяем только по идентификаторам: поиск UUID
                    # подстрокой в названии давал ложные срабатывания.
                    uuid_attr = str(getattr(p, "playlist_uuid", "") or "")
                    if kind == str(playlist_id) or uuid_attr.lower() == str(playlist_id).lower():
                        owner = (
                            getattr(getattr(p, "owner", None), "login", None)
                            or getattr(getattr(p, "owner", None), "uid", None)
                            or getattr(p, "owner_id", "")
                            or 0
                        )
                        return self.client.users_playlists(kind, owner)
            except Exception:  # noqa: BLE001, S110 — список плейлистов не помог: дальше HTML
                pass
            # 3. HTML — только как последний шанс
            try:
                return self._resolve_playlist_html(playlist_id)
            except Exception:  # noqa: BLE001 — любой сбой поиска оформляем как ResolveError
                raise ResolveError(
                    f"Плейлист не найден: {playlist_id} ({last_error})"
                ) from last_error

        raise ResolveError(f"Плейлист не найден: {playlist_id}")

    def _resolve_liked_playlist(self, owner: str | None = None) -> Any:
        """
        Разрешает плейлист «Мне нравится».

        У API Яндекс.Музыки НЕТ маршрута для лайков чужого пользователя:
        GET /users/<login>/playlists/likes отвечает not-found (проверено и на
        своём, и на чужом аккаунте). Ссылка users/<login>/playlists/likes
        корректна только для своего аккаунта; для чужого сразу даём понятную
        ошибку, а не тихо подменяем чужие лайки своими (дефект PR10).
        Публичные чужие «Мне нравится» скачиваются по их собственному UUID:
        https://music.yandex.ru/playlists/lk.<uuid>. Для чужого логина сначала
        пробуется старый маршрут users/<login>/playlists/3 (v0.0.4, см.
        _resolve_foreign_likes); если и он не отвечает — прежняя ошибка
        с подсказкой.

        users_likes_tracks() возвращает TracksList с краткими треками
        (у них нет title/artists), поэтому полноценные Track догружаются
        пакетами по 50 ID через client.tracks() — быстрее, чем fetch_track().
        """
        if owner is not None and not self._is_self_owner(owner):
            return self._resolve_foreign_likes(owner)
        try:
            likes = self.client.users_likes_tracks()
        except Exception as e:
            raise ResolveError(f"Ошибка при получении избранных треков: {e}") from e

        # yandex-music 3.x: TracksList с .tracks; старые версии/мок-клиенты: .list
        short_tracks = list(getattr(likes, "tracks", None) or getattr(likes, "list", None) or [])
        if not short_tracks:
            raise ResolveError("Нет избранных треков")

        full_tracks: list = []
        ids = [str(getattr(t, "track_id", None) or t.id) for t in short_tracks]
        for i in range(0, len(ids), 50):
            try:
                full_tracks.extend(self.client.tracks(ids[i : i + 50]) or [])
            except Exception as e:  # noqa: BLE001 — пакет треков не догружен: оставляем краткие данные
                logger.debug(f"Пакет треков не догружен ({e}), оставляем краткие")
                full_tracks.extend(short_tracks[i : i + 50])

        return LikedPlaylist(full_tracks)

    def _resolve_foreign_likes(self, owner: str) -> Any:
        """
        Фоллбэк для чужого users/<login>/playlists/likes (v0.0.4).

        Старый маршрут GET /users/<login>/playlists/3 у Яндекса иногда всё ещё
        отдаёт плейлист «Мне нравится» пользователя, поэтому сначала пробуем его
        (client.users_playlists(3, user_id=<login>)). Если плейлист найден —
        возвращаем его как обычный Playlist (SourceType.PLAYLIST, тип определяется
        в _as_playlist_resolved). Если API ответил NotFoundError/UnauthorizedError
        или вернул пусто — прежний ResolveError с подсказкой про lk.<uuid> и
        …/playlists/3.
        """
        try:
            playlist = self.client.users_playlists(3, user_id=owner)
        except yandex_music.exceptions.YandexMusicError as e:
            raise self._foreign_likes_error(owner) from e
        if not playlist:
            raise self._foreign_likes_error(owner)
        print(f"INFO: чужие «Мне нравится» получены по старому маршруту users/{owner}/playlists/3")
        return playlist

    @staticmethod
    def _foreign_likes_error(owner: str) -> ResolveError:
        """Ошибка чужого likes: старый маршрут kind=3 не сработал — подсказка альтернатив."""
        return ResolveError(
            f"Чужие «Мне нравится» (users/{owner}/playlists/likes) через API не получаются: "
            f"старый маршрут users/{owner}/playlists/3 не вернул плейлист. "
            f"Возьмите постоянный адрес плейлиста: https://music.yandex.ru/playlists/lk.<uuid> "
            f"(кнопка «Поделиться» на странице «Мне нравится») или ссылку "
            f"https://music.yandex.ru/users/{owner}/playlists/3"
        )

    def _resolve_playlist_html(self, playlist_id: str) -> Any:
        """
        Разрешает плейлист через HTML (крайний fallback, если API не сработал).

        Запрос идёт через `client.request` — тот же объект ConfiguredRequest, что и
        для API: иначе --proxy, --timeout, --no-check-certificate и --tries на этом
        пути игнорировались (был сырой requests.get с жёстким timeout=15).
        """
        import json

        url = f"https://music.yandex.ru/playlists/{playlist_id}"

        try:
            # Request.retrieve возвращает тело ответа байтами; не-2xx превращаются
            # в исключения yandex_music (NotFoundError и т.п.) уже внутри запроса.
            body = self.client.request.retrieve(url)
        except yandex_music.exceptions.YandexMusicError as e:
            raise ResolveError(f"Ошибка при HTML-загрузке плейлиста {playlist_id}: {e}") from e

        html = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body)

        try:
            match = re.search(r"window\.__INITIAL_STATE__\s*=\s*({.*?});", html, re.DOTALL)
            if match:
                data = json.loads(match.group(1))
                playlist_data = self._find_playlist_in_state(data)
                if playlist_data:
                    owner = playlist_data.get("owner", {})
                    owner_login = owner.get("login") or owner.get("uid")
                    kind = playlist_data.get("kind") or playlist_data.get("id")

                    if owner_login and kind:
                        return self.client.users_playlists(str(kind), str(owner_login))

            raise ResolveError(f"Не удалось загрузить плейлист {playlist_id} через HTML")

        except ResolveError:
            raise
        except (ValueError, OSError) as e:
            raise ResolveError(f"Ошибка при HTML-загрузке плейлиста {playlist_id}: {e}") from e

    def _find_playlist_in_state(self, obj: Any, depth: int = 0) -> dict | None:
        """Рекурсивно ищет данные плейлиста в INITIAL_STATE."""
        if depth > 10:
            return None

        if isinstance(obj, dict):
            if "playlist" in obj and isinstance(obj["playlist"], dict):
                p = obj["playlist"]
                if "kind" in p and "owner" in p:
                    return p

            for value in obj.values():
                result = self._find_playlist_in_state(value, depth + 1)
                if result:
                    return result

        elif isinstance(obj, list):
            for item in obj:
                result = self._find_playlist_in_state(item, depth + 1)
                if result:
                    return result

        return None
