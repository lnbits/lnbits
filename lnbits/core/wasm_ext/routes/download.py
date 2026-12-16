import base64
import io
import json
import re
from typing import Any

from anyio import CapacityLimiter, to_thread
from fastapi import HTTPException
from fastapi.responses import Response
from PIL import Image

from lnbits.core.crud.extensions import get_installed_extension

_MAX_BYTES = 512 * 1024
_MAX_SIDE = 2048
# Image decoding happens after the guest releases its invocation slot.
_DOWNLOAD_WORKERS = CapacityLimiter(2)
_FORMATS = {
    "text/plain": ("txt",),
    "text/csv": ("csv",),
    "application/json": ("json",),
    "image/png": ("png",),
    "image/jpeg": ("jpg", "jpeg"),
    "image/webp": ("webp",),
    "application/pdf": ("pdf",),
}
_FILENAME = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9_-]{0,99})\.([a-z]+)")
_RESERVED = re.compile(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", re.IGNORECASE)
# Read one field at a time without changing csv.field_size_limit() for other
# threads. Quoted fields escape quotes by doubling them. Possessive repeats
# avoid backtracking through a long or unterminated field.
_CSV_FIELD = re.compile(
    r'(?:"(?:[^"]++|"")*+"|(?!")[^,\r\n]*+)'  # Quoted or unquoted field
    r"(?P<separator>,|\r\n?|\n)"
)
# Commas inside a parsed field are quoted data. Keep checking potential
# cell starts for readers using semicolons, tabs or physical line breaks.
_CSV_FORMULA = re.compile(
    r'(?:^|[;\t\r\n])(?:[^\S\t\r\n]|")*[=+@\-\uff1d\uff0b\uff20\uff0d]'
)


async def wasm_download_response(
    extension_id: str, result: dict[str, Any], response_limit: int
) -> Response:
    # Check the installed grant, including revocation during guest execution.
    installed = await get_installed_extension(extension_id)
    if (
        not installed
        or not installed.active
        or not any(p.id == "ext.download" for p in installed.permissions)
    ):
        raise HTTPException(403, "WASM file downloads are not permitted.")
    limit = min(response_limit or _MAX_BYTES, _MAX_BYTES)
    return await to_thread.run_sync(
        _download_response, result, limit, limiter=_DOWNLOAD_WORKERS
    )


def _download_response(result: dict[str, Any], limit: int) -> Response:
    try:
        if (
            result.keys() != {"status", "download", "body"}
            or not isinstance(result["status"], int)
            or result["status"] != 200
        ):
            raise ValueError
        metadata = result["download"]
        if not isinstance(metadata, dict) or metadata.keys() != {
            "filename",
            "content_type",
            "encoding",
        }:
            raise ValueError
        filename = metadata["filename"]
        media_type = metadata["content_type"]
        match = _FILENAME.fullmatch(filename)
        if (
            not match
            or _RESERVED.fullmatch(match[1])
            or match[2] not in _FORMATS.get(media_type, ())
        ):
            raise ValueError
        data = _file_bytes(result["body"], media_type, metadata["encoding"], limit)
        if not data or len(data) > limit:
            raise ValueError
    except Exception:
        # Never include decoder diagnostics or guest data in logs or HTTP errors.
        raise HTTPException(500, "Invalid WASM download response.") from None

    return Response(
        data,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            # Keep Content-Length equal to the bytes the browser saves.
            "Content-Encoding": "identity",
        },
    )


def _file_bytes(body: str, media_type: str, encoding: str, limit: int) -> bytes:
    if not isinstance(body, str) or not body:
        raise ValueError
    if media_type in {"application/json", "text/plain", "text/csv"}:
        if encoding != "utf-8" or len(body) > limit:
            raise ValueError
        data = body.encode()
        if len(data) > limit:
            raise ValueError
        if media_type == "application/json":
            json.loads(body, parse_constant=_reject_constant)
        else:
            _validate_text(body)
            if media_type == "text/csv":
                _validate_csv(body)
        return data

    pdf = media_type == "application/pdf"
    encoded_limit = 4 * ((limit + 2) // 3)
    if encoding != ("png-base64" if pdf else "base64") or len(body) > encoded_limit:
        raise ValueError
    data = base64.b64decode(body, validate=True)
    if len(data) > limit or base64.b64encode(data).decode() != body:
        raise ValueError
    return _image_bytes(data, "PNG" if pdf else media_type[6:].upper(), pdf)


def _reject_constant(_value: str) -> None:
    raise ValueError


def _validate_text(body: str) -> None:
    # Reject common file signatures and markup. Arbitrary text cannot be
    # proven free of code, so it must also stay an inert, nosniff attachment.
    if (
        re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufeff]", body)
        or body.lstrip().startswith(("%PDF-", "#!", "MZ"))
        or re.search(r"<[!?/a-zA-Z]|javascript\s*:", body, re.IGNORECASE)
        or re.search(
            r"^[^\S\n]*(?:(?:alert|eval|fetch|import)\s*\(|(?:document|window|console)\."
            r"|(?:const|var|let|function|export)\s+\w+\s*[=(])",
            body,
            re.MULTILINE,
        )
    ):
        raise ValueError


