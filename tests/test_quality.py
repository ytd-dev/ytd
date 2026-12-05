"""
Тесты модели качества (ymd/core/quality.py): матрица -q 0/1/2/192/256/320,
--force-mp3, --compatibility-level, селектор потоков.

Сеть не используется: client.tracks_file_info подменяется заглушкой.
"""

import logging

import pytest
import yandex_music.exceptions
from factories import FakeClient, make_file_info, make_track

from ymd.core.quality import (
    ConversionPlan,
    DownloadQuality,
    _get_target_bitrate,
    decide_quality,
    describe_available,
    mode_description,
    request_codecs,
    select_download_info,
)
from ymd.exceptions import QualityError

# --------------------------------------------------------------------------- #
#  DownloadQuality
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("value", [0, 1, 2, 192, 256, 320])
def test_download_quality_accepts_valid_values(value: int) -> None:
    assert DownloadQuality(value).value == value


@pytest.mark.parametrize("value", [3, 4, 64, 128, 321, -1, "0", 2.0, None, True])
def test_download_quality_rejects_invalid_values(value: object) -> None:
    with pytest.raises(QualityError):
        DownloadQuality(value)  # type: ignore[arg-type]


def test_download_quality_equality_and_repr() -> None:
    assert DownloadQuality(192) == DownloadQuality(192)
    assert DownloadQuality(192) != DownloadQuality(256)
    assert repr(DownloadQuality(2)) == "DownloadQuality(2)"
    assert len({DownloadQuality(0), DownloadQuality(0), DownloadQuality(1)}) == 2


@pytest.mark.parametrize(
    ("value", "is_aac", "is_max", "is_mp3_bitrate", "aac_bitrate"),
    [
        (0, True, False, False, 64),
        (1, True, False, False, 192),
        (2, False, True, False, 192),
        (192, False, False, True, 192),
        (256, False, False, True, 192),
        (320, False, False, True, 192),
    ],
)
def test_quality_flags(
    value: int, is_aac: bool, is_max: bool, is_mp3_bitrate: bool, aac_bitrate: int
) -> None:
    q = DownloadQuality(value)
    assert q.is_aac is is_aac
    assert q.is_max is is_max
    assert q.is_mp3_bitrate is is_mp3_bitrate
    assert q.aac_bitrate == aac_bitrate


@pytest.mark.parametrize(
    ("value", "compat", "expected"),
    [
        (0, 0, "lq"),
        (1, 0, "nq"),
        (0, 1, "lq"),  # AAC-режимы не зависят от compatibility level
        (1, 1, "nq"),
        (2, 0, "lossless"),  # lossless опрашивается в режимах 2/192/256/320
        (192, 0, "lossless"),
        (256, 0, "lossless"),
        (320, 0, "lossless"),
        (2, 1, "hq"),  # --compatibility-level 1 lossless не просит
        (320, 1, "hq"),
    ],
)
def test_api_quality(value: int, compat: int, expected: str) -> None:
    assert DownloadQuality(value).api_quality(compat) == expected


@pytest.mark.parametrize("value", [0, 1])
def test_request_codecs_aac_never_requests_flac(value: int) -> None:
    codecs = request_codecs(DownloadQuality(value))
    assert "flac" not in codecs and "flac-mp4" not in codecs
    assert codecs[0] == "aac"


@pytest.mark.parametrize("value", [2, 192, 256, 320])
def test_request_codecs_lossy_bitrates_request_flac(value: int) -> None:
    codecs = request_codecs(DownloadQuality(value))
    assert codecs[:2] == ["flac", "flac-mp4"]
    assert "mp3" in codecs


@pytest.mark.parametrize("value", [2, 192, 256, 320])
def test_request_codecs_compatibility_level_1_drops_flac(value: int) -> None:
    codecs = request_codecs(DownloadQuality(value), compatibility_level=1)
    assert "flac" not in codecs and "flac-mp4" not in codecs
    assert "mp3" in codecs


