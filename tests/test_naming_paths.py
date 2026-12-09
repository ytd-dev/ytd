"""
Тесты именования и путей (ymd/filesystem/naming.py, ymd/filesystem/paths.py).

Зафиксировано текущее поведение: шаблоны по умолчанию, очистка имён,
безопасный/небезопасный режим путей, коллизии имён и форматирование размера.
"""

from pathlib import Path
from typing import Any

import pytest

from ymd.exceptions import FileSystemError, PathError
from ymd.filesystem.naming import PLACEHOLDERS, FileNamer
from ymd.filesystem.paths import (
    DEFAULT_PATTERNS,
    SOURCE_TYPE_LABELS,
    SourceType,
    ensure_directory,
    format_size,
    get_file_size,
    get_unique_filename,
    sanitize_filename,
    sanitize_path,
    select_default_pattern,
)

# --------------------------------------------------------------------------- #
#  Хелперы
# --------------------------------------------------------------------------- #


def assert_same_rel_path(actual: str, expected: str) -> None:
    """
    Сравнивает относительный путь независимо от разделителя платформы.

    FileNamer.format_filename возвращает str(Path(*parts)): на Windows части
    склеиваются через os.sep ('\\'), а в ожидаемых значениях записан '/' из
    шаблона. Равенство Path(...) сравнивает те же компоненты на любой ОС
    (WindowsPath игнорирует разницу '/' и '\\').
    """
    assert Path(actual) == Path(expected)


def track_info(**overrides: Any) -> dict[str, Any]:
    """Словарь в формате _build_track_info() (core/downloader.py)."""
    info: dict[str, Any] = {
        "id": "10994777",
        "title": "Sapphire",
        "artists": ["The Smiths"],
        "album": "Rank",
        "album_artists": ["The Smiths"],
        "track_number": 3,
        "real_track_number": 3,
        "disc_number": 1,
        "year": "1988",
        "genre": "rock",
        "duration": 251,
        "bitrate": 320,
        "playlist": "",
    }
    info.update(overrides)
    return info


# --------------------------------------------------------------------------- #
#  Шаблоны по умолчанию
# --------------------------------------------------------------------------- #


def test_default_patterns_cover_all_source_types() -> None:
    assert set(DEFAULT_PATTERNS) == set(SourceType)
    assert set(SOURCE_TYPE_LABELS) == set(SourceType)


@pytest.mark.parametrize(
    ("source_type", "expected"),
    [
        (SourceType.TRACK, "{artists} - {title}"),
        (SourceType.ALBUM, "{artists} - {album}/{track_number_padded} {artists} - {title}"),
        (
            SourceType.ARTIST_DISCOGRAPHY,
            "{artists}/{album}/{track_number_padded} {artists} - {title}",
        ),
        (SourceType.ARTIST_TRACKS, "{artists}/{artists} - {title}"),
        (SourceType.ARTIST_PODCASTS, "{artists}/{artists} - {title}"),
        (SourceType.PLAYLIST, "{playlist}/{artists} - {title}"),
    ],
)
def test_select_default_pattern(source_type: SourceType, expected: str) -> None:
    assert select_default_pattern(source_type) == expected
    # строковое значение Enum тоже принимается
    assert select_default_pattern(source_type.value) == expected


@pytest.mark.parametrize("unknown", ["unknown", "label", "", "TRACK"])
def test_select_default_pattern_unknown_falls_back_to_album(unknown: str) -> None:
    """Неизвестный тип источника трактуется как альбом (историческое поведение)."""
    assert select_default_pattern(unknown) == select_default_pattern(SourceType.ALBUM)


def test_placeholders_match_config() -> None:
    """Набор плейсхолдеров FileNamer синхронизирован с config.PATH_PLACEHOLDERS."""
    from ymd.config import PATH_PLACEHOLDERS

    assert set(PLACEHOLDERS) == set(PATH_PLACEHOLDERS)
    namer = FileNamer()
    assert namer.get_available_placeholders() is PLACEHOLDERS


