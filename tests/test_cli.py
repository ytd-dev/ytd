"""
Тесты CLI: разбор аргументов (parser) и сценарии main() с кодами возврата.

Сеть, ffmpeg и ~/.ymd исключены фикстурами conftest; клиент и загрузчик
подменяются заглушками в ymd.cli.main.
"""

import re
from pathlib import Path
from typing import Any

import pytest
from factories import (
    FakeClient,
    flac_bytes,
    jpeg_bytes,
    m4a_bytes,
    make_album,
    make_playlist,
    make_track,
    make_track_short,
    mp3_bytes,
    write_bytes,
)

from ymd import __version__
from ymd.cli.main import (
    EXIT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
    _source_description,
    _source_provided,
    collect_tracks,
    main,
)
from ymd.cli.parser import create_parser, parse_args
from ymd.config import AppConfig
from ymd.core.converter import AudioConverter
from ymd.core.downloader import recheck_bitrates, save_tracks_list
from ymd.exceptions import AuthenticationError, ResolveError
from ymd.filesystem.paths import DEFAULT_PATTERNS, SourceType

# --------------------------------------------------------------------------- #
#  Разбор аргументов: значения по умолчанию
# --------------------------------------------------------------------------- #


def test_defaults() -> None:
    _parser, config = parse_args(["--track-id", "1"])

    assert config.quality == 0
    assert config.output_dir == "."
    assert config.tries == 20
    assert config.retry_delay == 5
    assert config.delay == 0.0
    assert config.timeout == 20
    assert config.cover_resolution == "600"
    assert config.lyrics_format == "NONE"
    assert config.compatibility_level == 0
    assert config.embed_cover is True
    assert config.path_pattern is None
    assert config.force_mp3 is False
    assert config.recheck is False
    assert config.debug is False


def test_all_source_flags_map_to_config() -> None:
    for flag, attr, value in (
        ("--url", "url", "X"),
        ("--track-id", "track_id", 42),
        ("--album-id", "album_id", 43),
        ("--artist-id", "artist_id", 44),
        ("--playlist-id", "playlist_id", "X"),
    ):
        _parser, config = parse_args([flag, str(value)])
        assert getattr(config, attr) == value
        assert _source_provided(config)


@pytest.mark.parametrize("flag", ["--track-id", "--album-id", "--artist-id"])
@pytest.mark.parametrize("value", ["0", "-5", "abc", "12x", "1.5"])
def test_numeric_source_ids_must_be_positive(flag: str, value: str) -> None:
    """Числовые ID валидируются как положительные int (выход с кодом 2)."""
    with pytest.raises(SystemExit) as exc:
        parse_args([flag, value])
    assert exc.value.code == 2


def test_no_source_is_allowed_at_parser_level() -> None:
    """Без источника parse_args не падает — это решает main() (нужен для --recheck)."""
    _parser, config = parse_args([])
    assert not _source_provided(config)
    assert config.url is None and config.track_id is None


def test_sources_are_mutually_exclusive() -> None:
    with pytest.raises(SystemExit) as exc:
        parse_args(["--url", "u", "--track-id", "1"])
    assert exc.value.code == 2


def test_boolean_flags() -> None:
    _parser, config = parse_args(
        [
            "--track-id",
            "1",
            "--overwrite",
            "--skip-existing",
            "--unsafe-path",
            "--list-only",
            "--save-unavailable",
            "--stick-to-artist",
            "--only-music",
            "--recheck",
            "--no-check-certificate",
            "--debug",
            "--force-mp3",
        ]
    )
    assert config.overwrite and config.skip_existing and config.unsafe_path
    assert config.list_only and config.save_unavailable
    assert config.stick_to_artist and config.only_music
    assert config.recheck and config.no_check_certificate
    assert config.debug and config.force_mp3


def test_no_embed_cover_disables_embedding() -> None:
    _parser, config = parse_args(["--track-id", "1", "--no-embed-cover"])
    assert config.embed_cover is False


def test_connection_options() -> None:
    _parser, config = parse_args(
        [
            "--track-id",
            "1",
            "--proxy",
            "socks5://127.0.0.1:1080",
            "--tries",
            "3",
            "--retry-delay",
            "0",
            "--delay",
            "1.5",
            "--timeout",
            "7",
        ]
    )
    assert config.proxy_url == "socks5://127.0.0.1:1080"
    assert config.tries == 3
    assert config.retry_delay == 0
    assert config.delay == 1.5
    assert config.timeout == 7


