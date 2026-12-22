"""Resolve the extension suites against LNbits' development registry."""

import asyncio
import json
import os
import re
from pathlib import Path

from packaging.version import Version

REGISTRY = (
    "https://raw.githubusercontent.com/lnbits/lnbits-extensions-wasm/"
    f"{os.environ.get('REGISTRY_REF', 'main')}/extensions-dev.json"
)
PROBES = json.loads(Path(__file__).with_name("probes.json").read_text())


# Only these reviewed repository names may supply executable host tests.
PR_SUITES = {"lndecode", "nostrnames", "hashlottery"}
HOST_SUITES = {
    "autoforward",
    "bleskatm",
    "checkout",
    "cointoss",
    "delivery",
    "dnsshop",
    "fossaatm",
    "hashlottery",
    "livepad",
    "liverooms",
    "lndecode",
    "marketstalls",
    "nostrnames",
    "offlinepay",
    "offlinepos",
    "opentabs",
    "orderdesk",
    "paygate",
    "paylinks",
    "paysplit",
    "pos",
    "remotesigner",
    "reviews",
    "satpool",
    "satroll",
    "sellsats",
    "songqueue",
    "stockmanager",
    "streamnotify",
    "switchboard",
    "tapcards",
    "taskboard",
    "ticketdesk",
    "timeslots",
    "trackshop",
    "twentyone",
    "wallet_sweep",
    "withdrawlinks",
}


def select_releases(entries):
    latest = {}
    for entry in entries:
        if entry.extension_type != "wasm" or not entry.is_version_compatible():
            continue
        previous = latest.get(entry.id)
        if previous is None or Version(entry.version) > Version(previous.version):
            latest[entry.id] = entry
        elif Version(entry.version) == Version(previous.version):
            raise ValueError(f"Duplicate compatible release for {entry.id}")
    if not latest:
        raise ValueError("No compatible WASM releases")
    missing = latest.keys() - PROBES.keys()
    if missing:
        raise ValueError(f"Add API probes for {sorted(missing)} in probes.json")
    return [latest[key] for key in sorted(latest)]


async def release_matrix() -> list[dict[str, str]]:
    # The shared job must configure its disposable instance before importing LNbits.
    from lnbits.core.models.extensions import InstallableExtension

    manifest = await InstallableExtension.fetch_manifest(REGISTRY)
    matrix = []
    for release in select_releases(manifest.extensions):
        ext_id = release.id
        repository = "nostr-tipbot" if ext_id == "nostrtipbot" else ext_id
        tag = f"v{release.version}"
        repo = release.repo
        assets = f"{repo}/releases/download/{tag}/"
        # The runner executes test code from this tag. Only allow the selected
        # LNbits repository and its own release assets.
        if (
            not re.fullmatch(r"[a-z0-9_]+", ext_id)
            or repo != f"https://github.com/lnbits/{repository}"
            or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?", tag)
            or release.html_url != f"{repo}/releases/tag/{tag}"
            or (
                release.archive != f"{repo}/archive/refs/tags/{tag}.zip"
                and not re.fullmatch(
                    re.escape(assets) + r"[A-Za-z0-9._-]+\.zip", release.archive
                )
            )
            or not re.fullmatch(r"[a-f0-9]{64}", release.hash)
        ):
            raise ValueError(f"Invalid WASM release metadata for {ext_id} {tag}")
        matrix.append(
            {
                "id": ext_id,
                "suite": "host" if ext_id in HOST_SUITES else "shared",
                "repository": repo.removeprefix("https://github.com/"),
                "tag": tag,
                "version": release.version,
                "archive": release.archive,
                "sha256": release.hash,
            }
        )
    return matrix


if __name__ == "__main__":
    releases = asyncio.run(release_matrix())
    if os.environ.get("FULL") == "false":
        releases = [entry for entry in releases if entry["id"] in PR_SUITES]
    print(json.dumps(releases))