def _validate_csv(body: str) -> None:
    # Preserve the exported bytes. Reject unsafe cells (including headers)
    # instead of silently turning formulas into different data.
    # A spreadsheet separator directive could change which cells it parses.
    if re.match(r'\s*"?sep\s*=', body, re.IGNORECASE):
        raise ValueError
    # Terminate the final row for parsing only, including a trailing empty field.
    if not body.endswith(("\r", "\n")):
        body += "\n"
    start = rows = columns = width = 0
    while start < len(body):
        match = _CSV_FIELD.match(body, start)
        if not match:
            raise ValueError
        field = body[start : match.start("separator")]
        end_of_row = match["separator"] != ","
        start = match.end()
        if not field and not columns and end_of_row:
            raise ValueError  # Blank row
        cell = field[1:-1] if field.startswith('"') else field
        if _CSV_FORMULA.search(cell) or cell.startswith(("\t", "\r", "\n")):
            raise ValueError
        columns += 1
        if columns > 50:
            raise ValueError
        if end_of_row:
            width = width or columns
            rows += 1
            if columns != width or rows > 10_001:
                raise ValueError
            columns = 0


def _image_bytes(data: bytes, fmt: str, pdf: bool) -> bytes:
    if fmt == "PNG":
        _check_png(data)
    elif fmt == "WEBP":
        _check_webp(data)
    elif data.find(b"\xff\xd9") != len(data) - 2:
        raise ValueError

    with Image.open(io.BytesIO(data), formats=[fmt]) as image:
        if (
            image.format != fmt
            or max(image.size) > _MAX_SIDE
            or getattr(image, "is_animated", False)
        ):
            raise ValueError
        image.verify()
    with Image.open(io.BytesIO(data), formats=[fmt]) as image:
        image.load()
        if not pdf:
            return data
        # Only pixels reach the PDF writer. Flatten transparency onto white
        # and discard all metadata, including arbitrary guest-supplied strings.
        rgba = image.convert("RGBA")
        page = Image.new("RGB", image.size, "white")
        page.paste(rgba, mask=rgba.getchannel("A"))
        output = io.BytesIO()
        page.save(output, "PDF", resolution=144, quality=90)
        return output.getvalue()


def _check_png(data: bytes) -> None:
    # Pillow reads compressed metadata during open, before we can check size.
    offset = 8
    while offset + 12 <= len(data):
        size = int.from_bytes(data[offset : offset + 4], "big")
        chunk = data[offset + 4 : offset + 8]
        offset += size + 12
        if chunk in {b"iCCP", b"zTXt", b"iTXt", b"acTL"}:
            raise ValueError
        if chunk == b"IEND":
            if size or offset != len(data) or data[-4:] != b"\xaeB\x60\x82":
                raise ValueError
            return
    raise ValueError


def _check_webp(data: bytes) -> None:
    # The WebP decoder allocates its canvas in Image.open(). Bound the
    # dimensions first for lossy, lossless and extended WebP respectively.
    if len(data) < 25 or int.from_bytes(data[4:8], "little") + 8 != len(data):
        raise ValueError
    chunk = data[12:16]
    if chunk == b"VP8 ":
        width = int.from_bytes(data[26:28], "little") & 0x3FFF
        height = int.from_bytes(data[28:30], "little") & 0x3FFF
    elif chunk == b"VP8L":
        bits = int.from_bytes(data[21:25], "little")
        width, height = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    elif chunk == b"VP8X" and not data[20] & 2:
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
    else:
        raise ValueError
    if not 0 < width <= _MAX_SIDE or not 0 < height <= _MAX_SIDE:
        raise ValueError