# --------------------------------------------------------------------------- #
#  Разбор аргументов: валидация значений
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("value", ["0", "1", "2", "192", "256", "320"])
def test_quality_accepts_known_values(value: str) -> None:
    _parser, config = parse_args(["--track-id", "1", "-q", value])
    assert config.quality == int(value)


@pytest.mark.parametrize("value", ["3", "128", "-1", "lossless", ""])
def test_quality_rejects_unknown_values(value: str) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_args(["--track-id", "1", "-q", value])
    assert exc.value.code == 2


@pytest.mark.parametrize("value", ["0", "1"])
def test_compatibility_level_accepts(value: str) -> None:
    _parser, config = parse_args(["--track-id", "1", "--compatibility-level", value])
    assert config.compatibility_level == int(value)


@pytest.mark.parametrize("value", ["2", "-1", "x"])
def test_compatibility_level_rejects(value: str) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_args(["--track-id", "1", "--compatibility-level", value])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "value,expected",
    [
        ("original", "original"),
        ("orig", "original"),
        ("ORIGINAL", "original"),
        ("1000", "1000"),
        ("100", "100"),
        (" 600 ", "600"),
    ],
)
def test_cover_resolution_accepts(value: str, expected: str) -> None:
    _parser, config = parse_args(["--track-id", "1", "--cover-resolution", value])
    assert config.cover_resolution == expected


@pytest.mark.parametrize("value", ["99", "0", "abc"])
def test_cover_resolution_rejects(value: str) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_args(["--track-id", "1", "--cover-resolution", value])
    assert exc.value.code == 2


@pytest.mark.parametrize("value,expected", [("none", "NONE"), ("Text", "TEXT"), ("LRC", "LRC")])
def test_lyrics_format_case_insensitive(value: str, expected: str) -> None:
    _parser, config = parse_args(["--track-id", "1", "--lyrics-format", value])
    assert config.lyrics_format == expected


def test_lyrics_format_rejects_unknown() -> None:
    with pytest.raises(SystemExit) as exc:
        parse_args(["--track-id", "1", "--lyrics-format", "sync"])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "flag,bad",
    [
        ("--tries", "0"),
        ("--tries", "-5"),
        ("--tries", "x"),
        ("--retry-delay", "-1"),
        ("--retry-delay", "x"),
        ("--delay", "-0.5"),
        ("--delay", "x"),
        ("--timeout", "0"),
        ("--timeout", "x"),
    ],
)
def test_numeric_options_reject_bad_values(flag: str, bad: str) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_args(["--track-id", "1", flag, bad])
    assert exc.value.code == 2


def test_version_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_args(["--version"])
    assert exc.value.code == 0
    assert "ymd" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
#  Источник токена: флаг > окружение > .env
# --------------------------------------------------------------------------- #


def test_token_flag_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YANDEX_MUSIC_TOKEN", "from-env")
    _parser, config = parse_args(["--track-id", "1", "--token", "from-flag"])
    assert config.token == "from-flag"


def test_token_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YANDEX_MUSIC_TOKEN", "from-env")
    _parser, config = parse_args(["--track-id", "1"])
    assert config.token == "from-env"


def test_token_from_local_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("YANDEX_MUSIC_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "# комментарий\nYANDEX_MUSIC_TOKEN=local-token\n", encoding="utf-8"
    )

    _parser, config = parse_args(["--track-id", "1"])

    assert config.token == "local-token"