# --------------------------------------------------------------------------- #
#  _get_target_bitrate
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("requested", "available", "expected"),
    [
        (None, None, 256),  # API молчит, битрейт не запрошен → стандартный
        (320, None, 320),
        (192, None, 192),
        (2, None, 256),  # quality 2 — не битрейт, берём default
        (None, 320, 320),  # «максимум» = ровно источник
        (None, 300, 256),  # округление вниз до стандартного списка
        (320, 300, 256),  # апскейла нет
        (192, 128, 128),  # ниже источника не поднимаем
        (192, 100, 100),  # источник вне сетки → битрейт источника, без апскейла
        (None, 64, 64),  # AAC/MP3 64 кбит/с не разгоняем до 128
        (320, 64, 64),
        (2, 64, 64),
        (None, 0, 256),  # 0 = «битрейт не сообщается» (lossless) → стандартный
        (320, 0, 320),
        (256, 256, 256),
    ],
)
def test_get_target_bitrate(requested: int | None, available: int | None, expected: int) -> None:
    assert _get_target_bitrate(requested, available) == expected


# --------------------------------------------------------------------------- #
#  decide_quality: матрица решений
# --------------------------------------------------------------------------- #

# fmt: off
MATRIX = [
    # quality, codec, bitrate, force_mp3, compat, ext, convert, target_bitrate, remux, target_codec
    (0, 'aac',       64,  False, 0, '.m4a', False, None, False, 'aac'),
    (0, 'aac',       64,  True,  0, '.mp3', True,  64,   False, 'mp3'),
    (1, 'aac',      192,  False, 0, '.m4a', False, None, False, 'aac'),
    (1, 'aac',      192,  True,  0, '.mp3', True,  192,  False, 'mp3'),
    (0, 'he-aac',   64,   False, 0, '.m4a', False, None, False, 'aac'),
    (0, 'mp3',      128,  False, 0, '.mp3', False, None, False, 'mp3'),
    (0, 'mp3',      64,   True,  0, '.mp3', False, None, False, 'mp3'),
    (0, 'mp3',      128,  True,  0, '.mp3', True,  64,   False, 'mp3'),
    (2, 'flac',     0,    False, 0, '.flac', False, None, False, 'flac'),
    (2, 'flac-mp4', 0,    False, 0, '.flac', True,  None, True,  'flac'),
    (2, 'aac',      256,  False, 0, '.mp3', True,  256,  False, 'mp3'),
    (2, 'aac',      None, False, 0, '.mp3', True,  256,  False, 'mp3'),
    (2, 'mp3',      320,  False, 0, '.mp3', False, 320,  False, 'mp3'),
    (2, 'mp3',      100,  False, 0, '.mp3', False, 100,  False, 'mp3'),
    (192, 'flac',   0,    False, 0, '.mp3', True,  192,  False, 'mp3'),
    (256, 'flac',   0,    False, 0, '.mp3', True,  256,  False, 'mp3'),
    (320, 'flac-mp4', 0,  False, 0, '.mp3', True,  320,  False, 'mp3'),
    (192, 'aac',    256,  False, 0, '.mp3', True,  192,  False, 'mp3'),
    (320, 'aac',    256,  False, 0, '.mp3', True,  256,  False, 'mp3'),
    (320, 'mp3',    256,  False, 0, '.mp3', False, 256,  False, 'mp3'),
    (256, 'mp3',    320,  False, 0, '.mp3', True,  256,  False, 'mp3'),
    (192, 'mp3',    128,  False, 0, '.mp3', False, 128,  False, 'mp3'),
    (192, 'mp3',    128,  False, 1, '.mp3', False, 128,  False, 'mp3'),
    (2, 'flac',     0,    False, 1, '.mp3', True,  256,  False, 'mp3'),
    (320, 'flac',   0,    False, 1, '.mp3', True,  320,  False, 'mp3'),
]
# fmt: on