# --------------------------------------------------------------------------- #
#  sanitize_filename / sanitize_path
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("normal name", "normal name"),
        ("a<b>c", "a_b_c"),
        ('d:e"f', "d_e_f"),
        ("g|h/i\\j?k", "g_h_i_j_k"),
        ("trailing dots...", "trailing dots"),
        ("  padded  ", "padded"),
        ("ctrl\x00\x07seq\x1b", "ctrlseq"),
        ("", "untitled"),
        ("...", "untitled"),
        ("   ", "untitled"),
    ],
)
def test_sanitize_filename(raw: str, expected: str) -> None:
    assert sanitize_filename(raw) == expected


def test_sanitize_filename_custom_replacement() -> None:
    assert sanitize_filename("a:b", replacement="-") == "a-b"


def test_sanitize_filename_nfkc_normalization() -> None:
    """NFKC: лигатуры и полноширинные символы приводятся к обычным."""
    assert sanitize_filename("ﬁle") == "file"
    assert sanitize_filename("ＡＢ") == "AB"


def test_sanitize_filename_length_limit() -> None:
    """Лимит — 240 БАЙТ UTF-8 (запас под расширение и '.part'), не 250 символов."""
    assert len(sanitize_filename("x" * 400)) == 240
    assert len(sanitize_filename("x" * 400).encode("utf-8")) == 240


def test_sanitize_filename_limits_bytes_not_characters() -> None:
    """РЕГРЕССИЯ: кириллица/эмодзи — 2 байта на символ, старый лимит «250 символов»
    давал 500+ байт и ENAMETOOLONG при записи.
    """
    name = sanitize_filename("П" * 400)
    assert len(name.encode("utf-8")) <= 240
    assert len(name) == 120

    emoji = sanitize_filename("🙂" * 200)
    assert len(emoji.encode("utf-8")) <= 240


def test_sanitize_filename_truncation_does_not_split_multibyte() -> None:
    """Обрезка по байтам не должна рвать многобайтовый символ пополам."""
    name = sanitize_filename("a" * 239 + "🙂")
    assert name.encode("utf-8").decode("utf-8") == name
    assert len(name.encode("utf-8")) <= 240


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("CON", "_CON"),
        ("con", "_con"),
        ("CoM3", "_CoM3"),
        ("nul", "_nul"),
        ("LPT1", "_LPT1"),
        ("COM9", "_COM9"),
        ("PRN", "_PRN"),
        ("AUX", "_AUX"),
    ],
)
def test_sanitize_filename_escapes_windows_reserved(raw: str, expected: str) -> None:
    """РЕГРЕССИЯ: «CON.mp3» создаётся, но читается только через '\\\\?\\' — экранируем."""
    assert sanitize_filename(raw) == expected


def test_sanitize_filename_reserved_with_extension_is_escaped() -> None:
    """Зарезервированное имя с расширением тоже экранируется, обычные — нет."""
    assert sanitize_filename("CON.txt") == "_CON.txt"
    assert sanitize_filename("concert") == "concert"
    assert sanitize_filename("C1H4") == "C1H4"
    assert sanitize_filename("COM0") == "COM0"


def test_sanitize_filename_strips_trailing_dots_and_spaces_together() -> None:
    """РЕГРЕССИЯ: 'name. . ' и 'name .' → 'name' (Windows отбрасывает и точки, и пробелы)."""
    assert sanitize_filename("name. . ") == "name"
    assert sanitize_filename("name .") == "name"
    assert sanitize_filename("track 01 ") == "track 01"


def test_sanitize_path_cleans_every_component() -> None:
    cleaned = sanitize_path(Path("bad:name") / "sub/dir" / "fi?le.mp3")
    assert cleaned == Path("bad_name") / "sub" / "dir" / "fi_le.mp3"