def test_token_from_global_env_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_home: Path
) -> None:
    monkeypatch.delenv("YANDEX_MUSIC_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    (fake_home / ".ymd").mkdir(parents=True, exist_ok=True)
    (fake_home / ".ymd" / ".env").write_text(
        'YANDEX_MUSIC_TOKEN="global-token"\n', encoding="utf-8"
    )

    _parser, config = parse_args(["--track-id", "1"])

    assert config.token == "global-token"


def test_local_env_has_priority_over_global(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_home: Path
) -> None:
    monkeypatch.delenv("YANDEX_MUSIC_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("YANDEX_MUSIC_TOKEN=local\n", encoding="utf-8")
    (fake_home / ".ymd").mkdir(parents=True, exist_ok=True)
    (fake_home / ".ymd" / ".env").write_text("YANDEX_MUSIC_TOKEN=global\n", encoding="utf-8")

    _parser, config = parse_args(["--track-id", "1"])

    assert config.token == "local"


def test_env_file_with_utf8_bom(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("YANDEX_MUSIC_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("\ufeffYANDEX_MUSIC_TOKEN=bom-token\n", encoding="utf-8")

    _parser, config = parse_args(["--track-id", "1"])

    assert config.token == "bom-token"


def test_env_file_empty_value_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("YANDEX_MUSIC_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("YANDEX_MUSIC_TOKEN=\n", encoding="utf-8")

    _parser, config = parse_args(["--track-id", "1"])

    assert config.token is None


def test_token_absent_gives_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("YANDEX_MUSIC_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)

    _parser, config = parse_args(["--track-id", "1"])

    assert config.token is None


# --------------------------------------------------------------------------- #
#  Описание источника
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "kwargs,expected",
    [
        ({"url": "https://music.yandex.ru/album/1"}, "https://music.yandex.ru/album/1"),
        ({"track_id": "7"}, "https://music.yandex.ru/track/7"),
        ({"album_id": "7"}, "https://music.yandex.ru/album/7"),
        ({"artist_id": "7"}, "https://music.yandex.ru/artist/7"),
        ({"playlist_id": "likes"}, "плейлист «Мне нравится»"),
        ({"playlist_id": "777/kind"}, "https://music.yandex.ru/users/777/kind"),
        ({"playlist_id": "uuid-here"}, "https://music.yandex.ru/playlists/uuid-here"),
    ],
)
def test_source_description(kwargs: dict[str, Any], expected: str) -> None:
    assert _source_description(AppConfig(**kwargs)) == expected


def test_source_description_empty() -> None:
    assert _source_description(AppConfig()) == ""


# --------------------------------------------------------------------------- #
#  collect_tracks: разные типы источника
# --------------------------------------------------------------------------- #


class FakeDownloader:
    """Заглушка TrackDownloader для тестов сбора треков и main()."""

    def __init__(
        self, tracks: list[Any] | None = None, albums: list[Any] | None = None, errors: int = 0
    ) -> None:
        self.tracks = tracks if tracks is not None else [make_track()]
        self.albums = albums if albums is not None else [make_album()]
        self.errors = errors
        self.download_calls: list[list[Any]] = []
        self.playlist_title = ""
        # заведомо не существующий ffmpeg: main() проверяет его наличие в шапке,
        # и тесты могут считать, сколько раз прозвучало предупреждение
        self.converter = AudioConverter(ffmpeg_path=":this-path-is-not-ffmpeg:")

    def album_tracks(
        self, album: Any, apply_filters: bool = False, artist_id: Any = None
    ) -> list[Any]:
        return list(self.tracks)

    def artist_albums(self, artist_id: Any) -> list[Any]:
        return list(self.albums)

    def expand_short_tracks(self, shorts: list[Any]) -> list[Any]:
        return [make_track(track_id=str(s.id)) for s in shorts]

    def download_tracks(self, tracks: list[Any]) -> Any:
        self.download_calls.append(list(tracks))

        class Stats:
            errors = self.errors

            @staticmethod
            def print_summary() -> None:
                return None

        return Stats()

    def save_unavailable_report(self, clear: bool = False) -> Path | None:
        return Path("unavailable.txt")


def test_collect_tracks_track_object() -> None:
    track = make_track()
    got = collect_tracks(track, FakeDownloader())
    assert got == [track]


def test_collect_tracks_artist_uses_albums() -> None:
    from yandex_music import Artist

    track = make_track()
    downloader = FakeDownloader(tracks=[track], albums=[make_album("a1"), make_album("a2")])
    got = collect_tracks(Artist(id=42, name="X"), downloader)

    assert got == [track, track]


def test_collect_tracks_album() -> None:
    track = make_track()
    assert collect_tracks(make_album(), FakeDownloader(tracks=[track])) == [track]


def test_collect_tracks_playlist_expands_shorts() -> None:
    playlist = make_playlist()
    playlist.tracks = [make_track_short("11"), make_track_short("22")]

    got = collect_tracks(playlist, FakeDownloader())

    assert [t.id for t in got] == ["11", "22"]


def test_collect_tracks_list_mixes_full_and_short() -> None:
    full = make_track(track_id="1")
    shorts = [make_track_short("2")]

    got = collect_tracks([full, None] + shorts, FakeDownloader())

    assert [t.id for t in got] == ["1", "2"]


def test_collect_tracks_empty_source() -> None:
    assert collect_tracks(None, FakeDownloader()) == []


def test_collect_tracks_unknown_source_raises() -> None:
    with pytest.raises(ResolveError):
        collect_tracks(object(), FakeDownloader())


# --------------------------------------------------------------------------- #
#  recheck: отчёт по реальным битрейтам
# --------------------------------------------------------------------------- #


def test_recheck_groups_by_bitrate(tmp_path: Path) -> None:
    write_bytes(tmp_path / "a.mp3", mp3_bytes(frames=6))
    write_bytes(tmp_path / "sub" / "b.mp3", mp3_bytes(frames=3))

    groups = recheck_bitrates(str(tmp_path))

    assert set(groups) == {128}
    assert len(groups[128]) == 2


def test_recheck_covers_flac_and_m4a(tmp_path: Path) -> None:
    """--recheck смотрит не только на MP3: FLAC и M4A тоже должны попадать в отчёт."""
    write_bytes(tmp_path / "a.flac", flac_bytes())
    write_bytes(tmp_path / "b.m4a", m4a_bytes())

    groups = recheck_bitrates(str(tmp_path))

    # синтетические lossless/MP4-файлы читаются, но битрейт в них не определён → группа 0
    assert set(groups) == {0}
    assert len(groups[0]) == 2


def test_recheck_ignores_non_audio(tmp_path: Path) -> None:
    write_bytes(tmp_path / "cover.jpg", jpeg_bytes())
    write_bytes(tmp_path / "track.lrc", b"[00:00.00]text")

    assert recheck_bitrates(str(tmp_path)) == {}


def test_recheck_broken_file_grouped_as_minus_one(tmp_path: Path) -> None:
    write_bytes(tmp_path / "broken.mp3", b"not mp3")

    groups = recheck_bitrates(str(tmp_path))

    assert -1 in groups


def test_recheck_empty_dir(tmp_path: Path) -> None:
    assert recheck_bitrates(str(tmp_path)) == {}


def test_save_tracks_list(tmp_path: Path) -> None:
    path = save_tracks_list(
        [make_track(track_id="1", title="Первый"), make_track(track_id="2", title="Второй")],
        str(tmp_path),
    )

    text = Path(path).read_text(encoding="utf-8")

    assert "Первый" in text and "Второй" in text


# --------------------------------------------------------------------------- #
#  main(): коды возврата и ключевые ветки
# --------------------------------------------------------------------------- #


@pytest.fixture
def stub_client(monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    """create_client_from_config возвращает заглушку (без токена и сети)."""
    client = FakeClient()
    monkeypatch.setattr("ymd.cli.main.create_client_from_config", lambda _config: client)
    return client


def test_main_requires_source_or_recheck(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--dir", "."])
    assert exc.value.code == 2
    assert "нужно указать источник" in capsys.readouterr().err


def test_main_force_mp3_only_with_low_quality(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--track-id", "1", "-q", "320", "--force-mp3"])
    assert exc.value.code == 2
    assert "--force-mp3" in capsys.readouterr().err


def test_main_recheck_without_source(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_bytes(tmp_path / "a.mp3", mp3_bytes())

    assert main(["--recheck", "--dir", str(tmp_path)]) == EXIT_SUCCESS

    out = capsys.readouterr().out
    assert "битрейтов" in out
    assert "128 kbps" in out


def test_main_recheck_no_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--recheck", "--dir", str(tmp_path)]) == EXIT_SUCCESS
    assert "Аудиофайлы не найдены" in capsys.readouterr().out


def test_main_track_flow_success(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stub_client: FakeClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ymd.api.resolver import ResolvedSource

    track = make_track()
    downloader = FakeDownloader(tracks=[track])
    monkeypatch.setattr("ymd.cli.main.TrackDownloader", lambda *_a: downloader)
    monkeypatch.setattr(
        "ymd.cli.main._resolve_source", lambda _c, _cl: ResolvedSource(track, SourceType.TRACK)
    )

    rc = main(["--track-id", "1", "--dir", str(tmp_path)])

    assert rc == EXIT_SUCCESS
    assert downloader.download_calls == [[track]]
    out = capsys.readouterr().out
    assert "Найдено треков: 1" in out
    assert DEFAULT_PATTERNS[SourceType.TRACK] in out


def test_main_uses_user_path_pattern(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stub_client: FakeClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ymd.api.resolver import ResolvedSource

    monkeypatch.setattr("ymd.cli.main.TrackDownloader", lambda *_a: FakeDownloader())
    monkeypatch.setattr(
        "ymd.cli.main._resolve_source",
        lambda _c, _cl: ResolvedSource(make_track(), SourceType.ALBUM),
    )

    main(["--track-id", "1", "--dir", str(tmp_path), "--path-pattern", "{title}"])

    out = capsys.readouterr().out
    assert "указан пользователем" in out
    assert "{title}" in out


def test_main_no_tracks_found(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stub_client: FakeClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ymd.api.resolver import ResolvedSource

    monkeypatch.setattr("ymd.cli.main.TrackDownloader", lambda *_a: FakeDownloader(tracks=[]))
    monkeypatch.setattr(
        "ymd.cli.main._resolve_source",
        lambda _c, _cl: ResolvedSource(make_album(), SourceType.ALBUM),
    )

    assert main(["--album-id", "1", "--dir", str(tmp_path)]) == EXIT_SUCCESS
    assert "Не найдено треков." in capsys.readouterr().out


def test_main_list_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stub_client: FakeClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ymd.api.resolver import ResolvedSource

    downloader = FakeDownloader(tracks=[make_track(title="Песня")])
    monkeypatch.setattr("ymd.cli.main.TrackDownloader", lambda *_a: downloader)
    monkeypatch.setattr(
        "ymd.cli.main._resolve_source",
        lambda _c, _cl: ResolvedSource(make_track(), SourceType.TRACK),
    )

    assert main(["--track-id", "1", "--dir", str(tmp_path), "--list-only"]) == EXIT_SUCCESS

    assert downloader.download_calls == []
    assert "Список сохранён" in capsys.readouterr().out
    assert list(tmp_path.glob("*.txt"))


def test_main_errors_make_exit_code_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stub_client: FakeClient
) -> None:
    from ymd.api.resolver import ResolvedSource

    monkeypatch.setattr("ymd.cli.main.TrackDownloader", lambda *_a: FakeDownloader(errors=2))
    monkeypatch.setattr(
        "ymd.cli.main._resolve_source",
        lambda _c, _cl: ResolvedSource(make_track(), SourceType.TRACK),
    )

    assert main(["--track-id", "1", "--dir", str(tmp_path)]) == EXIT_ERROR


def test_main_save_unavailable_report(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stub_client: FakeClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ymd.api.resolver import ResolvedSource

    monkeypatch.setattr("ymd.cli.main.TrackDownloader", lambda *_a: FakeDownloader(errors=1))
    monkeypatch.setattr(
        "ymd.cli.main._resolve_source",
        lambda _c, _cl: ResolvedSource(make_track(), SourceType.TRACK),
    )

    assert main(["--track-id", "1", "--dir", str(tmp_path), "--save-unavailable"]) == EXIT_ERROR
    assert "unavailable.txt" in capsys.readouterr().out


def test_main_authentication_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(_config: Any) -> Any:
        raise AuthenticationError("нет токена")

    monkeypatch.setattr("ymd.cli.main.create_client_from_config", boom)

    assert main(["--track-id", "1", "--dir", str(tmp_path)]) == EXIT_ERROR
    assert "ОШИБКА: нет токена" in capsys.readouterr().out


def test_main_resolve_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stub_client: FakeClient,
    capsys: pytest.CaptureFixture[str],
) -> None:

    def boom(_config: Any, _client: Any) -> Any:
        raise ResolveError("ссылка не распознана")

    monkeypatch.setattr("ymd.cli.main.TrackDownloader", lambda *_a: FakeDownloader())
    monkeypatch.setattr("ymd.cli.main._resolve_source", boom)

    assert main(["--url", "https://example.com", "--dir", str(tmp_path)]) == EXIT_ERROR
    assert "ссылка не распознана" in capsys.readouterr().out


def test_main_unexpected_error_prefix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stub_client: FakeClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def boom(_config: Any, _client: Any) -> Any:
        raise ValueError("случайность")

    monkeypatch.setattr("ymd.cli.main.TrackDownloader", lambda *_a: FakeDownloader())
    monkeypatch.setattr("ymd.cli.main._resolve_source", boom)

    assert main(["--track-id", "1", "--dir", str(tmp_path)]) == EXIT_ERROR
    assert "Непредвиденная ошибка: случайность" in capsys.readouterr().out


def test_main_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stub_client: FakeClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def boom(_config: Any, _client: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr("ymd.cli.main.TrackDownloader", lambda *_a: FakeDownloader())
    monkeypatch.setattr("ymd.cli.main._resolve_source", boom)

    assert main(["--track-id", "1", "--dir", str(tmp_path)]) == EXIT_INTERRUPTED
    assert "Прервано пользователем" in capsys.readouterr().out


def test_main_prints_quality_note(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stub_client: FakeClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ymd.api.resolver import ResolvedSource

    monkeypatch.setattr("ymd.cli.main.TrackDownloader", lambda *_a: FakeDownloader(tracks=[]))
    monkeypatch.setattr(
        "ymd.cli.main._resolve_source",
        lambda _c, _cl: ResolvedSource(make_album(), SourceType.ALBUM),
    )

    main(["--album-id", "1", "--dir", str(tmp_path), "-q", "320"])

    assert "Качество:" in capsys.readouterr().out


def test_main_recheck_after_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stub_client: FakeClient
) -> None:
    from ymd.api.resolver import ResolvedSource

    write_bytes(tmp_path / "a.mp3", mp3_bytes())
    monkeypatch.setattr("ymd.cli.main.TrackDownloader", lambda *_a: FakeDownloader())
    monkeypatch.setattr(
        "ymd.cli.main._resolve_source",
        lambda _c, _cl: ResolvedSource(make_track(), SourceType.TRACK),
    )

    assert main(["--track-id", "1", "--dir", str(tmp_path), "--recheck"]) == EXIT_SUCCESS


# --------------------------------------------------------------------------- #
#  Справка: баннер, выравнивание колонок, примеры
# --------------------------------------------------------------------------- #


def test_version_constant_matches_pyproject() -> None:
    """Версия в пакете и в pyproject.toml обязана совпадать (релиз 0.0.4)."""
    root = Path(__file__).resolve().parent.parent
    match = re.search(r'^version = "([^"]+)"', (root / "pyproject.toml").read_text("utf-8"), re.M)

    assert match is not None
    assert match.group(1) == __version__ == "0.0.4"


def test_help_starts_with_version_banner() -> None:
    lines = create_parser().format_help().splitlines()

    assert (
        lines[0]
        == f"YMD (v{__version__}) — Download tracks, albums, artists and playlists from Yandex Music."
    )
    assert set(lines[1]) == {"="}
    assert lines[2] == ""
    assert lines[3].startswith("usage:")


def test_help_banner_mentions_version_number() -> None:
    assert f"YMD (v{__version__})" in create_parser().format_help()


def test_missing_source_output_starts_with_banner(capsys: pytest.CaptureFixture[str]) -> None:
    """И при запуске без источника первой строкой идёт баннер, потом usage/ошибка."""
    with pytest.raises(SystemExit):
        main(["--dir", "."])

    lines = capsys.readouterr().err.splitlines()
    assert lines[0].startswith(f"YMD (v{__version__})")
    assert set(lines[1]) == {"="}
    usage_line = next(i for i, line in enumerate(lines) if line.startswith("usage:"))
    assert usage_line > 1
    assert any(line.startswith("ymd: error:") for line in lines)


def test_help_option_column_is_single(capsys: pytest.CaptureFixture[str]) -> None:
    """Описания всех ключей начинаются с одного столбца — правая колонка ровная."""
    positions: set[int] = set()
    for line in create_parser().format_help().splitlines():
        if not line.startswith("  -"):
            continue
        gap = re.search(r"\s\s\S", line)
        assert gap is not None, f"описание уехало на новую строку: {line!r}"
        positions.add(gap.start() + 2)

    assert len(positions) == 1
    assert next(iter(positions)) <= 42


@pytest.mark.parametrize(
    "flag",
    ["-q, --quality {", "--cover-resolution original|N", "--lyrics-format {NONE"],
)
def test_long_options_keep_help_on_the_same_line(flag: str) -> None:
    """Длинные ключи не вытесняют описание на следующую строку."""
    line = next(
        raw for raw in create_parser().format_help().splitlines() if raw.strip().startswith(flag)
    )

    assert len(line.split()) > len(flag.split())


def test_quality_metavar_not_duplicated_in_help() -> None:
    """Метавар/choices не дублируется у каждой опции пары (Py 3.10–3.12 vs 3.13+).

    Python 3.10–3.12 отрисовывает вызов как
    «-q {0,1,2,192,256,320}, --quality {0,1,2,192,256,320}» (metavar у каждой
    опции), Python 3.13+ — «-q, --quality {0,1,2,192,256,320}» один раз.
    YmdHelpFormatter._format_action_invocation фиксирует новый формат на всех
    версиях: метавар встречается в справке ровно дважды — в строке usage и в
    строке опции (при дублировании было бы три).
    """
    help_text = create_parser().format_help()

    option_line = next(raw for raw in help_text.splitlines() if raw.strip().startswith("-q,"))
    assert option_line.strip().startswith("-q, --quality {0,1,2,192,256,320}")
    # описание остаётся в той же строке, что и ключи
    assert len(option_line.split()) > 3
    # usage (1) + строка опции (1); старый формат дал бы 3
    assert help_text.count("{0,1,2,192,256,320}") == 2


def test_help_ends_with_examples() -> None:
    epilog = create_parser().format_help().split("examples:")[-1]
    commands = [raw.strip() for raw in epilog.splitlines() if raw.strip().startswith("ymd ")]

    assert len(commands) >= 3
    assert any("--list-only" in c for c in commands)
    assert any("-q 320 --skip-existing" in c for c in commands)


def test_version_flag_prints_release(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--version"])

    assert f"ymd {__version__}" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
#  Предупреждение об отсутствии FFmpeg в шапке запуска
# --------------------------------------------------------------------------- #


def _stub_track_run(monkeypatch: pytest.MonkeyPatch) -> FakeDownloader:
    from ymd.api.resolver import ResolvedSource

    downloader = FakeDownloader(tracks=[make_track()])
    monkeypatch.setattr("ymd.cli.main.TrackDownloader", lambda *_a: downloader)
    monkeypatch.setattr(
        "ymd.cli.main._resolve_source",
        lambda _c, _cl: ResolvedSource(make_track(), SourceType.TRACK),
    )
    return downloader


@pytest.mark.parametrize("flags", [["-q", "2"], ["-q", "192"], ["-q", "320"], ["--force-mp3"]])
def test_main_warns_about_missing_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stub_client: FakeClient,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    """Без ffmpeg там, где нужна конвертация, — предупреждение с командами установки."""
    _stub_track_run(monkeypatch)

    assert main(["--track-id", "1", "--dir", str(tmp_path), *flags]) == EXIT_SUCCESS

    out = capsys.readouterr().out
    assert "ffmpeg не найден" in out
    assert "winget install Gyan.FFmpeg" in out
    assert "sudo apt update && sudo apt install -y ffmpeg" in out
    assert "brew install ffmpeg" in out
    assert out.count("ffmpeg не найден") == 1, "предупреждение не должно повторяться на треках"


@pytest.mark.parametrize("flags", [[], ["-q", "1"], ["--list-only", "-q", "320"]])
def test_main_silent_about_ffmpeg_when_not_needed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stub_client: FakeClient,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    """-q 0/1 без --force-mp3 и --list-only ffmpeg не требуют — молчим."""
    _stub_track_run(monkeypatch)

    main(["--track-id", "1", "--dir", str(tmp_path), *flags])

    assert "ffmpeg не найден" not in capsys.readouterr().out


def test_main_recheck_without_source_needs_no_ffmpeg(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_bytes(tmp_path / "a.mp3", mp3_bytes())

    assert main(["--recheck", "--dir", str(tmp_path), "-q", "320"]) == EXIT_SUCCESS

    out = capsys.readouterr().out
    assert "ffmpeg не найден" not in out
    assert "128 kbps" in out