@pytest.mark.parametrize(
    (
        "quality",
        "codec",
        "bitrate",
        "force_mp3",
        "compat",
        "ext",
        "convert",
        "bitrate_out",
        "remux",
        "target_codec",
    ),
    MATRIX,
)
def test_decide_quality_matrix(
    quality: int,
    codec: str,
    bitrate: int | None,
    force_mp3: bool,
    compat: int,
    ext: str,
    convert: bool,
    bitrate_out: int | None,
    remux: bool,
    target_codec: str,
) -> None:
    plan = decide_quality(
        DownloadQuality(quality), codec, bitrate, force_mp3=force_mp3, compatibility_level=compat
    )
    assert plan.output_extension == ext
    assert plan.should_convert is convert
    assert plan.target_bitrate == bitrate_out
    assert plan.remux_only is remux
    assert plan.target_codec == target_codec
    assert plan.reason


def test_decide_quality_aac_missing_keeps_native_extension() -> None:
    """У трека нет AAC: API отдал MP3 — сохраняем .mp3, а не пихаем MP3 в .m4a."""
    plan = decide_quality(DownloadQuality(0), "mp3", 128)
    assert plan.output_extension == ".mp3"
    assert plan.should_convert is False
    assert "AAC недоступен" in plan.reason


def test_decide_quality_unknown_codec_falls_back_to_native_extension() -> None:
    """Неизвестный кодек — не AAC, поэтому файл сохраняется с «нативным» .dat."""
    plan = decide_quality(DownloadQuality(0), "mystery", 64)
    assert plan.output_extension == ".dat"
    assert plan.source_container == "?"
    assert plan.source_codec == "MYSTERY"
    assert "AAC недоступен" in plan.reason


def test_decide_quality_compatibility_level_1_with_zero_bitrate() -> None:
    """
    --compatibility-level 1 + FLAC с bitrate=0: битрейт 0 значит «неизвестен».

    У lossless-потоков Яндекс всегда отдаёт bitrate=0, поэтому ноль не может быть
    «источником 0 кбит/с»: прежний код округлял его до минимальных 128 и резал
    качество. Теперь 0 и None дают одинаковый стандартный 256 (или запрошенный).
    """
    zero = decide_quality(DownloadQuality(2), "flac", 0, compatibility_level=1)
    assert zero.target_bitrate == 256
    none_bitrate = decide_quality(DownloadQuality(2), "flac", None, compatibility_level=1)
    assert none_bitrate.target_bitrate == 256
    requested = decide_quality(DownloadQuality(192), "flac", 0, compatibility_level=1)
    assert requested.target_bitrate == 192


def test_decide_quality_flac_source_flags() -> None:
    plan = decide_quality(DownloadQuality(2), "flac", 0)
    assert plan.is_flac_source is True
    assert plan.is_lossless_output is True
    assert plan.source_description() == "lossless FLAC (источник)"
    assert plan.save_action() == "Будет сохранен с расширением"


def test_decide_quality_flac_to_mp3_labels() -> None:
    plan = decide_quality(DownloadQuality(192), "flac", 0)
    assert plan.is_flac_source is True
    assert plan.is_lossless_output is False
    assert plan.save_action() == "Будет сконвертирован"
    assert plan.ffmpeg_action() == "FLAC -> MP3 192kbps CBR"
    assert plan.output_label() == "MP3 192kbps"


def test_decide_quality_remux_labels() -> None:
    plan = decide_quality(DownloadQuality(2), "flac-mp4", 0)
    assert plan.remux_only is True
    assert plan.ffmpeg_action() == "FLAC в .flac без перекодирования"
    assert plan.output_label() == "FLAC"


def test_decide_quality_lossy_source_description() -> None:
    plan = decide_quality(DownloadQuality(1), "aac", 192)
    assert plan.source_description() == "контейнер=MP4 кодек=AAC заявленный битрейт=192"
    plan = decide_quality(DownloadQuality(1), "aac", None)
    assert "заявленный битрейт=не указан" in plan.source_description()