def test_sanitize_path_empty_returns_dot() -> None:
    assert sanitize_path(Path("")) == Path(".")


# --------------------------------------------------------------------------- #
#  ensure_directory / get_file_size / get_unique_filename / format_size
# --------------------------------------------------------------------------- #


def test_ensure_directory_creates_nested(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b" / "c"
    ensure_directory(target)
    assert target.is_dir()
    ensure_directory(target)  # повторный вызов не ошибка


def test_ensure_directory_wraps_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(Path, "mkdir", boom)
    with pytest.raises(FileSystemError) as exc:
        ensure_directory(tmp_path / "x")
    assert "Не удалось создать директорию" in str(exc.value)


def test_get_file_size(tmp_path: Path) -> None:
    f = tmp_path / "f.bin"
    f.write_bytes(b"12345")
    assert get_file_size(f) == 5


def test_get_file_size_missing(tmp_path: Path) -> None:
    with pytest.raises(FileSystemError):
        get_file_size(tmp_path / "missing.bin")


def test_get_unique_filename_no_collision(tmp_path: Path) -> None:
    target = tmp_path / "track.mp3"
    assert get_unique_filename(target) == target


def test_get_unique_filename_suffixes(tmp_path: Path) -> None:
    first = tmp_path / "track.mp3"
    first.write_text("a")
    assert get_unique_filename(first) == tmp_path / "track (1).mp3"

    (tmp_path / "track (1).mp3").write_text("b")
    assert get_unique_filename(first) == tmp_path / "track (2).mp3"


def test_get_unique_filename_dotted_stem(tmp_path: Path) -> None:
    """Точка в имени не должна ломать разбор stem/suffix."""
    first = tmp_path / "Mr. Brightside.flac"
    first.write_text("a")
    assert get_unique_filename(first) == tmp_path / "Mr. Brightside (1).flac"


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, "0.00 B"),
        (999, "999.00 B"),
        (1024, "1.00 KB"),
        (1536, "1.50 KB"),
        (1024**2, "1.00 MB"),
        (1024**3, "1.00 GB"),
        (1024**4, "1.00 TB"),
        (5 * 1024**4, "5.00 TB"),
    ],
)
def test_format_size(size: int, expected: str) -> None:
    assert format_size(size) == expected


# --------------------------------------------------------------------------- #
#  FileNamer: шаблоны по умолчанию
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("source_type", "expected"),
    [
        (SourceType.TRACK, "The Smiths - Sapphire.mp3"),
        (SourceType.ALBUM, "The Smiths - Rank/03 The Smiths - Sapphire.mp3"),
        (SourceType.ARTIST_DISCOGRAPHY, "The Smiths/Rank/03 The Smiths - Sapphire.mp3"),
        (SourceType.ARTIST_TRACKS, "The Smiths/The Smiths - Sapphire.mp3"),
        (SourceType.ARTIST_PODCASTS, "The Smiths/The Smiths - Sapphire.mp3"),
    ],
)
def test_default_patterns_render(source_type: SourceType, expected: str) -> None:
    rendered = FileNamer().format_filename(
        track_info(), select_default_pattern(source_type), ".mp3"
    )
    assert_same_rel_path(rendered, expected)


def test_playlist_pattern_uses_playlist_title() -> None:
    namer = FileNamer()
    pattern = select_default_pattern(SourceType.PLAYLIST)
    rendered = namer.format_filename(track_info(playlist="Мне нравится"), pattern, ".flac")
    assert_same_rel_path(rendered, "Мне нравится/The Smiths - Sapphire.flac")


def test_playlist_pattern_without_title_drops_segment() -> None:
    """Пустой {playlist} не создаёт пустой сегмент каталога."""
    namer = FileNamer()
    pattern = select_default_pattern(SourceType.PLAYLIST)
    assert (
        namer.format_filename(track_info(playlist=""), pattern, ".mp3")
        == "The Smiths - Sapphire.mp3"
    )


