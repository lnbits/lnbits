"""Resolve the extension suites against LNbits' development registry."""

import asyncio
import json
import re
from pathlib import Path

REGISTRY = (
    "https://raw.githubusercontent.com/lnbits/lnbits-extensions-wasm/"
    "main/extensions-dev.json"
)
PROBES = json.loads(Path(__file__).with_name("probes.json").read_text())


async def release_matrix() -> list[dict[str, str]]:
    # The shared job must configure its disposable instance before importing LNbits.
    from lnbits.core.models.extensions import InstallableExtension

    manifest = await InstallableExtension.fetch_manifest(REGISTRY)
    if not PROBES:
        raise ValueError("No WASM extension probes configured")
    matrix = []
    for ext_id in PROBES:
        matches = [
            entry
            for entry in manifest.extensions
            if entry.id == ext_id and entry.is_version_compatible()
        ]
        if len(matches) != 1:
            raise ValueError(
                f"Expected one compatible release for {ext_id}, found {len(matches)}"
            )
        release = matches[0]
        tag = f"v{release.version}"
        repo = release.repo
        assets = f"{repo}/releases/download/{tag}/"
        # The runner executes test code from this tag. Only allow the selected
        # LNbits repository and its own release assets.
        if (
            release.extension_type != "wasm"
            or repo != f"https://github.com/lnbits/{ext_id}"
            or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?", tag)
            or release.html_url != f"{repo}/releases/tag/{tag}"
            or not re.fullmatch(
                re.escape(assets) + r"[A-Za-z0-9._-]+\.zip", release.archive
            )
            or not re.fullmatch(r"[a-f0-9]{64}", release.hash)
        ):
            raise ValueError(f"Invalid WASM release metadata for {ext_id} {tag}")
        matrix.append(
            {
                "id": ext_id,
                "repository": repo.removeprefix("https://github.com/"),
                "tag": tag,
                "version": release.version,
                "archive": release.archive,
                "sha256": release.hash,
            }
        )
    return matrix


if __name__ == "__main__":
    print(json.dumps(asyncio.run(release_matrix())))
