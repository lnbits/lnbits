import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlparse

import httpx
import jwt
import shortuuid
from anyio.from_thread import start_blocking_portal
from fastapi.routing import APIRoute
from loguru import logger
from packaging import version
from pydantic import HttpUrl, TypeAdapter, ValidationError
from random_username.generate import generate_username  # type: ignore[import-untyped]
from starlette.templating import Jinja2Templates
from typing_extensions import override

from lnbits.settings import ASSET_CACHE_KEY, AdminUISettings, UserUISettings, settings
from lnbits.utils.crypto import AESCipher
from lnbits.utils.exchange_rates import currencies
from lnbits.utils.network import is_global_address

from .db import FilterModel

_DNS_LABEL_REGEX = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def generate_ln_address() -> str:
    return generate_username(1)[0].lower()


def get_public_lightning_address_domain(base_url: str) -> str | None:
    """Return the public host and any non-default port for a Lightning address."""
    try:
        url = HttpUrl(base_url)
    except ValidationError:
        return None
    host = (url.host or "").rstrip(".")
    if not is_public_host(host.strip("[]")):
        return None

    default_port = 443 if url.scheme == "https" else 80
    return f"{host}:{url.port}" if url.port != default_port else host


def is_public_host(host: str) -> bool:
    """Check a parsed hostname or IP literal without resolving DNS."""
    try:
        address = ip_address(host)
    except ValueError:
        return (
            "." in host
            and len(host) <= 253
            and not host.endswith((".localhost", ".local", ".home.arpa"))
            and all(_DNS_LABEL_REGEX.fullmatch(label) for label in host.split("."))
        )
    return is_global_address(address)


def get_db_vendor_name():
    db_url = settings.lnbits_database_url
    return (
        "PostgreSQL"
        if db_url and db_url.startswith("postgres://")
        else (
            "CockroachDB"
            if db_url and db_url.startswith("cockroachdb://")
            else "SQLite"
        )
    )


def urlsafe_short_hash() -> str:
    return shortuuid.uuid()


def url_for(endpoint: str, external: bool | None = False, **params: Any) -> str:
    base = f"http://{settings.host}:{settings.port}" if external else ""
    url_params = "?"
    for key, value in params.items():
        url_params += f"{key}={value}&"
    url = f"{base}{endpoint}{url_params}"
    return url


def static_url_for(static: str, path: str) -> str:
    return f"/{static}/{path}?v={ASSET_CACHE_KEY}"


class _ExtensionTemplates(Jinja2Templates):
    @override
    def TemplateResponse(self, *args: Any, **kwargs: Any):
        # Older extensions pass the request in the template context.
        if (args and isinstance(args[0], str)) or (
            not args and "request" not in kwargs
        ):
            context = args[1] if len(args) > 1 else kwargs.get("context", {})
            if "request" not in context:
                raise ValueError('context must include a "request" key')
            args = (context["request"], *args)
        request = args[0] if args else kwargs["request"]
        context = args[2] if len(args) > 2 else kwargs.get("context")
        if not context or not context.get("user"):
            return super().TemplateResponse(*args, **kwargs)

        # Never derive privileges from a template's user JSON or mutate shared globals.
        role = getattr(request.state, "ui_role", None)
        if not context.get("public") and role in ("user", "admin"):
            ui = settings.to_public().model_dump(by_alias=True)
            ui.update(UserUISettings.from_settings(settings).model_dump(by_alias=True))
            if role == "admin":
                ui.update(
                    AdminUISettings.from_settings(settings).model_dump(by_alias=True)
                )
            context = {**context, "SETTINGS": ui}
            if len(args) > 2:
                args = (*args[:2], context, *args[3:])
            else:
                kwargs["context"] = context

        response = super().TemplateResponse(*args, **kwargs)
        response.headers["Cache-Control"] = "private, no-store"
        return response


def template_renderer(additional_folders: list | None = None) -> _ExtensionTemplates:
    folders = ["lnbits/templates"]

    if additional_folders:
        additional_folders += [
            Path(settings.lnbits_extensions_path, "extensions", f)
            for f in additional_folders
        ]
        folders.extend(additional_folders)
    t = _ExtensionTemplates(directory=folders)
    # Core and extensions also render HTML from files with a .vue suffix.
    t.env.autoescape = True
    t.env.globals.update(core_template_context())
    return t


