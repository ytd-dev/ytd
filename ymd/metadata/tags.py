"""
Запись ID3/Vorbis/MP4-тегов в аудиофайлы.
"""

import logging
from pathlib import Path

import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK, USLT, WOAF
from mutagen.id3._specs import ID3TimeStamp, PictureType
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from yandex_music import Track

from ymd.exceptions import TagError
from ymd.metadata.covers import CoverData

logger = logging.getLogger(__name__)


class TagWriter:
    """
    Записывает теги в аудиофайлы (MP3 — ID3v2.4, FLAC — Vorbis comment,
    M4A/MP4 — MP4 atoms).
    """

    def write_tags(
        self,
        file_path: Path,
        track: Track,
        cover_data: CoverData | None = None,
        lyrics: str | None = None,
        track_number: int | None = None,
        compatibility_level: int = 0,
    ) -> None:
        """
        Записывает теги в аудиофайл.

        Args:
            file_path: путь к файлу
            track: объект трека из yandex-music-api
            cover_data: данные обложки (встраиваются, если переданы)
            lyrics: текст песни (встраивается, если передан)
            track_number: сквозной номер трека в релизе (для многодисковых
                альбомов). Если передан, используется вместо trackPosition.index.
            compatibility_level: уровень совместимости (--compatibility-level):
                >= 1 сохраняет ID3 в версии 2.3 вместо 2.4.

        Raises:
            TagError: если не удалось записать теги.
        """
        try:
            suffix = file_path.suffix.lower()
            if suffix == ".mp3":
                self._write_mp3_tags(
                    file_path, track, cover_data, lyrics, track_number, compatibility_level
                )
            elif suffix == ".flac":
                self._write_flac_tags(file_path, track, cover_data, lyrics, track_number)
            elif suffix in (".m4a", ".mp4"):
                self._write_mp4_tags(file_path, track, cover_data, lyrics, track_number)
            else:
                logger.warning(f"Неизвестный формат файла: {file_path.suffix}")

        except Exception as e:
            raise TagError(f"Ошибка при записи тегов в {file_path}: {e}") from e

    def _extract_track_info(self, track: Track, explicit_track_number: int | None = None) -> dict:
        """
        Извлекает информацию о треке для тегов.

        Исправление бага PR10: album_artists больше не подменяется списком
        исполнителей самого трека — если у альбома исполнители не указаны,
        поле остаётся пустым (тег albumartist просто не пишется).

        Args:
            track: объект трека
            explicit_track_number: сквозной номер трека в релизе. trackPosition.index
                в многодисковом альбоме нумерует треки внутри каждого диска
                (иногда от 0), поэтому для тегов trkn/TRCK/tracknumber предпочтителен
                сквозной номер, посчитанный по volumes релиза.
        """
        # getattr() вместо прямого track.albums/track.artists: функцию вызывают
        # и для кратких объектов трека (TrackShort без albums/artists) —
        # AttributeError здесь уронил бы весь прогон вместо «трек без тегов».
        albums = getattr(track, "albums", None) or []
        album = albums[0] if albums else None

        # Пустые/None имена отбрасываем: иначе в TPE1 попадает '' или 'None' вместо
        # отсутствующего тега.
        track_artists = getattr(track, "artists", None) or []
        artists = [a.name for a in track_artists if getattr(a, "name", None)]
        # Исполнитель альбома — только если реально известен у альбома
        album_artists_list = getattr(album, "artists", None) if album else None
        album_artists = (
            [a.name for a in album_artists_list if getattr(a, "name", None)]
            if album_artists_list
            else []
        )

        # Номер трека и диска. trackPosition у Яндекса — это позиция ВНУТРИ тома
        # (volume/index), поэтому в двухдисковом релизе номера повторяются.
        # real_track_number — сырой index из API, track_number — сквозной (1..N
        # по всему релизу), если он известен из volumes альбома.
        position_index = None
        disc_number = None
        if album is not None:
            track_position = getattr(album, "track_position", None)
            if track_position is not None:
                position_index = getattr(track_position, "index", None)
                disc_number = getattr(track_position, "volume", None)
        track_number = position_index
        if track_number is None:
            # запасной источник: у самого трека может быть position в album
            track_number = getattr(track, "track_number", None)
        if explicit_track_number is not None:
            track_number = explicit_track_number

        # Год
        year = None
        if album is not None:
            if getattr(album, "year", None):
                year = str(album.year)[:4]
            else:
                release_date = getattr(album, "release_date", None)
                if release_date:
                    year = str(release_date)[:4]
        if not year:
            # У подкастов и аудиокниг у альбома year/release_date обычно None,
            # но у каждого трека-эпизода заполнен pub_date ('2026-07-27').
            pub_date = getattr(track, "pub_date", None)
            if pub_date:
                year = str(pub_date)[:4]

        genre = getattr(album, "genre", None) if album else None
        if isinstance(genre, list):
            genre = genre[0] if genre else None

        return {
            "title": getattr(track, "title", None) or "Unknown Title",
            "artists": artists,
            "album_artists": album_artists,
            "album_title": getattr(album, "title", None) or "Unknown Album"
            if album
            else "Unknown Album",
            "track_number": track_number,
            "real_track_number": position_index,
            "disc_number": disc_number,
            "year": year,
            "genre": genre,
            "track_id": getattr(track, "id", None),
            "album_id": getattr(album, "id", None) if album else None,
            "url": f"https://music.yandex.ru/track/{getattr(track, 'id', '?')}",
        }

    def _write_mp3_tags(
        self,
        file_path: Path,
        track: Track,
        cover_data: CoverData | None,
        lyrics: str | None,
        track_number: int | None = None,
        compatibility_level: int = 0,
    ):
        """Записывает ID3 теги в MP3 файл (v2.4; v2.3 при compatibility_level >= 1)."""
        info = self._extract_track_info(track, explicit_track_number=track_number)

        audio = MP3(file_path)
        if audio.tags is None:
            # add_tags() создаёт пустой ID3-контейнер. Прежний except MutagenError
            # повторно открывал тот же файл и молча глотал ошибку.
            audio.add_tags()
        tags = audio.tags
        if tags is None:  # add_tags() обязан повесить ID3; нужно для типов
            raise mutagen.MutagenError(f"Не удалось создать ID3-контейнер в {file_path}")

        tags["TIT2"] = TIT2(encoding=3, text=info["title"])
        tags["TALB"] = TALB(encoding=3, text=info["album_title"])
        if info["artists"]:
            tags["TPE1"] = TPE1(encoding=3, text=info["artists"])

        if info["album_artists"]:
            tags["TPE2"] = TPE2(encoding=3, text=info["album_artists"])

        if info["year"]:
            tags["TDRC"] = TDRC(encoding=3, text=[ID3TimeStamp(info["year"])])

        if info["track_number"]:
            tags["TRCK"] = TRCK(encoding=3, text=str(info["track_number"]))

        if info["disc_number"]:
            tags["TPOS"] = TPOS(encoding=3, text=str(info["disc_number"]))

        if info["genre"]:
            tags["TCON"] = TCON(encoding=3, text=info["genre"])

        # Множественные фреймы (APIC/USLT) хранятся под хеш-ключами, и простая
        # запись tags['USLT'] = ... при повторной записи тегов ДОПИСЫВАЕТ второй
        # фрейм, а не заменяет первый. Сначала удаляем старые полностью.
        if lyrics:
            tags.delall("USLT")
            tags["USLT"] = USLT(encoding=3, text=lyrics)

        if cover_data:
            tags.delall("APIC")
            tags["APIC"] = APIC(
                encoding=3,
                mime=cover_data.mime_type,
                type=3,  # Cover front
                data=cover_data.data,
            )

        # Ссылка на страницу трека. В mutagen WOAF — потомок UrlFrame:
        # конструктор принимает url=, а не text= (с text= писался пустой фрейм).
        # delall нужен, иначе при повторной записи накапливаются пустые WOAF.
        if info["url"]:
            tags.delall("WOAF")
            tags["WOAF"] = WOAF(url=info["url"])

        # --compatibility-level >= 1: ID3v2.3 (старые плееры не понимают 2.4).
        audio.save(v2_version=3 if compatibility_level >= 1 else 4)
        logger.debug(f"Теги записаны в MP3: {file_path}")

    def _write_flac_tags(
        self,
        file_path: Path,
        track: Track,
        cover_data: CoverData | None,
        lyrics: str | None,
        track_number: int | None = None,
    ):
        """Записывает Vorbis-комментарии в FLAC файл."""
        info = self._extract_track_info(track, explicit_track_number=track_number)

        try:
            audio = FLAC(file_path)
        except Exception as e:
            # Молчаливый return означал «теги записаны» для файла, который FLAC-ом не
            # является (неудачный ремукс, битый файл): пользователь получал чистый
            # файл без предупреждения. Ошибку должен видеть вызывающий.
            raise TagError(f"Файл не читается как FLAC ({file_path}): {e}") from e

        audio["title"] = info["title"]
        audio["album"] = info["album_title"]
        if info["artists"]:
            audio["artist"] = info["artists"]
        if info["album_artists"]:
            audio["albumartist"] = info["album_artists"]

        if info["year"]:
            audio["date"] = info["year"]

        if info["track_number"]:
            audio["tracknumber"] = str(info["track_number"])

        if info["disc_number"]:
            audio["discnumber"] = str(info["disc_number"])

        if info["genre"]:
            audio["genre"] = info["genre"]

        if lyrics:
            audio["lyrics"] = lyrics

        if cover_data:
            # Иначе при повторной записи тегов к файлу добавлялась вторая
            # (и третья) копия обложки —Picture не заменяется, а дописывается.
            audio.clear_pictures()
            picture = Picture()
            picture.type = PictureType.COVER_FRONT
            picture.mime = cover_data.mime_type
            picture.data = cover_data.data
            audio.add_picture(picture)

        audio["comment"] = info["url"]

        audio.save()
        logger.debug(f"Теги записаны в FLAC: {file_path}")

    def _write_mp4_tags(
        self,
        file_path: Path,
        track: Track,
        cover_data: CoverData | None,
        lyrics: str | None,
        track_number: int | None = None,
    ):
        """Записывает MP4-атомы в M4A/MP4 файл."""
        info = self._extract_track_info(track, explicit_track_number=track_number)

        audio = MP4(file_path)

        audio["\xa9nam"] = info["title"]
        audio["\xa9alb"] = info["album_title"]
        # Как в MP3 (TPE1) и FLAC: пустой список исполнителей не пишем —
        # пустой \xa9ART плееры показывают как «Unknown»-заглушку вместо отсутствия тега.
        if info["artists"]:
            audio["\xa9ART"] = info["artists"]
        if info["album_artists"]:
            audio["aART"] = info["album_artists"]

        if info["year"]:
            audio["\xa9day"] = info["year"]

        if info["track_number"]:
            audio["trkn"] = [(int(info["track_number"]), 0)]

        if info["disc_number"]:
            audio["disk"] = [(int(info["disc_number"]), 0)]

        if info["genre"]:
            audio["\xa9gen"] = info["genre"]

        if lyrics:
            audio["\xa9lyr"] = lyrics

        if cover_data:
            # MP4 знает только JPEG и PNG. WEBP/GIF нельзя честно пометить как
            # FORMAT_JPEG — плееры показывают битую обложку.
            mime = (cover_data.mime_type or "").lower()
            if mime == "image/png":
                cover_format = MP4Cover.FORMAT_PNG
            elif mime == "image/jpeg":
                cover_format = MP4Cover.FORMAT_JPEG
            else:
                logger.warning(
                    f"Обложка {mime or 'неизвестного типа'} не встраивается в MP4 "
                    f"(поддерживаются только JPEG/PNG): {file_path}"
                )
                cover_format = None

            if cover_format is not None:
                audio["covr"] = [MP4Cover(cover_data.data, imageformat=cover_format)]

        audio["\xa9cmt"] = info["url"]

        audio.save()
        logger.debug(f"Теги записаны в MP4: {file_path}")
