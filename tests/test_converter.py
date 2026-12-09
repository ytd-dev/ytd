"""
Тесты конвертера (ymd/core/converter.py).

ffmpeg не запускается: subprocess.run подменяется записывающей заглушкой,
которая «создаёт» целевой файл. Проверяются аргументы ffmpeg, атомарность
(негативный сценарий не оставляет мусора) и защита чужих файлов без --overwrite.
"""

import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from factories import fake_ffmpeg_binary

from ymd.core.converter import AudioConverter, ffmpeg_missing_message
from ymd.core.quality import ConversionPlan
from ymd.exceptions import ConversionError

# --------------------------------------------------------------------------- #
#  Заглушка ffmpeg
# --------------------------------------------------------------------------- #


class FakeFFmpeg:
    """
    Заменяет subprocess.run: пишет целевой файл и возвращает заданный код возврата.

    Атрибуты после вызова: args/kwargs вызова, вызывался ли процесс.
    """

    def __init__(
        self,
        *,
        returncode: int = 0,
        create_target: bool = True,
        target_size: int = 1024,
        stderr: bytes = b"ffmpeg error",
        raises: BaseException | None = None,
    ) -> None:
        self.returncode = returncode
        self.create_target = create_target
        self.target_size = target_size
        self.stderr = stderr
        self.raises = raises
        self.calls: list[list[str]] = []
        self.kwargs: list[dict[str, Any]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> Any:
        self.calls.append(list(args))
        self.kwargs.append(kwargs)
        if self.raises is not None:
            raise self.raises
        target = Path(args[-1])
        # '-n' запрещает ffmpeg перезаписывать существующий файл
        writes = self.create_target and not ("-n" in args and target.exists())
        if writes:
            target.write_bytes(b"x" * self.target_size)
        return subprocess.CompletedProcess(args, self.returncode, stdout=b"", stderr=self.stderr)

    @property
    def called(self) -> bool:
        return bool(self.calls)

    @property
    def last_args(self) -> list[str]:
        return self.calls[-1]

    def flags(self) -> set[str]:
        return set(self.last_args)


@pytest.fixture
def ffmpeg(monkeypatch: pytest.MonkeyPatch) -> FakeFFmpeg:
    """Подмена subprocess.run (по умолчанию конвертация успешна)."""
    fake = FakeFFmpeg()
    monkeypatch.setattr("subprocess.run", fake)
    return fake


def plan_transcode(bitrate: int | None = 320, **overrides: Any) -> ConversionPlan:
    return ConversionPlan(
        should_convert=True,
        output_extension=".mp3",
        target_codec="mp3",
        target_bitrate=bitrate,
        remux_only=False,
        source_container="mp4",
        source_codec="aac",
        source_bitrate=128,
        reason="транскод в MP3",
        **overrides,
    )


def plan_remux(**overrides: Any) -> ConversionPlan:
    return ConversionPlan(
        should_convert=True,
        output_extension=".flac",
        target_codec="flac",
        target_bitrate=None,
        remux_only=True,
        source_container="mp4",
        source_codec="flac",
        reason="ремукс FLAC",
        **overrides,
    )


def plan_native(ext: str = ".m4a") -> ConversionPlan:
    return ConversionPlan(should_convert=False, output_extension=ext, target_codec="aac")


@pytest.fixture
def converter(tmp_path: Path) -> AudioConverter:
    """
    Конвертер с заведомо известным путём к ffmpeg.

    '/usr/bin/ffmpeg' существует только на POSIX, а _resolve_binary требует,
    чтобы явный путь указывал на реально существующий файл, — создаём пустышку
    в tmp_path (сам процесс мокается FakeFFmpeg; chmod на Windows — no-op).
    """
    binary = tmp_path / "ffmpeg"
    binary.write_bytes(b"")
    binary.chmod(0o755)
    return AudioConverter(ffmpeg_path=str(binary))


# --------------------------------------------------------------------------- #
#  Поиск ffmpeg
# --------------------------------------------------------------------------- #


def test_explicit_ffmpeg_path(tmp_path: Path) -> None:
    """Явный путь принимается, только если это исполняемый файл."""
    binary = tmp_path / "ffmpeg"
    binary.write_bytes(b"#!/bin/sh\n")
    binary.chmod(0o755)

    conv = AudioConverter(ffmpeg_path=str(binary))
    assert conv.ffmpeg_path == str(binary)
    assert conv.ffmpeg_available()


def test_explicit_ffmpeg_path_missing_is_not_used(tmp_path: Path) -> None:
    """Несуществующий путь не запускается как процесс: ffmpeg считается недоступным."""
    conv = AudioConverter(ffmpeg_path=str(tmp_path / "opt" / "ffmpeg"))
    assert conv.ffmpeg_path is None
    assert not conv.ffmpeg_available()


def test_explicit_ffmpeg_path_directory_is_not_used(tmp_path: Path) -> None:
    """Каталог вместо бинарника — тоже «ffmpeg не найден», а не OSError при запуске."""
    conv = AudioConverter(ffmpeg_path=str(tmp_path))
    assert conv.ffmpeg_path is None


def test_ffmpeg_path_falls_back_to_which(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "shutil.which", lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None
    )
    conv = AudioConverter()
    assert conv.ffmpeg_path == "/usr/bin/ffmpeg"
    assert conv.ffmpeg_available()


def test_ffmpeg_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda _name: None)
    conv = AudioConverter()
    assert conv.ffmpeg_path is None
    assert not conv.ffmpeg_available()
    with pytest.raises(ConversionError) as exc:
        conv.ensure_ffmpeg()
    assert "ffmpeg не найден" in str(exc.value)


