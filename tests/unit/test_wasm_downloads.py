import base64
import csv
import io
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from lnbits.core.wasm_ext.routes.download import _MAX_BYTES, _download_response


@pytest.mark.parametrize(
    ("mime", "name", "body"),
    [
        ("text/plain", "receipt-42.txt", "Paid 21 sats merci à vous!\n"),
        ("application/json", "backup.json", '{ "value": 21, "ok": true }\n'),
        ("text/csv", "withdraw_links.csv", 'Name,Value\r\n"one, two","a""b"\r\n'),
    ],
)
def test_text_attachments(mime, name, body):
    response = _download_response(_result(name, mime, body), _MAX_BYTES)
    assert response.status_code == 200
    assert response.body == body.encode()
    assert response.headers["content-disposition"] == f'attachment; filename="{name}"'
    assert response.headers["content-type"].split(";")[0] == mime
    assert response.headers["content-length"] == str(len(body.encode()))
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in response.headers["cache-control"]


@pytest.mark.parametrize(
    ("fmt", "suffix"),
    [("PNG", "png"), ("JPEG", "jpg"), ("JPEG", "jpeg"), ("WEBP", "webp")],
)
def test_download_image_integrity(fmt, suffix):
    data = _image(fmt)
    result = _binary(f"qr.{suffix}", f"image/{fmt.lower()}", data)
    response = _download_response(result, _MAX_BYTES)
    assert response.body == data
    assert response.headers["content-length"] == str(len(data))
    assert response.headers["content-type"] == f"image/{fmt.lower()}"
    assert (
        response.headers["content-disposition"] == f'attachment; filename="qr.{suffix}"'
    )
    assert response.headers["x-content-type-options"] == "nosniff"


def test_pdf_is_generated_from_pixels_only():
    metadata = PngInfo()
    metadata.add_text("Title", "/OpenAction /JavaScript /EmbeddedFile /URI")
    result = _binary(
        "bill.pdf", "application/pdf", _image(pnginfo=metadata), "png-base64"
    )
    response = _download_response(result, _MAX_BYTES)
    data = bytes(response.body)
    assert response.headers["content-disposition"] == 'attachment; filename="bill.pdf"'
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-length"] == str(len(data))
    assert response.headers["x-content-type-options"] == "nosniff"
    assert data.startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF")
    assert b"/Image" in data
    for token in [b"/OpenAction", b"/JavaScript", b"/EmbeddedFile", b"/URI"]:
        assert token not in data
    _reject(result, len(data) - 1)


@pytest.mark.parametrize(
    "name",
    [
        "../a.txt",
        "a/b.txt",
        "a\\b.txt",
        ".txt",
        "a..txt",
        "invoice.exe.txt",
        "a.txt.js",
        "a.txt ",
        "a.json",
        "a.txt\n",
        "a\r\nSet-Cookie: x.txt",
        'a";.txt',
        "\x00a.txt",
        "x\u202e.txt",
        "CON.txt",
        "lpt1.txt",
        "a" * 101 + ".txt",
        "a%2fb.txt",
        "",
        None,
        [],
    ],
)
def test_reject_invalid_names(name):
    _reject(_result(name))


@pytest.mark.parametrize(
    ("mime", "name"),
    [
        ("text/html", "index.html"),
        ("image/svg+xml", "qr.svg"),
        ("application/javascript", "demo.js"),
        ("text/javascript", "demo.js"),
        ("application/octet-stream", "a.bin"),
        ("application/x-msdownload", "a.exe"),
        ("text/plain; charset=utf-8", "a.txt"),
        ("image/gif", "a.gif"),
        ("application/example+json", "a.json"),
        ("image/png", "a.jpeg"),
        ("application/json", "a.csv"),
        ("text/plain\r\nX: y", "a.txt"),
    ],
)
def test_reject_invalid_media_types(mime, name):
    _reject(_result(name, mime, "{}"))


@pytest.mark.parametrize(
    "override",
    [
        {"status": 201},
        {"status": 200.0},
        {"status": 204},
        {"headers": {}},
        {"headers": {"Content-Disposition": "inline"}},
        {"headers": {"Set-Cookie": "x"}},
        {"headers": {"Content-Length": "9"}},
        {"download": None},
        {"download": []},
        {"body": {}},
        {"body": ""},
    ],
)
def test_fail_closed_on_invalid_envelope(override):
    _reject({**_result(), **override})


@pytest.mark.parametrize("body", ["NaN", "[Infinity]", "-Infinity", "{", "{}", "[]"])
def test_strict_json(body):
    result = _result("backup.json", "application/json", body)
    if body in ("{}", "[]"):
        assert _download_response(result, _MAX_BYTES).body == body.encode()
    else:
        _reject(result)


@pytest.mark.parametrize(
    "body",
    [
        "<html>",
        " \n<svg/>",
        "a\x00b",
        "#!/bin/sh",
        "MZ...",
        "%PDF-1.6",
        "javascript:alert(1)",
        "alert(1)",
        "console.log('hello')",
        "const hello = 1",
        "<script>alert(1)</script>",
        "\ud800",
    ],
)
def test_reject_active_or_binary_text(body):
    _reject(_result(body=body))


