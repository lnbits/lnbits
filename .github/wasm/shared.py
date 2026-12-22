"""Install the selected releases together through the live development registry."""

import asyncio
import json
import os
import secrets
import socket
from tempfile import TemporaryDirectory

import httpx
import uvicorn
from playwright.async_api import async_playwright
from release_matrix import PROBES, REGISTRY, release_matrix


async def main(data: str) -> None:
    # Configure the disposable instance before LNbits reads its settings.
    os.environ.update(
        HOST="127.0.0.1",
        LNBITS_BACKEND_WALLET_CLASS="FakeWallet",
        LNBITS_DATABASE_URL="",
        LNBITS_DATA_FOLDER=data,
        LNBITS_EXTENSIONS_PATH=data,
        LNBITS_WASM_EXTENSIONS_PATH=f"{data}/wasm_extensions",
        LNBITS_EXTENSIONS_DEFAULT_INSTALL="[]",
        LNBITS_EXTENSIONS_MANIFESTS="[]",
        LNBITS_WASM_EXTENSIONS_MANIFESTS=json.dumps([REGISTRY]),
        LNBITS_ADMIN_UI="true",
        LNBITS_ENABLE_LOG_TO_FILE="false",
    )
    from lnbits.app import create_app
    from lnbits.settings import settings

    if settings.lnbits_backend_wallet_class != "FakeWallet":
        raise RuntimeError("Shared installation requires FakeWallet")
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as api,
    ):
        password = secrets.token_hex(24)
        login = await api.put(
            "/api/v1/auth/first_install",
            json={
                "username": "tester",
                "password": password,
                "password_repeat": password,
                "first_install_token": "",
            },
        )
        token = login.raise_for_status().json()["access_token"]
        api.headers["Authorization"] = f"Bearer {token}"
        entries = _select_entries(await release_matrix())
        failures = []
        installed = []
        for entry in entries:
            try:
                await _install(api, entry)
                installed.append(entry["id"])
            except Exception as exc:
                failures.append(entry["id"])
                print(f"::error::{entry['id']} installation: {exc}")

        failures.extend(await _check_installed(app, api, login, installed))
        if failures:
            raise RuntimeError(f"Failed releases: {failures}")


def _select_entries(entries):
    only = os.getenv("ONLY_EXTENSION")
    if only:
        entries = [entry for entry in entries if entry["id"] == only]
        if not entries:
            raise RuntimeError(f"No compatible release for {only}")
    else:
        index = int(os.getenv("SHARD", "0"))
        entries = entries[index :: int(os.getenv("SHARDS", "1"))]

    return entries


async def _check_installed(app, api, login, installed):
    failures = []
    # Exercise the existing frame and API checks with all installs active.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("LNbits stopped before startup")
                await asyncio.sleep(0.05)
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch()
                context = await browser.new_context(base_url=base)
                await context.add_cookies(
                    [
                        {"name": name, "value": value, "url": base}
                        for name, value in login.cookies.items()
                    ]
                )
                for ext_id in installed:
                    try:
                        await _probe(api, context, ext_id)
                    except Exception as exc:
                        failures.append(ext_id)
                        print(f"::error::{ext_id} smoke check: {exc}")
                await browser.close()
        finally:
            server.should_exit = True
            await task
    return failures


async def _probe(api, context, ext_id: str) -> None:
    prefix = f"/api/v1/ext/{ext_id}"
    path = f"/ext/{ext_id}"
    frame = await api.post(f"{prefix}/_ui/frame", json={"path": path})
    if frame.raise_for_status().json()["extension"]["id"] != ext_id:
        raise RuntimeError(f"Unexpected UI for {ext_id}")
    (await api.get(prefix + PROBES[ext_id])).raise_for_status().json()
    page = await context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        await page.goto(path, wait_until="domcontentloaded")
        iframe = page.frame_locator(f'iframe[src*="/ext-frame/{ext_id}/"]')
        await iframe.locator("body").wait_for(state="visible", timeout=15000)
        if errors:
            raise RuntimeError(f"JavaScript errors: {errors}")
        print(f"Active: {ext_id}")
    finally:
        await page.close()


async def _install(api: httpx.AsyncClient, entry: dict[str, str]) -> None:
    ext_id, version = entry["id"], entry["version"]
    manager = "/api/v1/extension"
    print(f"Installing {ext_id} {version}")
    response = await api.get(f"{manager}/{ext_id}/releases")
    releases = [
        r
        for r in response.raise_for_status().json()
        if r["source_repo"] == REGISTRY and r["version"] == version
    ]
    if (
        len(releases) != 1
        or releases[0]["hash"] != entry["sha256"]
        or releases[0]["archive"] != entry["archive"]
    ):
        raise RuntimeError(f"Missing or changed release for {ext_id} {version}")
    release = releases[0]
    if release["extension_type"] != "wasm":
        raise RuntimeError(f"Expected a WASM release for {ext_id}")
    installed = await api.post(
        manager,
        json={
            "ext_id": ext_id,
            "source_repo": REGISTRY,
            "archive": release["archive"],
            "version": version,
            "permissions": release["permissions"],
        },
    )
    installed.raise_for_status()
    (await api.put(f"{manager}/{ext_id}/enable")).raise_for_status()


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        asyncio.run(main(folder))