def test_ensure_ffmpeg_ok(tmp_path: Path) -> None:
    AudioConverter(ffmpeg_path=fake_ffmpeg_binary(tmp_path)).ensure_ffmpeg()


# --------------------------------------------------------------------------- #
#  Конвертация не нужна — только переименование
# --------------------------------------------------------------------------- #


def test_native_rename(tmp_path: Path, converter: AudioConverter, ffmpeg: FakeFFmpeg) -> None:
    src = tmp_path / "track.m4a"
    src.write_bytes(b"native")

    result = converter.convert(src, plan_native(".flac"))

    assert result == tmp_path / "track.flac"
    assert result.read_bytes() == b"native"
    assert not src.exists()
    assert not ffmpeg.called  # ffmpeg не запускается


def test_native_same_extension_is_noop(
    tmp_path: Path, converter: AudioConverter, ffmpeg: FakeFFmpeg
) -> None:
    src = tmp_path / "track.m4a"
    src.write_bytes(b"native")

    assert converter.convert(src, plan_native(".m4a")) == src
    assert src.exists()
    assert not ffmpeg.called


def test_native_rename_respects_existing_file(tmp_path: Path, converter: AudioConverter) -> None:
    src = tmp_path / "track.m4a"
    src.write_bytes(b"new")
    (tmp_path / "track.flac").write_bytes(b"foreign")

    result = converter.convert(src, plan_native(".flac"))

    assert result == tmp_path / "track (1).flac"
    assert (tmp_path / "track.flac").read_bytes() == b"foreign"
    assert result.read_bytes() == b"new"


def test_native_rename_overwrite(tmp_path: Path, converter: AudioConverter) -> None:
    src = tmp_path / "track.m4a"
    src.write_bytes(b"new")
    target = tmp_path / "track.flac"
    target.write_bytes(b"foreign")

    result = converter.convert(src, plan_native(".flac"), overwrite=True)

    assert result == target
    assert target.read_bytes() == b"new"