# --------------------------------------------------------------------------- #
#  FileNamer: плейсхолдеры и значения по умолчанию
# --------------------------------------------------------------------------- #


def test_all_placeholders_render() -> None:
    pattern = (
        "{id}~{title}~{artists}~{artist}~{album}~{album_artist}~{track_number}~"
        "{track_number_padded}~{real_track_number}~{real_track_number_padded}~"
        "{disc_number}~{year}~{genre}~{duration}~{bitrate}~{extension_no_dot}~{playlist}"
    )
    info = track_info(
        artists=["A", "B"],
        album_artists=["C"],
        playlist="Pl",
    )
    rendered = FileNamer().format_filename(info, pattern, extension="")
    assert rendered == ("10994777~Sapphire~A, B~A~Rank~C~3~03~3~03~1~1988~rock~251~320~~Pl")
    # с расширением {extension_no_dot} заполняется автоматически
    assert FileNamer().format_filename(info, pattern, ".flac").endswith("~flac~Pl.flac")


def test_missing_values_use_defaults() -> None:
    info = track_info(
        id=None,
        title=None,
        album=None,
        artists=[],
        album_artists=[],
        track_number=None,
        real_track_number=None,
        disc_number=None,
        year=None,
        genre=None,
        duration=None,
        bitrate=None,
    )
    namer = FileNamer()
    rendered = namer.format_filename(info, "{id}/{title}/{album}/{artist}/{album_artist}", ".mp3")
    assert_same_rel_path(
        rendered, "unknown/Unknown Title/Unknown Album/Unknown Artist/Unknown Artist.mp3"
    )
    # пустые числовые плейсхолдеры не оставляют пустых сегментов
    assert namer.format_filename(info, "{track_number} - {title}", ".mp3") == "- Unknown Title.mp3"
    # если ВСЕ сегменты шаблона пусты — это ошибка, а не запись в корень --dir
    with pytest.raises(PathError):
        namer.format_filename(info, "{disc_number}/{genre}/{year}", ".mp3")


def test_real_track_number_defaults_to_track_number() -> None:
    """Если real_track_number не задан, берётся track_number (см. naming.py:186)."""
    info = track_info()
    del info["real_track_number"]
    rendered = FileNamer().format_filename(info, "{track_number}-{real_track_number}", ".mp3")
    assert rendered == "3-3.mp3"


def test_multidisc_numbering_is_independent() -> None:
    info = track_info(track_number=27, real_track_number=5, disc_number=3)
    rendered = FileNamer().format_filename(
        info, "{disc_number}/{track_number_padded} {real_track_number_padded} - {title}", ".mp3"
    )
    assert_same_rel_path(rendered, "3/27 05 - Sapphire.mp3")


def test_non_numeric_track_number_raises_path_error() -> None:
    with pytest.raises(PathError):
        FileNamer().format_filename(track_info(track_number="abc"), "{track_number}", ".mp3")


# --------------------------------------------------------------------------- #
#  FileNamer: расширение
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("extension", [".mp3", "mp3"])
def test_extension_dot_normalization(extension: str) -> None:
    assert FileNamer().format_filename(track_info(), "{title}", extension) == "Sapphire.mp3"


def test_empty_extension_for_base_name() -> None:
    namer = FileNamer()
    assert namer.format_filename(track_info(), "{title}", extension="") == "Sapphire"
    assert namer.get_base_name(track_info(), "{artists}/{title}") == "Sapphire"
    assert namer.get_base_name(track_info(), "{title}") == "Sapphire"


def test_dotted_title_not_truncated_by_extension() -> None:
    """Расширение добавляется суффиксом, а не with_suffix: точки в имени сохраняются."""
    namer = FileNamer()
    assert (
        namer.format_filename(track_info(title="Mr. Brightside"), "{title}", ".mp3")
        == "Mr. Brightside.mp3"
    )
    assert namer.get_base_name(track_info(title="Mr. Brightside"), "{title}") == "Mr. Brightside"