def core_template_context() -> dict[str, Any]:
    if settings.bundle_assets:
        assets = {
            "js": ["bundle.min.js"],
            "css": ["bundle.min.css"],
            "components": ["bundle-components.min.js"],
        }
    else:
        vendor_filepath = Path(settings.lnbits_path, "static", "vendor.json")
        with open(vendor_filepath) as vendor_file:
            assets = json.load(vendor_file)

    return {
        "static_url_for": static_url_for,
        "normalize_path": normalize_path,
        "SITE_TITLE": settings.lnbits_site_title,
        "LNBITS_APPLE_TOUCH_ICON": settings.lnbits_apple_touch_icon,
        "SETTINGS": settings.to_public().model_dump(by_alias=True),
        "CURRENCIES": list(currencies.keys()),
        "INCLUDED_JS": assets["js"],
        "INCLUDED_CSS": assets["css"],
        "INCLUDED_COMPONENTS": assets["components"],
        # Backwards compatibility for extensions (tpos).
        "LNBITS_DENOMINATION": settings.lnbits_denomination,
    }


def get_current_extension_name() -> str:
    """
    DEPRECATED: Use the repo name instead, will be removed in the future
    before: `register_invoice_listener(invoice_queue, get_current_extension_name())`
    after: `register_invoice_listener(invoice_queue, "my-extension")`

    Returns the name of the extension that calls this method.
    """
    import inspect
    import json
    import os

    callee_filepath = inspect.stack()[1].filename
    callee_dirname, _ = os.path.split(callee_filepath)

    path = os.path.normpath(callee_dirname)
    extension_director_name = path.split(os.sep)[-1]
    try:
        config_path = os.path.join(callee_dirname, "config.json")
        with open(config_path) as json_file:
            config = json.load(json_file)
        ext_name = config["name"]
    except Exception:
        ext_name = extension_director_name
    return ext_name


def generate_filter_params_openapi(model: type[FilterModel], keep_optional=False):
    """
    Generate openapi documentation for Filters. This is intended to be used along
    parse_filters (see example)
    :param model: Filter model
    :param keep_optional: If false, all parameters will be optional,
    otherwise inferred from model
    """
    params = []
    for name, field in model.model_fields.items():
        schema = TypeAdapter(field.rebuild_annotation()).json_schema()

        description = "Supports Filtering"
        if hasattr(model, "__search_fields__") and name in model.__search_fields__:
            description += ". Supports Search"

        parameter = {
            "name": field.alias or name,
            "in": "query",
            "required": field.is_required() if keep_optional else False,
            "schema": schema,
            "description": description,
        }
        params.append(parameter)

    return {
        "parameters": params,
    }


def is_valid_email_address(email: str) -> bool:
    email_regex = r"[A-Za-z0-9\._%+-]+@[A-Za-z0-9\.-]+\.[A-Za-z]{2,63}"
    return re.fullmatch(email_regex, email) is not None


def is_valid_username(username: str) -> bool:
    username_regex = r"(?=[a-zA-Z0-9._]{2,20}$)(?!.*[_.]{2})[^_.].*[^_.]"
    return re.fullmatch(username_regex, username) is not None


def is_valid_label(label: str) -> bool:
    label_regex = r"([A-Za-z0-9 ._-]{1,100}$)"
    return re.fullmatch(label_regex, label) is not None


def is_valid_external_id(external_id: str) -> bool:
    if len(external_id) > 256:
        return False
    if " " in external_id or "\n" in external_id:
        return False
    return True


def is_valid_pubkey(pubkey: str) -> bool:
    if len(pubkey) != 64:
        return False
    try:
        int(pubkey, 16)
        return True
    except Exception as _:
        return False


def create_access_token(data: dict, token_expire_minutes: int | None = None) -> str:
    minutes = token_expire_minutes or settings.auth_token_expire_minutes
    expire = datetime.now(UTC) + timedelta(minutes=minutes)
    to_encode = {k: v for k, v in data.items() if v is not None}
    to_encode.update({"exp": expire})  # todo:check expiration
    return jwt.encode(to_encode, settings.auth_secret_key, "HS256")


def encrypt_internal_message(m: str | None = None, urlsafe: bool = False) -> str | None:
    """
    Encrypt message with the internal secret key

    Args:
        m: Message to encrypt
        urlsafe: Whether to use URL-safe base64 encoding
    """
    if not m:
        return None
    return AESCipher(key=settings.auth_secret_key).encrypt(m.encode(), urlsafe=urlsafe)


def decrypt_internal_message(m: str | None = None, urlsafe: bool = False) -> str | None:
    """
    Decrypt message with the internal secret key

    Args:
        m: Message to decrypt
        urlsafe: Whether the message uses URL-safe base64 encoding
    """
    if not m:
        return None
    return AESCipher(key=settings.auth_secret_key).decrypt(m, urlsafe=urlsafe)


def filter_dict_keys(data: dict, filter_keys: list[str] | None) -> dict:
    if not filter_keys:
        # return shallow clone of the dict even if there are no filters
        return {**data}
    return {key: data[key] for key in filter_keys if key in data}


def version_parse(v: str):
    """
    Wrapper for version.parse() that does not throw if the version is invalid.
    Instead it return the lowest possible version ("0.0.0")
    """
    try:
        # remove release candidate suffix
        v = v.split("-")[0].split("rc")[0]
        return version.parse(v)
    except Exception:
        return version.parse("0.0.0")


