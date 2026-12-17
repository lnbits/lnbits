"""Install the pinned releases together through the live development registry."""

import asyncio
import json
import os
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

REGISTRY = (
    "https://raw.githubusercontent.com/lnbits/lnbits-extensions-wasm/"
    "main/extensions-dev.json"
)
RELEASES = json.loads(Path(__file__).with_name("releases.json").read_text())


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
        for pin in RELEASES:
            await _install(api, pin)

        # Check every route again with all extensions active in the same app.
        for pin in RELEASES:
            ext_id = pin["id"]
            prefix = f"/api/v1/ext/{ext_id}"
            frame = await api.post(
                f"{prefix}/_ui/frame", json={"path": f"/ext/{ext_id}"}
            )
            if frame.raise_for_status().json()["extension"]["id"] != ext_id:
                raise RuntimeError(f"Unexpected UI for {ext_id}")
            (await api.get(prefix + pin["probe"])).raise_for_status().json()
            print(f"Active: {ext_id}")


async def _install(api: httpx.AsyncClient, pin: dict[str, str]) -> None:
    ext_id, version = pin["id"], pin["version"]
    manager = "/api/v1/extension"
    print(f"Installing {ext_id} {version}")
    response = await api.get(f"{manager}/{ext_id}/releases")
    releases = [
        r
        for r in response.raise_for_status().json()
        if r["source_repo"] == REGISTRY and r["version"] == version
    ]
    if len(releases) != 1 or releases[0]["hash"] != pin["sha256"]:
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
