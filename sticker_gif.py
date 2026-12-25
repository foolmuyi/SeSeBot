import asyncio
import gzip
import logging
import math
import shutil
import sys
import tempfile
from pathlib import Path


MAX_STICKER_BYTES = 8 * 1024 * 1024
MAX_GIF_BYTES = 40 * 1024 * 1024
CONVERSION_TIMEOUT = 45
OPTIMIZATION_TIMEOUT = 10
GIF_FPS = 25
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
        await _optimize_gif(output)
        result = output.read_bytes()
        if not result.startswith((b"GIF87a", b"GIF89a")):
            raise ValueError("Converter did not produce a GIF")
        return result


async def _run_command(command):
    process = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    communication = asyncio.create_task(process.communicate())
    try:
        _, stderr = await asyncio.shield(communication)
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
    fps_filter = f"fps={GIF_FPS}," if sticker_format == "webm" else ""
    await _run_command([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-threads", "1", *decoder, "-i", str(source),
        "-t", "10", "-an", "-filter_complex_threads", "1", "-filter_complex",
        fps_filter + "scale=w='min(512,iw)':h='min(512,ih)':"
        "force_original_aspect_ratio=decrease:flags=lanczos,"
        "split[a][b];[a]palettegen=reserve_transparent=1[p];"
        "[b][p]paletteuse=dither=sierra2_4a:diff_mode=rectangle:alpha_threshold=128",
        "-gifflags", "+offsetting+transdiff", "-loop", "0", str(output),
    ])


async def _optimize_gif(output):
    gifsicle = shutil.which("gifsicle")
    if not gifsicle:
        return
    optimized = output.with_name("optimized.gif")
    try:
        # No lossy quantization: only optimize palettes and redundant frame data.
        await asyncio.wait_for(_run_command([
            gifsicle, "-O3", "--no-comments", "--no-names",
            str(output), "--output", str(optimized),
        ]), OPTIMIZATION_TIMEOUT)
        if not optimized.is_file() or not 0 < optimized.stat().st_size < output.stat().st_size:
            return
        with optimized.open("rb") as candidate:
            if candidate.read(6) not in (b"GIF87a", b"GIF89a"):
                return
        original_size = output.stat().st_size
        optimized.replace(output)
        logger.info("Lossless GIF optimization: %s -> %s bytes", original_size, output.stat().st_size)
    except (OSError, RuntimeError, asyncio.TimeoutError):
        logger.warning("GIF optimization failed; using the original GIF", exc_info=True)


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
        scale = min(1, 512 / max(width, height))
        animation.save_animation(
            str(output), fps=min(GIF_FPS, fps),
            width=max(1, round(width * scale)), height=max(1, round(height * scale)),
            **({"compress_level": 1} if output.suffix == ".png" else {}),
        )


if __name__ == "__main__":
    _render_image(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[1])