def test_decide_quality_compatibility_level_1_ignores_flac(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """--compatibility-level 1: даже если API прислал FLAC, lossless игнорируется."""
    with caplog.at_level(logging.WARNING, logger="ymd.core.quality"):
        plan = decide_quality(DownloadQuality(2), "flac", 0, compatibility_level=1)
    assert plan.output_extension == ".mp3"
    assert plan.is_lossless_output is False
    assert "API вернул FLAC" in caplog.text


def test_decide_quality_mp3_downscale_reason() -> None:
    plan = decide_quality(DownloadQuality(256), "mp3", 320)
    assert "битрейт понижен до доступного" in plan.reason


def test_decide_quality_mp3_native_reason() -> None:
    plan = decide_quality(DownloadQuality(320), "mp3", 256)
    assert plan.reason == "MP3 256kbps из источника — сохраняем как есть"


# --------------------------------------------------------------------------- #
#  mode_description — строка режима в шапке консоли
# --------------------------------------------------------------------------- #


def test_mode_description_aac() -> None:
    assert mode_description(0) == "-q 0 → AAC 64kbps, .m4a без конвертации"
    assert mode_description(1) == "-q 1 → AAC 192kbps, .m4a без конвертации"


def test_mode_description_force_mp3_only_for_aac_modes() -> None:
    assert mode_description(0, force_mp3=True) == "-q 0 → MP3 64kbps CBR (--force-mp3)"
    assert mode_description(1, force_mp3=True) == "-q 1 → MP3 192kbps CBR (--force-mp3)"
    # для 2/192/256/320 флаг не влияет на описание
    assert "--force-mp3" not in mode_description(320, force_mp3=True)


def test_mode_description_mp3_bitrates() -> None:
    assert mode_description(320) == (
        "-q 320 → MP3 320kbps CBR (FLAC проверяется; без FLAC — не выше источника)"
    )
    assert mode_description(192, compatibility_level=1) == (
        "-q 192 → MP3 192kbps CBR, но не выше источника "
        "(--compatibility-level 1: FLAC не запрашивается)"
    )


def test_mode_description_max() -> None:
    assert (
        mode_description(2) == "-q 2 → FLAC → .flac (ремукс); без FLAC → .mp3 с битрейтом источника"
    )
    assert mode_description(2, compatibility_level=1) == (
        "-q 2 → максимум из MP3/AAC источника в .mp3 "
        "(битрейт не выше источника; --compatibility-level 1: FLAC не запрашивается)"
    )


def test_mode_description_accepts_download_quality() -> None:
    assert mode_description(DownloadQuality(256)) == mode_description(256)


def test_mode_description_rejects_bad_value() -> None:
    with pytest.raises(QualityError):
        mode_description(7)


# --------------------------------------------------------------------------- #
#  describe_available
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("codec", "bitrate", "expected"),
    [
        ("flac", 0, "FLAC"),
        ("flac-mp4", 0, "FLAC"),
        ("aac", 256, "AAC 256kbps"),
        ("mp3", 320, "MP3 320kbps"),
        ("mp3", None, "MP3"),
        ("", None, "?"),
    ],
)
def test_describe_available(codec: str, bitrate: int | None, expected: str) -> None:
    assert describe_available(codec, bitrate) == expected


# --------------------------------------------------------------------------- #
#  select_download_info — селектор потоков
# --------------------------------------------------------------------------- #


def test_select_download_info_requests_lossless_for_192(fake_client: FakeClient) -> None:
    fake_client.responses["tracks_file_info"] = make_file_info("flac", 0, quality="lossless")
    track = make_track()

    result = select_download_info(fake_client, track, DownloadQuality(192))

    assert result is not None
    download_info, plan = result
    assert download_info.codec == "flac"
    assert plan.output_extension == ".mp3"
    assert plan.target_bitrate == 192
    kwargs = fake_client.kwargs_of("tracks_file_info")
    assert kwargs["quality"] == "lossless"
    assert kwargs["transport"] == "raw"
    assert kwargs["codecs"][:2] == ["flac", "flac-mp4"]
    assert fake_client.args_of("tracks_file_info")[0] == track.id


