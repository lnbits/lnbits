import asyncio
import base64
import io
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from uuid import uuid4

import filetype
from fastapi import UploadFile
from loguru import logger
from PIL import Image
from starlette.concurrency import run_in_threadpool

from lnbits.core.crud.assets import create_asset, get_user_assets_count
from lnbits.core.db import db
from lnbits.core.models.assets import Asset
from lnbits.db import Connection
from lnbits.settings import settings

# WASM callers can occupy every default executor thread while waiting for us.
_MAX_IMAGE_WORKERS = 2
_image_executor: ThreadPoolExecutor | None = None
_image_workers = asyncio.Semaphore(_MAX_IMAGE_WORKERS)

IMAGE_MIME_TYPE_ALIASES = {
    "heic": "image/heic",
    "heics": "image/heics",
    "heif": "image/heif",
    "image/jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "jpg": "image/jpeg",
    "png": "image/png",
}
PIL_IMAGE_FORMAT_MIME_TYPES = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
}
INLINE_ASSET_MIME_TYPES = {
    "image/heic",
    "image/heics",
    "image/heif",
    "image/jpeg",
    "image/png",
}
ASSET_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "sandbox; default-src 'none'; script-src 'none'; "
        "object-src 'none'; base-uri 'none'"
    ),
}


async def shutdown_asset_workers() -> None:
    global _image_executor, _image_workers
    if _image_executor is not None:
        await run_in_threadpool(_image_executor.shutdown)
        _image_executor = None
        # A restarted application can use a different event loop.
        _image_workers = asyncio.Semaphore(_MAX_IMAGE_WORKERS)


async def create_user_asset(user_id: str, file: UploadFile, is_public: bool) -> Asset:
    await check_asset_quota(user_id)
    contents = await read_asset_upload(file)
    asset = await prepare_user_asset(
        user_id,
        file.filename,
        file.content_type,
        contents,
        is_public,
    )
    async with db.connect() as conn:
        await save_user_asset(asset, conn)
    return asset


async def read_asset_upload(file: UploadFile) -> bytes:
    return await file.read(int(settings.lnbits_max_asset_size_mb * 1024 * 1024) + 1)


async def check_asset_quota(user_id: str, conn: Connection | None = None) -> None:
    if settings.is_unlimited_assets_user(user_id):
        return
    count = await get_user_assets_count(user_id, conn)
    if count >= settings.lnbits_max_assets_per_user:
        raise ValueError(
            f"Max upload count of {settings.lnbits_max_assets_per_user} exceeded."
        )


async def save_user_asset(
    asset: Asset, conn: Connection, *, before_insert: Callable[[], None] | None = None
) -> None:
    # Other uploads can finish during decoding. Recheck under the insert lock.
    await check_asset_quota(asset.user_id, conn)
    if before_insert:
        before_insert()
    await create_asset(asset, conn)


async def prepare_user_asset(
    user_id: str,
    filename: str | None,
    content_type: str | None,
    contents: bytes,
    is_public: bool,
    *,
    ext_id: str | None = None,
) -> Asset:
    if not content_type:
        raise ValueError("File must have a content type.")
    content_type = normalize_asset_mime_type(content_type)
    if content_type not in allowed_asset_mime_types():
        raise ValueError(f"File type '{content_type}' not allowed.")

    if len(contents) > settings.lnbits_max_asset_size_mb * 1024 * 1024:
        raise ValueError(
            f"File limit of {settings.lnbits_max_asset_size_mb}MB exceeded."
        )

    stored_mime_type, thumb_buffer = await _process_image(contents, content_type)

    return Asset(
        ext_id=ext_id,
        id=uuid4().hex,
        user_id=user_id,
        mime_type=stored_mime_type,
        is_public=is_public,
        name=filename or "unnamed",
        size_bytes=len(contents),
        thumbnail_base64=(
            base64.b64encode(thumb_buffer.getvalue()).decode("utf-8")
            if thumb_buffer
            else None
        ),
        data=contents,
    )


def normalize_asset_mime_type(content_type: str) -> str:
    content_type = content_type.split(";", 1)[0].strip().lower()
    return IMAGE_MIME_TYPE_ALIASES.get(content_type, content_type)


def normalize_media_type(media_type: str) -> str:
    return media_type.split(";", 1)[0].strip().lower() or "application/octet-stream"


def decode_asset_thumbnail(thumbnail_base64: str | None) -> tuple[bytes, str]:
    try:
        data = base64.b64decode(thumbnail_base64 or "", validate=True)
    except ValueError:
        data = b""
    # Only inspect the stored signature. The configured format can change.
    mime_type = filetype.guess_mime(data) if data else None
    if not mime_type or mime_type not in PIL_IMAGE_FORMAT_MIME_TYPES.values():
        return data, "application/octet-stream"
    return data, mime_type