def test_extension_placeholder_in_pattern() -> None:
    namer = FileNamer()
    assert namer.format_filename(track_info(), "{title}{extension}", ".flac") == "Sapphire.flac"
    assert (
        namer.format_filename(track_info(), "{title}.{extension_no_dot}", ".flac")
        == "Sapphire.flac"
    )


def test_extension_already_in_name_is_not_duplicated() -> None:
    assert (
        FileNamer().format_filename(track_info(title="Sapphire.mp3"), "{title}", ".mp3")
        == "Sapphire.mp3"
    )


# --------------------------------------------------------------------------- #
#  FileNamer: безопасный режим (по умолчанию)
# --------------------------------------------------------------------------- #


def test_safe_mode_replaces_windows_forbidden_chars() -> None:
    namer = FileNamer()
    info = track_info(title='A:B <C> "D"? E|F', artists=["X/Y"])
    rendered = namer.format_filename(info, "{artists}/{title}", ".mp3")
    assert_same_rel_path(rendered, "X_Y/A_B _C_ _D__ E_F.mp3")


def test_safe_mode_keeps_dots_inside_name() -> None:
    rendered = FileNamer().format_filename(track_info(title="Эска. Палиndrom"), "{title}", ".mp3")
    assert rendered == "Эска. Палиndrom.mp3"


@pytest.mark.parametrize("pattern", ["", "/", "///", "{genre}", "   "])
def test_empty_result_raises_path_error(pattern: str) -> None:
    """Пустой путь после подстановки — PathError, а не запись в корень --dir."""
    with pytest.raises(PathError):
        FileNamer().format_filename(track_info(genre=None), pattern, ".mp3")


def test_slash_inside_value_does_not_create_subdir() -> None:
    """'A / B' в названии не должен плодить лишний каталог (naming._clean_value)."""
    rendered = FileNamer().format_filename(
        track_info(title="Ирано-иракская война / Уроки истории"), "{artists}/{title}", ".mp3"
    )
    assert_same_rel_path(rendered, "The Smiths/Ирано-иракская война _ Уроки истории.mp3")


def test_backslash_inside_value_is_neutralized() -> None:
    rendered = FileNamer().format_filename(track_info(title="a\\b"), "{title}", ".mp3")
    assert rendered == "a_b.mp3"


def test_dotdot_is_stripped_from_components() -> None:
    """'..' вырезается из компонента: обход каталога невозможен (naming.py:119)."""
    rendered = FileNamer().format_filename(track_info(title="../.."), "{artists}/{title}", ".mp3")
    assert_same_rel_path(rendered, "The Smiths/_.mp3")
    assert ".." not in Path(rendered).parts


def test_control_characters_are_removed() -> None:
    rendered = FileNamer().format_filename(track_info(title="a\x00b\x1fc"), "{title}", ".mp3")
    assert rendered == "abc.mp3"


def test_pattern_with_backslash_separator_is_normalized() -> None:
    rendered = FileNamer().format_filename(track_info(), "{artists}\\\\{title}", ".mp3")
    assert_same_rel_path(rendered, "The Smiths/Sapphire.mp3")


# --------------------------------------------------------------------------- #
#  FileNamer: --unsafe-path
# --------------------------------------------------------------------------- #


def test_unsafe_mode_keeps_special_chars() -> None:
    namer = FileNamer(unsafe_path=True)
    info = track_info(title="Rock 'n' Roll (2020) #1 & Co.", artists=["A", "B"])
    rendered = namer.format_filename(info, "{artists}/{title}", ".flac")
    assert_same_rel_path(rendered, "A, B/Rock 'n' Roll (2020) #1 & Co.flac")


def test_unsafe_mode_still_blocks_traversal() -> None:
    namer = FileNamer(unsafe_path=True)
    rendered = namer.format_filename(track_info(title="../../secret"), "{artists}/{title}", ".mp3")
    assert_same_rel_path(rendered, "The Smiths/__secret.mp3")
    assert ".." not in Path(rendered).parts