def test_select_download_info_aac_mode_requests_lq(fake_client: FakeClient) -> None:
    fake_client.responses["tracks_file_info"] = make_file_info("aac", 64, quality="lq")

    result = select_download_info(fake_client, make_track(), DownloadQuality(0))

    assert result is not None
    _, plan = result
    assert plan.output_extension == ".m4a"
    assert fake_client.kwargs_of("tracks_file_info")["quality"] == "lq"


def test_select_download_info_compatibility_level_1_uses_hq(fake_client: FakeClient) -> None:
    fake_client.responses["tracks_file_info"] = make_file_info("mp3", 320, quality="hq")

    result = select_download_info(
        fake_client, make_track(), DownloadQuality(320), compatibility_level=1
    )

    assert result is not None
    kwargs = fake_client.kwargs_of("tracks_file_info")
    assert kwargs["quality"] == "hq"
    assert "flac" not in kwargs["codecs"]


def test_select_download_info_bitrate_zero_means_lossless(fake_client: FakeClient) -> None:
    fake_client.responses["tracks_file_info"] = make_file_info("flac", 0)

    _, plan = select_download_info(fake_client, make_track(), DownloadQuality(2))  # type: ignore[misc]

    assert plan.source_bitrate is None
    assert plan.output_extension == ".flac"


def test_select_download_info_returns_none_without_file(fake_client: FakeClient) -> None:
    fake_client.responses["tracks_file_info"] = None
    assert select_download_info(fake_client, make_track(), DownloadQuality(0)) is None

    fake_client.responses["tracks_file_info"] = make_file_info("mp3", 320)
    fake_client.responses["tracks_file_info"].download_info = None
    assert select_download_info(fake_client, make_track(), DownloadQuality(0)) is None


def test_select_download_info_network_error_propagates(fake_client: FakeClient) -> None:
    """
    Сетевой сбой — не «трека нет»: NetworkError/TimedOutError пробрасываются,
    иначе трек попадал в unavailable и прогон завершился бы с кодом 0.
    """
    fake_client.responses["tracks_file_info"] = yandex_music.exceptions.NetworkError("boom")
    with pytest.raises(yandex_music.exceptions.NetworkError):
        select_download_info(fake_client, make_track(), DownloadQuality(2))

    fake_client.responses["tracks_file_info"] = yandex_music.exceptions.TimedOutError()
    with pytest.raises(yandex_music.exceptions.TimedOutError):
        select_download_info(fake_client, make_track(), DownloadQuality(2))


def test_select_download_info_auth_error_propagates(fake_client: FakeClient) -> None:
    fake_client.responses["tracks_file_info"] = yandex_music.exceptions.UnauthorizedError("401")
    with pytest.raises(yandex_music.exceptions.UnauthorizedError):
        select_download_info(fake_client, make_track(), DownloadQuality(2))


@pytest.mark.parametrize(
    "error",
    [yandex_music.exceptions.NotFoundError("404"), yandex_music.exceptions.BadRequestError("400")],
)
def test_select_download_info_api_answered_no_file(
    fake_client: FakeClient, error: Exception
) -> None:
    """404/400 — ответ API: у трека действительно нет файла → None (недоступен)."""
    fake_client.responses["tracks_file_info"] = error
    assert select_download_info(fake_client, make_track(), DownloadQuality(2)) is None


def test_conversion_plan_defaults_are_lossy_m4a() -> None:
    plan = ConversionPlan()
    assert plan.output_extension == ".m4a"
    assert plan.should_convert is False
    assert plan.is_lossless_output is False
    assert plan.output_label() == "AAC"
    assert plan.ffmpeg_action() == "? -> M4A"