def content_disposition(disposition: str, filename: str) -> str:
    safe_filename = filename or "unnamed"
    quoted_filename = quote(safe_filename, safe="")
    if quoted_filename == safe_filename:
        return f'{disposition}; filename="{safe_filename}"'
    return f"{disposition}; filename*=utf-8''{quoted_filename}"


def allowed_asset_mime_types() -> set[str]:
    return {
        mime_type
        for mime_type in (
            normalize_asset_mime_type(mime_type)
            for mime_type in settings.lnbits_assets_allowed_mime_types
        )
        if mime_type.startswith("image/")
    }


def detect_image_mime_type(contents: bytes) -> str:
    kind = filetype.guess(contents)
    mime_type = normalize_asset_mime_type(kind.mime) if kind else None

    if mime_type and mime_type in PIL_IMAGE_FORMAT_MIME_TYPES.values():
        verify_pil_image(contents, mime_type)
        return mime_type

    if mime_type and mime_type.startswith("image/"):
        return mime_type

    try:
        with Image.open(io.BytesIO(contents)) as image:
            _check_image_size(image)
            image.verify()
            mime_type = PIL_IMAGE_FORMAT_MIME_TYPES.get(image.format or "")
    except Exception as exc:
        raise ValueError(
            "Image file content does not match declared file type."
        ) from exc

    if not mime_type:
        raise ValueError("Image file content does not match declared file type.")

    return mime_type


def verify_pil_image(contents: bytes, mime_type: str) -> None:
    try:
        with Image.open(io.BytesIO(contents)) as image:
            _check_image_size(image)
            image.verify()
            detected_mime_type = PIL_IMAGE_FORMAT_MIME_TYPES.get(image.format or "")
    except Exception as exc:
        raise ValueError(
            "Image file content does not match declared file type."
        ) from exc

    if detected_mime_type != mime_type:
        raise ValueError("Image file content does not match declared file type.")


def thumbnail_from_bytes(contents: bytes) -> io.BytesIO | None:
    try:
        image = Image.open(io.BytesIO(contents))
        _check_image_size(image)

        thumbnail_width = min(256, settings.lnbits_asset_thumbnail_width)
        thumbnail_height = min(256, settings.lnbits_asset_thumbnail_height)
        image.thumbnail((thumbnail_width, thumbnail_height))

        # Save thumbnail to an in-memory buffer
        thumb_buffer = io.BytesIO()
        thumbnail_format = settings.lnbits_asset_thumbnail_format or "PNG"
        image.save(thumb_buffer, format=thumbnail_format)
        thumb_buffer.seek(0)
        return thumb_buffer
    except Image.DecompressionBombError as exc:
        raise ValueError("Image dimensions are too large.") from exc
    except Exception:
        logger.warning("Failed to create thumbnail.")
        return None


async def _process_image(
    contents: bytes, content_type: str
) -> tuple[str, io.BytesIO | None]:
    global _image_executor
    slots = _image_workers
    await slots.acquire()
    try:
        if not settings.lnbits_running or slots is not _image_workers:
            raise RuntimeError("Asset processing stopped.")
        if _image_executor is None:
            _image_executor = ThreadPoolExecutor(
                max_workers=_MAX_IMAGE_WORKERS, thread_name_prefix="lnbits-assets"
            )
        work = asyncio.get_running_loop().run_in_executor(
            _image_executor, _validate_and_thumbnail, contents, content_type
        )
    except BaseException:
        slots.release()
        raise

    # Cancelling the caller cannot stop Pillow. Hold the slot until it exits.
    def finished(done: asyncio.Future[tuple[str, io.BytesIO | None]]) -> None:
        slots.release()
        if not done.cancelled():
            done.exception()  # Observe failures even if the caller went away.

    work.add_done_callback(finished)
    return await asyncio.shield(work)


def _check_image_size(image: Image.Image) -> None:
    if Image.MAX_IMAGE_PIXELS and image.width * image.height > Image.MAX_IMAGE_PIXELS:
        raise Image.DecompressionBombError("Image dimensions are too large.")


def _validate_and_thumbnail(
    contents: bytes, content_type: str
) -> tuple[str, io.BytesIO | None]:
    stored_mime_type = detect_image_mime_type(contents)
    if stored_mime_type != content_type:
        logger.warning(
            "Image MIME type mismatch: declared={}, detected={}",
            content_type,
            stored_mime_type,
        )
        raise ValueError(
            "Image file content does not match declared file type. "
            f"Declared: '{content_type}', detected: '{stored_mime_type}'."
        )

    return stored_mime_type, thumbnail_from_bytes(contents)
