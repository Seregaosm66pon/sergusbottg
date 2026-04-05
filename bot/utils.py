"""
Utilities for downloading and converting emoji/sticker assets.
"""

import asyncio
import logging
import shutil
from pathlib import Path

from aiogram import Bot

logger = logging.getLogger(__name__)


async def download_sticker(bot: Bot, file_id: str, save_path: Path) -> Path | None:
    """Download a Telegram file by file_id to disk."""
    for attempt in range(3):
        try:
            file = await bot.get_file(file_id)
            await bot.download_file(file.file_path, destination=str(save_path))
            return save_path
        except Exception as e:
            if attempt == 2:
                logger.error("Download error %s: %s", file_id, e)
                return None
            await asyncio.sleep(1 + attempt)


async def resize_for_sticker(image_path: Path, size: int = 512) -> Path | None:
    """
    Resize an image so the largest side becomes `size`, preserving transparency.
    Output is WEBP, suitable for static stickers.
    """
    try:
        from PIL import Image

        out_path = image_path.with_stem(image_path.stem + "_resized")

        def _resize():
            with Image.open(image_path) as img:
                if img.mode not in ("RGBA", "LA", "RGB"):
                    img = img.convert("RGBA")

                w, h = img.size
                if w >= h:
                    new_w, new_h = size, max(1, int(h * size / w))
                else:
                    new_w, new_h = max(1, int(w * size / h)), size

                img = img.resize((new_w, new_h), Image.LANCZOS)
                img.save(out_path, "WEBP", quality=95)

        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _resize)
        return out_path

    except ImportError:
        logger.warning("Pillow is not installed, resize skipped")
        return None
    except Exception as e:
        logger.error("Resize error %s: %s", image_path, e)
        return None


async def convert_to_png(webp_path: Path, size: int = 512) -> Path | None:
    """Convert WEBP to PNG."""
    try:
        from PIL import Image

        png_path = webp_path.with_suffix(".png")

        def _convert():
            with Image.open(webp_path) as img:
                if img.mode not in ("RGBA", "RGB"):
                    img = img.convert("RGBA")
                img = img.resize((size, size), Image.LANCZOS)
                img.save(png_path, "PNG", optimize=True)

        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _convert)
        return png_path

    except ImportError:
        logger.warning("Pillow is not installed")
        return None
    except Exception as e:
        logger.error("Convert error %s: %s", webp_path, e)
        return None


async def convert_webm_for_sticker(webm_path: Path) -> Path | None:
    """
    Try to normalize WEBM into Telegram video sticker constraints via ffmpeg.
    Returns None when ffmpeg is unavailable or conversion fails.
    """
    if shutil.which("ffmpeg") is None:
        return None

    out_path = webm_path.with_stem(webm_path.stem + "_sticker").with_suffix(".webm")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(webm_path),
        "-an",
        "-t",
        "3",
        "-r",
        "30",
        "-c:v",
        "libvpx-vp9",
        "-pix_fmt",
        "yuva420p",
        "-b:v",
        "0",
        "-crf",
        "32",
        "-vf",
        "scale=512:512:force_original_aspect_ratio=decrease:flags=lanczos,pad=512:512:(ow-iw)/2:(oh-ih)/2:color=0x00000000",
        str(out_path),
    ]

    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()
        if process.returncode != 0:
            logger.warning("ffmpeg convert failed for %s: %s", webm_path, stderr.decode(errors="ignore"))
            out_path.unlink(missing_ok=True)
            return None
        return out_path if out_path.exists() else None
    except Exception as e:
        logger.warning("ffmpeg unavailable for %s: %s", webm_path, e)
        out_path.unlink(missing_ok=True)
        return None
