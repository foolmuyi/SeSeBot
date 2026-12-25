import asyncio
import gzip
import json
import logging
import math
import shutil
import sys
import tempfile
from fractions import Fraction
from pathlib import Path


MAX_STICKER_BYTES = 8 * 1024 * 1024
MAX_GIF_BYTES = 40 * 1024 * 1024
CONVERSION_TIMEOUT = 45
OPTIMIZATION_TIMEOUT = 10
GIF_FPS = 25
GIF_LOSSY = 20  # gifsicle's color-error setting, not a percentage; 0 disables it.
LOSSY_MIN_BYTES = 512 * 1024
LOSSY_MIN_SAVINGS = 0.10
logger = logging.getLogger(__name__)


async def sticker_to_gif(data, sticker_format):
    if sticker_format not in {"webp", "tgs", "webm"}:
        raise ValueError("Unsupported sticker format")
    if not data or len(data) > MAX_STICKER_BYTES:
        raise ValueError("Sticker must be non-empty and no larger than 8 MB")

    with tempfile.TemporaryDirectory(prefix="sesebot-sticker-") as directory:
        source = Path(directory) / f"sticker.{sticker_format}"
        output = Path(directory) / "sticker.gif"
        source.write_bytes(data)
        try:
            await asyncio.wait_for(_convert_sticker(source, output, sticker_format), CONVERSION_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise RuntimeError("Sticker conversion timed out; please try a different sticker") from exc
        if not output.is_file() or not 0 < output.stat().st_size <= MAX_GIF_BYTES:
            raise ValueError("Converted GIF is empty or exceeds 40 MB")
        generated_size = output.stat().st_size
        await _optimize_gif(output)
        result = output.read_bytes()
        if not result.startswith((b"GIF87a", b"GIF89a")):
            raise ValueError("Converter did not produce a GIF")
        logger.info(
            "GIF conversion complete (%s): generated %s -> final %s bytes (%.1f%% post-processing reduction)",
            sticker_format, generated_size, len(result), 100 * (1 - len(result) / generated_size),
        )
        return result


async def _run_command(command, *, capture_stdout=False):
    process = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE if capture_stdout else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    communication = asyncio.create_task(process.communicate())
    try:
        stdout, stderr = await asyncio.shield(communication)
    except asyncio.CancelledError:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await communication
        raise
    if process.returncode:
        details = stderr.decode("utf-8", errors="replace").strip()
        logger.error("Sticker converter failed (%s): %s", command[0], details[-2000:])
        if "No module named 'rlottie_python'" in details:
            raise RuntimeError("Animated stickers require rlottie-python; install the updated requirements")
        raise RuntimeError("Could not convert this sticker to GIF")
    return stdout


async def _video_frame_rate(source):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("Video sticker frame-rate detection requires ffprobe; install the FFmpeg system package")
    metadata = await _run_command([
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=avg_frame_rate,r_frame_rate", "-of", "json", str(source),
    ], capture_stdout=True)
    try:
        stream = json.loads(metadata)["streams"][0]
        for field in ("avg_frame_rate", "r_frame_rate"):
            try:
                fps = float(Fraction(stream.get(field, "0/0")))
            except (ValueError, ZeroDivisionError):
                continue
            if math.isfinite(fps) and fps > 0:
                return fps
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("Could not read the video sticker frame rate") from exc
    raise RuntimeError("Could not read the video sticker frame rate")


async def _convert_sticker(source, output, sticker_format):
    ffmpeg = shutil.which("ffmpeg")
    renderer = [sys.executable, str(Path(__file__).resolve()), sticker_format, str(source)]
    if sticker_format == "webp" or (sticker_format == "tgs" and not ffmpeg):
        await _run_command([*renderer, str(output)])
        return
    if not ffmpeg:
        raise RuntimeError("Video stickers require FFmpeg; install it on the bot server")
    if sticker_format == "tgs":
        # Keep RGBA frames lossless until FFmpeg builds one palette for the animation.
        rendered = source.with_suffix(".png")
        await _run_command([*renderer, str(rendered)])
        source = rendered

    decoder = ["-c:v", "libvpx-vp9"] if sticker_format == "webm" else []
    # Leave lower-rate and variable-timing streams untouched; resample only
    # streams whose declared frame rate exceeds the output cap.
    fps_filter = ""
    if sticker_format == "webm" and await _video_frame_rate(source) > GIF_FPS:
        fps_filter = f"fps={GIF_FPS},"
    await _run_command([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-threads", "1", *decoder, "-i", str(source),
        "-t", "10", "-an", "-filter_complex_threads", "1", "-filter_complex",
        fps_filter + "scale=w='min(512,iw)':h='min(512,ih)':"
        "force_original_aspect_ratio=decrease:flags=lanczos,"
        "split[a][b];[a]palettegen=reserve_transparent=1[p];"
        "[b][p]paletteuse=dither=sierra2_4a:diff_mode=rectangle:alpha_threshold=128",
        "-fps_mode", "passthrough", "-enc_time_base", "1:100",
        "-gifflags", "+offsetting+transdiff", "-loop", "0", str(output),
    ])


async def _optimize_gif(output):
    gifsicle = shutil.which("gifsicle")
    if not gifsicle:
        return
    levels = (0, GIF_LOSSY) if GIF_LOSSY > 0 else (0,)
    for lossy in levels:
        original_size = output.stat().st_size
        if lossy and original_size < LOSSY_MIN_BYTES:
            continue
        optimized = output.with_name("optimized-lossy.gif" if lossy else "optimized.gif")
        options = [f"--lossy={lossy}"] if lossy else []
        label = f"Lightly lossy (level {lossy})" if lossy else "Lossless"
        try:
            await asyncio.wait_for(_run_command([
                gifsicle, "-O3", "--no-comments", "--no-names", *options,
                str(output), "--output", str(optimized),
            ]), OPTIMIZATION_TIMEOUT)
            if not optimized.is_file() or optimized.stat().st_size == 0:
                return
            with optimized.open("rb") as candidate:
                if candidate.read(6) not in (b"GIF87a", b"GIF89a"):
                    return
            optimized_size = optimized.stat().st_size
            savings = 1 - optimized_size / original_size
            if optimized_size >= original_size or (lossy and savings < LOSSY_MIN_SAVINGS):
                logger.info(
                    "%s GIF candidate not used: %s -> %s bytes (%.1f%% smaller)",
                    label, original_size, optimized_size, 100 * savings,
                )
                continue
            optimized.replace(output)
            logger.info(
                "%s GIF optimization: %s -> %s bytes (%.1f%% smaller)",
                label, original_size, optimized_size, 100 * savings,
            )
        except (OSError, RuntimeError, asyncio.TimeoutError):
            logger.warning("%s GIF optimization failed; keeping the current GIF", label, exc_info=True)
            return


def _render_image(source, output, sticker_format):
    from PIL import Image

    if sticker_format == "webp":
        with Image.open(source) as image:
            image = image.convert("RGBA")
            image.thumbnail((512, 512), Image.Resampling.LANCZOS)
            image.save(output, format="GIF", disposal=2)
        return

    from rlottie_python import LottieAnimation

    with gzip.open(source, "rb") as compressed:
        raw = compressed.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("TGS animation data is too large")
    with LottieAnimation.from_data(raw.decode("utf-8")) as animation:
        width, height = animation.lottie_animation_get_size()
        duration = animation.lottie_animation_get_duration()
        fps = animation.lottie_animation_get_framerate()
        if not width or not height or not math.isfinite(duration) or not 0 < duration <= 10:
            raise ValueError("Invalid sticker dimensions or duration")
        if not math.isfinite(fps) or fps <= 0:
            raise ValueError("Invalid sticker frame rate")
        output_fps = min(fps, GIF_FPS)
        scale = min(1, 512 / max(width, height))
        width, height = max(1, round(width * scale)), max(1, round(height * scale))
        frame_count = max(1, round(duration * output_fps))
        # Round frame boundaries, rather than each delay, to avoid accumulating
        # timing error at rates such as 24 FPS. Both encoders use the
        # same centisecond timeline because GIF delays have 10 ms precision.
        boundaries = [round(index * 100 / output_fps) for index in range(frame_count)]
        boundaries.append(round(duration * 100))
        durations = [10 * (end - start) for start, end in zip(boundaries, boundaries[1:])]
        if any(delay <= 0 for delay in durations):
            raise ValueError("Sticker timing cannot be represented with GIF's 10 ms precision")
        frames = [
            animation.render_pillow_frame(
                frame_num=index if fps <= GIF_FPS else int(index * fps / output_fps),
                width=width, height=height,
            ).copy()
            for index in range(frame_count)
        ]
        options = {"compress_level": 1} if output.suffix == ".png" else {"disposal": 2}
        frames[0].save(
            str(output), save_all=True, append_images=frames[1:],
            duration=durations, loop=0, **options,
        )


if __name__ == "__main__":
    _render_image(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[1])