def test_native_rename_error_propagates(
    tmp_path: Path, converter: AudioConverter, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr("shutil.move", boom)
    src = tmp_path / "track.m4a"
    src.write_bytes(b"native")

    # OSError не «протёк» наружу: downloader ловит ConversionError и помечает
    # ошибкой один трек, а весь запуск (в main.py ConversionError = выход с кодом).
    with pytest.raises(ConversionError) as exc:
        converter.convert(src, plan_native(".flac"))

    assert "disk gone" in str(exc.value)
    assert isinstance(exc.value.__cause__, OSError)
    assert src.read_bytes() == b"native"


# --------------------------------------------------------------------------- #
#  ffmpeg отсутствует
# --------------------------------------------------------------------------- #


def test_missing_ffmpeg_keeps_original(
    tmp_path: Path,
    ffmpeg: FakeFFmpeg,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("shutil.which", lambda _name: None)
    conv = AudioConverter()
    src = tmp_path / "track.m4a"
    src.write_bytes(b"native")

    assert conv.convert(src, plan_transcode()) == src
    assert src.exists()
    assert not ffmpeg.called

    out = capsys.readouterr().out
    assert "ffmpeg не найден" in out
    assert "транскод в MP3" in out


def test_missing_ffmpeg_warns_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("shutil.which", lambda _name: None)
    conv = AudioConverter()
    for name in ("a.m4a", "b.m4a"):
        src = tmp_path / name
        src.write_bytes(b"x")
        conv.convert(src, plan_transcode())

    out = capsys.readouterr().out
    assert out.count("ffmpeg не найден") == 1


# --------------------------------------------------------------------------- #
#  Аргументы ffmpeg
# --------------------------------------------------------------------------- #


def test_transcode_arguments(tmp_path: Path, converter: AudioConverter, ffmpeg: FakeFFmpeg) -> None:
    src = tmp_path / "track.m4a"
    src.write_bytes(b"aac")

    result = converter.convert(src, plan_transcode(320))

    assert result == tmp_path / "track.mp3"
    args = ffmpeg.last_args
    assert args[0] == str(converter.ffmpeg_path)
    assert args[1] == "-n"
    assert args[2:4] == ["-i", str(src)]
    assert "-vn" in args
    assert args[args.index("-c:a") : args.index("-c:a") + 2] == ["-c:a", "libmp3lame"]
    assert args[args.index("-b:a") : args.index("-b:a") + 2] == ["-b:a", "320k"]
    assert "-map_metadata" in args
    # ffmpeg пишет в соседний '.part' — готовый файл появляется одной
    # атомарной операцией (os.replace), без частичного target
    assert args[-1] == str(tmp_path / "track.mp3.part")
    # расширение '.part' ffmpeg не распознаёт, поэтому контейнер задан явно
    assert args[args.index("-f") : args.index("-f") + 2] == ["-f", "mp3"]
    assert args.index("-f") < len(args) - 1
    assert (tmp_path / "track.mp3").read_bytes() == b"x" * 1024
    assert not (tmp_path / "track.mp3.part").exists()
    assert not src.exists()  # успех — исходник удалён


def test_transcode_without_bitrate(
    tmp_path: Path, converter: AudioConverter, ffmpeg: FakeFFmpeg
) -> None:
    src = tmp_path / "track.m4a"
    src.write_bytes(b"aac")
    converter.convert(src, plan_transcode(None))
    assert "-b:a" not in ffmpeg.last_args


@pytest.mark.parametrize("bitrate", [128, 192, 256, 320])
def test_transcode_bitrate_is_exact(
    tmp_path: Path, converter: AudioConverter, ffmpeg: FakeFFmpeg, bitrate: int
) -> None:
    src = tmp_path / "t.m4a"
    src.write_bytes(b"aac")
    converter.convert(src, plan_transcode(bitrate))
    assert f"{bitrate}k" in ffmpeg.last_args


def test_remux_arguments(tmp_path: Path, converter: AudioConverter, ffmpeg: FakeFFmpeg) -> None:
    src = tmp_path / "track.mp4"
    src.write_bytes(b"flac-in-mp4")

    result = converter.convert(src, plan_remux())

    assert result == tmp_path / "track.flac"
    args = ffmpeg.last_args
    assert args[args.index("-map") : args.index("-map") + 4] == ["-map", "0:a:0", "-c:a", "copy"]
    assert "-b:a" not in args
    assert "libmp3lame" not in args
    assert args[args.index("-f") : args.index("-f") + 2] == ["-f", "flac"]
    assert not src.exists()


@pytest.mark.parametrize(
    ("extension", "muxer"),
    [(".mp3", "mp3"), (".flac", "flac"), (".m4a", "ipod"), (".mp4", "mp4")],
)
def test_output_format_is_explicit_for_part_file(
    tmp_path: Path,
    converter: AudioConverter,
    ffmpeg: FakeFFmpeg,
    extension: str,
    muxer: str,
) -> None:
    """'-f' обязателен: ffmpeg 8.x не угадывает контейнер по расширению '.part'."""
    src = tmp_path / "track.m4a"
    src.write_bytes(b"aac")

    converter.convert(src, replace(plan_transcode(192), output_extension=extension))

    args = ffmpeg.last_args
    assert args[-3:-1] == ["-f", muxer]
    assert args[-1].endswith(".part")


def test_overwrite_flag_controls_y_n(
    tmp_path: Path, converter: AudioConverter, ffmpeg: FakeFFmpeg
) -> None:
    src = tmp_path / "t.m4a"
    src.write_bytes(b"a")
    converter.convert(src, plan_transcode())
    assert ffmpeg.last_args[1] == "-n"

    src2 = tmp_path / "t2.m4a"
    src2.write_bytes(b"a")
    converter.convert(src2, plan_transcode(), overwrite=True)
    assert ffmpeg.last_args[1] == "-y"


def test_subprocess_options(tmp_path: Path, converter: AudioConverter, ffmpeg: FakeFFmpeg) -> None:
    src = tmp_path / "t.m4a"
    src.write_bytes(b"a")
    converter.convert(src, plan_transcode())
    kwargs = ffmpeg.kwargs[-1]
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.PIPE
    assert kwargs["timeout"] == 600


# --------------------------------------------------------------------------- #
#  Неуспешная конвертация
# --------------------------------------------------------------------------- #


def test_ffmpeg_nonzero_exit_keeps_original(
    tmp_path: Path,
    converter: AudioConverter,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("subprocess.run", FakeFFmpeg(returncode=1, stderr=b"bad codec"))
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")

    assert converter.convert(src, plan_transcode()) == src
    assert src.read_bytes() == b"native"
    assert not (tmp_path / "t.mp3").exists()  # мусор удалён
    assert "Конвертация не удалась" in capsys.readouterr().out


def test_ffmpeg_zero_exit_without_output(
    tmp_path: Path, converter: AudioConverter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """exit code 0 без созданного файла успехом не считается."""
    monkeypatch.setattr("subprocess.run", FakeFFmpeg(returncode=0, create_target=False))
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")

    assert converter.convert(src, plan_transcode()) == src
    assert src.exists()


def test_ffmpeg_zero_exit_empty_output(
    tmp_path: Path, converter: AudioConverter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("subprocess.run", FakeFFmpeg(returncode=0, target_size=0))
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")

    assert converter.convert(src, plan_transcode()) == src
    assert src.exists()
    assert not (tmp_path / "t.mp3").exists()


def test_ffmpeg_timeout(
    tmp_path: Path, converter: AudioConverter, monkeypatch: pytest.MonkeyPatch
) -> None:
    def timeout(cmd: list[str], **_k: Any) -> Any:
        Path(cmd[-1]).write_bytes(b"partial")  # частично записанный файл
        raise subprocess.TimeoutExpired(cmd, 600)

    monkeypatch.setattr("subprocess.run", timeout)
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")

    assert converter.convert(src, plan_transcode()) == src
    assert src.exists()
    assert not (tmp_path / "t.mp3").exists()


def test_ffmpeg_spawn_error(
    tmp_path: Path, converter: AudioConverter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("subprocess.run", FakeFFmpeg(raises=OSError("no such file")))
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")

    assert converter.convert(src, plan_transcode()) == src
    assert src.exists()
    assert not (tmp_path / "t.mp3").exists()


# --------------------------------------------------------------------------- #
#  Защита существующего файла
# --------------------------------------------------------------------------- #


def test_existing_target_is_not_overwritten(
    tmp_path: Path,
    converter: AudioConverter,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    ffmpeg с '-n' на существующем файле может вернуть 0 и ничего не писать.
    Успехом это не считается: исходник обязан остаться.
    """
    monkeypatch.setattr("subprocess.run", FakeFFmpeg(returncode=0))
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")
    target = tmp_path / "t.mp3"
    target.write_bytes(b"foreign")

    assert converter.convert(src, plan_transcode()) == src
    assert src.exists(), "исходник удалён зря"
    assert target.read_bytes() == b"foreign"
    assert "Файл уже существует" in capsys.readouterr().out


def test_existing_target_with_overwrite_succeeds(
    tmp_path: Path, converter: AudioConverter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("subprocess.run", FakeFFmpeg(returncode=0))
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")
    target = tmp_path / "t.mp3"
    target.write_bytes(b"foreign")

    assert converter.convert(src, plan_transcode(), overwrite=True) == target
    assert not src.exists()
    assert target.read_bytes() == b"x" * 1024


def test_existing_target_failure_is_not_cleaned(
    tmp_path: Path, converter: AudioConverter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """При неудаче чужой существующий файл не удаляется."""
    monkeypatch.setattr("subprocess.run", FakeFFmpeg(returncode=1))
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")
    target = tmp_path / "t.mp3"
    target.write_bytes(b"foreign")

    assert converter.convert(src, plan_transcode()) == src
    assert target.read_bytes() == b"foreign"


def test_cleanup_partial_swallows_errors(
    tmp_path: Path, converter: AudioConverter, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "t.mp3"
    target.write_bytes(b"x")

    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("busy")

    monkeypatch.setattr(Path, "unlink", boom)
    monkeypatch.setattr("subprocess.run", FakeFFmpeg(returncode=1))
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")

    assert converter.convert(src, plan_transcode()) == src  # без исключения


def test_source_unlink_error_is_ignored(
    tmp_path: Path, converter: AudioConverter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Не удалось удалить исходник — конвертация всё равно успешна."""
    monkeypatch.setattr("subprocess.run", FakeFFmpeg(returncode=0))
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")

    real_unlink = Path.unlink

    def only_source(self: Path, *a: Any, **k: Any) -> None:
        if self == src:
            raise OSError("busy")
        real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", only_source)

    assert converter.convert(src, plan_transcode()) == tmp_path / "t.mp3"


# --------------------------------------------------------------------------- #
#  Атомарность и Ctrl+C (§1.3)
# --------------------------------------------------------------------------- #


def test_keyboard_interrupt_during_ffmpeg_leaves_nothing(
    tmp_path: Path,
    converter: AudioConverter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ctrl+C внутри ffmpeg: ни '.part', ни частичного target; исходник цел."""

    def interrupted(cmd: list[str], **_k: Any) -> Any:
        Path(cmd[-1]).write_bytes(b"half-written")
        raise KeyboardInterrupt

    monkeypatch.setattr("subprocess.run", interrupted)
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")

    with pytest.raises(KeyboardInterrupt):
        converter.convert(src, plan_transcode())

    assert list(tmp_path.glob("*.part")) == []
    assert not (tmp_path / "t.mp3").exists()
    assert src.read_bytes() == b"native"


def test_stale_part_file_does_not_block_conversion(
    tmp_path: Path, converter: AudioConverter, ffmpeg: FakeFFmpeg
) -> None:
    """'.part' от прошлого убитого запуска удаляется до вызова ffmpeg (иначе '-n' молча отказывает)."""
    (tmp_path / "t.mp3.part").write_bytes(b"stale")
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")

    assert converter.convert(src, plan_transcode()) == tmp_path / "t.mp3"
    assert ffmpeg.called
    assert (tmp_path / "t.mp3").read_bytes() == b"x" * 1024
    assert not (tmp_path / "t.mp3.part").exists()


def test_target_absent_while_ffmpeg_runs(
    tmp_path: Path, converter: AudioConverter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Во время работы ffmpeg целевого файла нет вовсе — он появляется в конце."""
    seen: list[bool] = []

    class ProbeFFmpeg(FakeFFmpeg):
        def __call__(self, args: list[str], **kwargs: Any) -> Any:
            seen.append((tmp_path / "t.mp3").exists())
            return super().__call__(args, **kwargs)

    monkeypatch.setattr("subprocess.run", ProbeFFmpeg())
    src = tmp_path / "t.m4a"
    src.write_bytes(b"native")

    assert converter.convert(src, plan_transcode()) == tmp_path / "t.mp3"
    assert seen == [False]


# --------------------------------------------------------------------------- #
#  Конвертация «на месте»: MP3 320 -> MP3 192 (target == input)
# --------------------------------------------------------------------------- #


def plan_in_place(bitrate: int = 192) -> ConversionPlan:
    """План транскода MP3 в MP3: целевое расширение совпадает с исходным."""
    return ConversionPlan(
        should_convert=True,
        output_extension=".mp3",
        target_codec="mp3",
        target_bitrate=bitrate,
        remux_only=False,
        source_container="mp3",
        source_codec="mp3",
        source_bitrate=320,
        reason="понижение битрейта",
    )


def test_in_place_transcode_keeps_result(
    tmp_path: Path, converter: AudioConverter, ffmpeg: FakeFFmpeg
) -> None:
    """
    input_path == target: результат не должен быть удалён вместе с «исходником».

    Прежний код после успешного ffmpeg безусловно удалял input_path, то есть
    стирал только что готовый MP3: трек помечался скачанным, а файла не было.
    """
    src = tmp_path / "t.mp3"
    src.write_bytes(b"native320")

    out = converter.convert(src, plan_in_place(), overwrite=False)

    assert out == src
    assert src.exists(), "конвертация на месте удалила готовый файл"
    assert src.read_bytes() == b"x" * 1024
    assert list(tmp_path.glob("*.part")) == []
    assert ffmpeg.last_args[-1] == str(tmp_path / "t.mp3.part")


def test_in_place_transcode_exists_before_is_not_a_blocker(
    tmp_path: Path, converter: AudioConverter, ffmpeg: FakeFFmpeg
) -> None:
    """«Файл уже существует» не срабатывает, когда это наш собственный вход."""
    src = tmp_path / "t.mp3"
    src.write_bytes(b"native320")

    assert converter.convert(src, plan_in_place(), overwrite=False) == src
    assert not (tmp_path / "t (1).mp3").exists()


def test_in_place_transcode_failure_keeps_source(
    tmp_path: Path, converter: AudioConverter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Неудачный транскод на месте обязан сохранить исходный файл нетронутым."""
    monkeypatch.setattr("subprocess.run", FakeFFmpeg(returncode=1))
    src = tmp_path / "t.mp3"
    src.write_bytes(b"native320")

    assert converter.convert(src, plan_in_place()) == src
    assert src.read_bytes() == b"native320"
    assert list(tmp_path.glob("*.part")) == []


def test_foreign_target_is_still_protected(
    tmp_path: Path, converter: AudioConverter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Чужой target (другой файл, не вход) без --overwrite остаётся в покое."""
    monkeypatch.setattr("subprocess.run", FakeFFmpeg(returncode=0))
    src = tmp_path / "in.m4a"
    src.write_bytes(b"native")
    target = tmp_path / "in.mp3"
    target.write_bytes(b"foreign")

    assert converter.convert(src, plan_in_place()) == src
    assert target.read_bytes() == b"foreign"
    assert src.exists()


# --------------------------------------------------------------------------- #
#  Текст предупреждения об отсутствии ffmpeg
# --------------------------------------------------------------------------- #


def test_missing_message_lists_install_commands_for_all_os() -> None:
    """Подсказка должна подходить и Windows, и Linux, и macOS."""
    text = ffmpeg_missing_message()

    assert "ffmpeg не найден" in text
    assert "winget install Gyan.FFmpeg" in text
    assert "scoop install ffmpeg" in text
    assert "sudo apt update && sudo apt install -y ffmpeg" in text
    assert "brew install ffmpeg" in text


def test_missing_message_names_the_reason() -> None:
    assert "транскод в MP3" in ffmpeg_missing_message("транскод в MP3")


def test_warn_ffmpeg_missing_reports_and_prints(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("shutil.which", lambda _name: None)
    conv = AudioConverter()

    assert conv.warn_ffmpeg_missing() is True
    assert "ffmpeg не найден" in capsys.readouterr().out


def test_warn_ffmpeg_missing_silent_when_available(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conv = AudioConverter(ffmpeg_path=fake_ffmpeg_binary(tmp_path))

    assert conv.warn_ffmpeg_missing() is False
    assert capsys.readouterr().out == ""


def test_convert_reuses_the_single_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """main() предупредил в шапке — convert() молчит, дублей в консоли нет."""
    monkeypatch.setattr("shutil.which", lambda _name: None)
    conv = AudioConverter()
    conv.warn_ffmpeg_missing()
    capsys.readouterr()

    src = tmp_path / "a.m4a"
    src.write_bytes(b"x")
    conv.convert(src, plan_transcode())

    assert "ffmpeg не найден" not in capsys.readouterr().out