@pytest.mark.parametrize(
    "body",
    [
        "=1",
        "a, +cmd",
        "a,\t-1",
        "a,@test",
        'a,"  =SUM(1,2)"',
        "a,\uff1d1",
        'a,"x\n=cmd"',
        "a,;=cmd",
        'name,notes\r\n1,"part; -cmd"',
        'name,notes\r\n1,"part\t +cmd"',
        '"value"," \uff0b1"',
        '"value"," \uff20cmd"',
        '"value"," \uff0d1"',
        '"value","text", @cmd',
        '"safe,""quoted""",=cmd',
        'a,"quoted"after',
        'a,"quoted""',
        "a\n\nb",
        'a, "=cmd"',
        'a;"=cmd"',
        "sep=|\na|=cmd",
        "a,\ufeff=1",
        "a,\tvalue",
        "a,b\nc",
        'a,"unclosed',
        "," * 50,
        "x\n" * 10002,
    ],
)
def test_unsafe_csv_is_rejected(body):
    _reject(_result("data.csv", "text/csv", body))


@pytest.mark.parametrize(
    "body",
    [
        'Notes\n"Order 3, - paid"',
        'Notes\n"Order, @bob"',
        'Id,Notes\r\n1,"Hello, ""Alice"", + tax."\r\n',
        'Notes\n"Price, = amount paid, - fee!"',
        'Name,Notes\n"Bob, Jr.","line one\nline two, @bob"',
        'a,b,c\r,"",',
        "," * 49 + "\n" + "," * 49,
        pytest.param("x\n" * 10_001, id="maximum-rows"),
    ],
)
def test_csv_preserves_quoted_fields_and_boundaries(body):
    response = _download_response(_result("notes.csv", "text/csv", body), _MAX_BYTES)
    assert response.body == body.encode()


@pytest.mark.parametrize(
    ("character", "count"),
    [("x", 131_072), ("x", 131_073), ("x", _MAX_BYTES), ("é", _MAX_BYTES // 2)],
)
def test_csv_field_size_uses_file_byte_limit(character, count):
    body = character * count
    response = _download_response(_result("data.csv", "text/csv", body), _MAX_BYTES)
    assert response.body == body.encode()
    if len(body.encode()) == _MAX_BYTES:
        _reject(_result("data.csv", "text/csv", body + character))


def test_concurrent_csv_downloads_leave_parser_limit_unchanged(mocker):
    field_limit = csv.field_size_limit()
    limit = mocker.spy(csv, "field_size_limit")
    body = 'Notes\n"' + "x" * (_MAX_BYTES - 8) + '"'
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                _download_response, _result("data.csv", "text/csv", body), _MAX_BYTES
            )
            for _ in range(4)
        ]
        for future in futures:
            assert future.result().body == body.encode()
    limit.assert_not_called()
    assert csv.field_size_limit() == field_limit


def test_size_boundaries_and_encodings():
    _reject(_result(encoding="base64"))
    _reject(_result("a.png", "image/png", "AAAA", "utf-8"))
    _reject(_result(body="x" * (_MAX_BYTES + 1)))
    _reject(_result(body="é" * (_MAX_BYTES // 2 + 1)))
    body = "é" * (_MAX_BYTES // 2)
    assert len(_download_response(_result(body=body), _MAX_BYTES).body) == _MAX_BYTES
    png = _image()
    result = _binary("a.png", "image/png", png)
    assert _download_response(result, len(png)).body == png
    _reject(result, len(png) - 1)
    _reject(result, len(png) - 3)
    _reject(_binary("a.png", "image/png", _image(size=(2049, 1))))
    _reject(_binary("a.webp", "image/webp", _image("WEBP", size=(1, 2049))))
    _reject(_binary("a.jpg", "image/jpeg", _image("JPEG", size=(1, 2049))))


def test_bad_images_and_raw_pdfs_are_rejected():
    png = _image()
    compressed = PngInfo()
    compressed.add_text("Note", "data", zip=True)
    for data in [
        b"bad",
        png[:-1],
        png + b"<script>",
        png[:40] + b"bad" + png[43:],
        _image("JPEG"),
        _image(pnginfo=compressed),
    ]:
        _reject(_binary("a.png", "image/png", data))
    for fmt in ["JPEG", "WEBP"]:
        _reject(_binary(f"a.{fmt.lower()}", f"image/{fmt.lower()}", _image(fmt)[:-10]))
    for encoding in ["base64", "png-base64"]:
        _reject(_binary("a.pdf", "application/pdf", b"%PDF-1.7\n/OpenAction", encoding))
    for body in ["***", "AQ", "AAA=", base64.b64encode(png).decode() + "\n"]:
        _reject(_result("a.png", "image/png", body, "base64"))


def _result(name="a.txt", mime="text/plain", body="private", encoding="utf-8"):
    return {
        "status": 200,
        "download": {"filename": name, "content_type": mime, "encoding": encoding},
        "body": body,
    }


def _binary(name, mime, data, encoding="base64"):
    return _result(name, mime, base64.b64encode(data).decode(), encoding)


def _image(fmt="PNG", size=(32, 24), **options):
    output = io.BytesIO()
    Image.new("RGB", size, "blue").save(output, fmt, **options)
    return output.getvalue()


def _reject(result, limit=_MAX_BYTES):
    with pytest.raises(HTTPException) as exc:
        _download_response(result, limit)
    assert exc.value.status_code == 500
    assert exc.value.detail == "Invalid WASM download response."