def is_lnbits_version_ok(
    min_lnbits_version: str | None, max_lnbits_version: str | None
) -> bool:
    if min_lnbits_version and (
        version_parse(min_lnbits_version) > version_parse(settings.version)
    ):
        return False
    if max_lnbits_version and (
        version_parse(max_lnbits_version) <= version_parse(settings.version)
    ):
        return False

    return True


def check_callback_url(url: str):
    u = urlparse(url)
    try:
        port = u.port
    except ValueError as exc:
        raise ValueError("Callback URL is not allowed.") from exc
    if (
        u.scheme not in {"http", "https"}
        or not u.hostname
        or u.username is not None
        or u.password is not None
    ):
        raise ValueError("Callback URL is not allowed.")

    host = u.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    origin = f"{u.scheme}://{host}"
    if port is not None:
        origin += f":{port}"

    if not settings.lnbits_callback_url_rules:
        # no rules, all valid callback urls are allowed
        return
    for rule in settings.lnbits_callback_url_rules:
        try:
            if re.fullmatch(rule, origin) is not None:
                return
        except re.error:
            logger.debug(f"Invalid regex rule: '{rule}'. ")
            continue
    raise ValueError(
        f"Callback URL origin '{origin}' is not allowed. "
        "Please check your admin settings."
    )


def download_url(url: str, save_path: Path) -> None:
    """Keep synchronous extension callers on the same checked download path."""
    with start_blocking_portal() as portal:
        portal.call(download_url_async, url, save_path)


async def download_url_async(url: str, save_path: Path) -> None:
    # SafeHttpClient also uses this module's check_callback_url.
    from lnbits.utils.safe_http import SafeHttpClient

    limit_mb = settings.lnbits_max_extension_archive_size_mb
    limit_bytes = limit_mb * 1024 * 1024
    with TemporaryDirectory(dir=save_path.parent) as tmp_dir:
        partial = Path(tmp_dir, save_path.name)
        async with (
            SafeHttpClient(
                timeout=60, apply_callback_rules=False, follow_redirects=True
            ) as client,
            client.stream(
                "GET", url, headers={"Accept-Encoding": "identity"}
            ) as response,
        ):
            if not response.is_success:
                raise ValueError(
                    f"Archive download returned HTTP {response.status_code}"
                )
            with partial.open("wb") as out_file:
                size = 0
                chunks = response.aiter_raw(chunk_size=64 * 1024)
                while settings.lnbits_running:
                    try:
                        chunk = await anext(chunks, None)
                    except httpx.RemoteProtocolError as exc:
                        raise OSError("Incomplete extension archive download.") from exc
                    if chunk is None:
                        break
                    size += len(chunk)
                    if size > limit_bytes:
                        raise ValueError(f"Extension archive exceeds {limit_mb} MB")
                    await asyncio.to_thread(out_file.write, chunk)
                else:
                    raise RuntimeError(
                        "Extension archive download stopped at shutdown."
                    )
        partial.replace(save_path)


def file_hash(filename):
    h = hashlib.sha256()
    b = bytearray(128 * 1024)
    mv = memoryview(b)
    with open(filename, "rb", buffering=0) as f:
        while n := f.readinto(mv):
            h.update(mv[:n])
    return h.hexdigest()


def get_api_routes(routes: list) -> dict[str, str]:
    data = {}
    for route in routes:
        if not isinstance(route, APIRoute):
            continue
        segments = route.path.split("/")
        if len(segments) < 3:
            continue
        if "/".join(segments[1:3]) == "api/v1":
            data["/".join(segments[0:4])] = segments[3].capitalize()
        elif "/".join(segments[2:4]) == "api/v1":
            data["/".join(segments[0:4])] = segments[1].capitalize()

    return data


def path_segments(path: str) -> list[str]:
    path = path.strip("/")
    return path.split("/")


def normalize_path(path: str | None) -> str:
    path = path or ""
    return "/" + "/".join(path_segments(path))


def normalize_endpoint(endpoint: str, add_proto=True) -> str:
    endpoint = endpoint[:-1] if endpoint.endswith("/") else endpoint
    if add_proto:
        if endpoint.startswith("ws://") or endpoint.startswith("wss://"):
            return endpoint
        endpoint = (
            f"https://{endpoint}" if not endpoint.startswith("http") else endpoint
        )
    return endpoint


def sha256s(value: str) -> str:
    """
    SHA256 applied on a string value.
    Returns the hex as a string.
    """
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def daystart_timestamp(dt: datetime | None = None) -> int:
    """
    Returns the timestamp of the start of the day for the given
    datetime (or now in UTC if not provided).
    """
    dt = dt or datetime.now(UTC)
    day_start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(day_start.timestamp())