def test_unsafe_mode_replaces_physical_slashes_and_windows_chars() -> None:
    namer = FileNamer(unsafe_path=True)
    info = track_info(title="a\\b", artists=["x"])
    assert_same_rel_path(namer.format_filename(info, "{artists}/{title}", ".mp3"), "x/a_b.mp3")
    info2 = track_info(title="a<b>c|d?e")
    assert namer.format_filename(info2, "{title}", ".mp3") == "a_b_c_d_e.mp3"


def test_unsafe_mode_trailing_dot_is_stripped() -> None:
    namer = FileNamer(unsafe_path=True)
    assert namer.format_filename(track_info(title="name."), "{title}", ".mp3") == "name.mp3"


def test_unsafe_mode_empty_component_becomes_unnamed() -> None:
    namer = FileNamer(unsafe_path=True)
    assert namer.format_filename(track_info(title="..."), "{title}", ".mp3") == "unnamed.mp3"


def test_safe_and_unsafe_differ_on_unicode_and_symbols() -> None:
    """Безопасный режим прогоняет имя через NFKC, небезопасный — нет."""
    info = track_info(title="A & B (2020)")
    safe = FileNamer(unsafe_path=False).format_filename(info, "{title}", ".mp3")
    unsafe = FileNamer(unsafe_path=True).format_filename(info, "{title}", ".mp3")
    assert safe == unsafe == "A & B (2020).mp3"

    info2 = track_info(title="Песня №5")
    assert FileNamer(unsafe_path=False).format_filename(info2, "{title}", ".mp3") == "Песня No5.mp3"
    assert FileNamer(unsafe_path=True).format_filename(info2, "{title}", ".mp3") == "Песня №5.mp3"


# --------------------------------------------------------------------------- #
#  Валидация шаблонов --path
# --------------------------------------------------------------------------- #


def test_placeholders_lists_match_config() -> None:
    """naming.PLACEHOLDERS и config.PATH_PLACEHOLDERS не должны разъезжаться."""
    from ymd.config import PATH_PLACEHOLDERS

    assert set(PLACEHOLDERS) == set(PATH_PLACEHOLDERS)


def test_placeholder_substitution_is_single_pass() -> None:
    """РЕГРЕССИЯ на §2.5: подстановка однопроходная — '{album}' в названии трека
    не подставляется повторно вместо значения альбома.
    """
    namer = FileNamer()
    info = track_info(title="{album}", album="Real Album")
    assert namer.format_filename(info, "{album} - {title}", ".mp3") == "Real Album - {album}.mp3"

    info2 = track_info(title="{artists} ft {id}", artists=["Someone"], id=42)
    assert namer.format_filename(info2, "{title}", ".mp3") == "{artists} ft {id}.mp3"


def test_unknown_placeholder_stays_literal_current_behavior() -> None:
    """РЕГРЕССИЯ на §3.x: неизвестный плейсхолдер не ошибка, а текст в имени файла.

    Формат спецификатор '{track_number:02}' не поддерживается (есть только
    {track_number_padded}), sanitize_filename заменяет ':' на '_' — и в каталоге
    появляется файл '{track_number_02} - Title.mp3'. PATH_PLACEHOLDERS объявлен в
    config.py, но нигде не используется для проверки --path.
    """
    namer = FileNamer()
    result = namer.format_filename(
        track_info(title="Title", track_number=1), "{track_number:02} - {title}", ".mp3"
    )
    assert result == "{track_number_02} - Title.mp3"


def test_typo_placeholder_is_not_reported() -> None:
    """Опечатка в плейсхолдере молча остаётся в имени (валидации нет)."""
    namer = FileNamer()
    assert (
        namer.format_filename(track_info(title="T"), "{tile} - {title}", ".mp3") == "{tile} - T.mp3"
    )
