from lnbits.core.db import db
from lnbits.core.models.assets import Asset, AssetFilters, AssetInfo
from lnbits.db import Connection, Filters, Page

_METADATA = "id, ext_id, mime_type, name, size_bytes, is_public, created_at"
_INFO = _METADATA + ", thumbnail_base64"


async def create_asset(
    entry: Asset,
    conn: Connection | None = None,
) -> None:
    await (conn or db).insert("assets", entry)


async def get_user_asset_info(
    user_id: str,
    asset_id: str,
    conn: Connection | None = None,
    *,
    ext_id: str | None = None,
) -> AssetInfo | None:
    where, values = _user_scope(user_id, asset_id, ext_id)
    return await (conn or db).fetchone(
        query=f"SELECT {_INFO} FROM assets WHERE {where}",  # noqa: S608
        values=values,
        model=AssetInfo,
    )


async def get_asset_info(
    asset_id: str, conn: Connection | None = None
) -> AssetInfo | None:
    return await (conn or db).fetchone(
        query=f"SELECT {_INFO} FROM assets WHERE id = :asset_id",  # noqa: S608
        values={"asset_id": asset_id},
        model=AssetInfo,
    )


async def get_user_asset(
    user_id: str,
    asset_id: str,
    conn: Connection | None = None,
    *,
    ext_id: str | None = None,
) -> Asset | None:
    where, values = _user_scope(user_id, asset_id, ext_id)
    return await (conn or db).fetchone(
        query=f"SELECT * FROM assets WHERE {where}",  # noqa: S608
        values=values,
        model=Asset,
    )


async def get_public_asset(
    asset_id: str,
    conn: Connection | None = None,
) -> Asset | None:
    return await (conn or db).fetchone(
        query="SELECT * from assets WHERE id = :asset_id AND is_public = true",
        values={"asset_id": asset_id},
        model=Asset,
    )


async def get_public_asset_info(
    asset_id: str,
    conn: Connection | None = None,
) -> AssetInfo | None:
    return await (conn or db).fetchone(
        query=f"SELECT {_INFO} FROM assets WHERE id = :asset_id AND is_public = true",  # noqa: S608
        values={"asset_id": asset_id},
        model=AssetInfo,
    )


async def update_user_asset_info(
    asset: AssetInfo,
    *,
    user_id: str | None = None,
    ext_id: str | None = None,
    conn: Connection | None = None,
) -> AssetInfo:
    # Core has already checked owner/admin access. Never rewrite provenance.
    if user_id is None:
        where, values = "id = :asset_id", {"asset_id": asset.id}
    else:
        where, values = _user_scope(user_id, asset.id, ext_id)
    await (conn or db).execute(
        f"UPDATE assets SET name = :name, is_public = :is_public WHERE {where}",  # noqa: S608
        {**values, "name": asset.name, "is_public": asset.is_public},
    )
    return asset


async def delete_user_asset(
    user_id: str,
    asset_id: str,
    conn: Connection | None = None,
    *,
    ext_id: str | None = None,
) -> bool:
    where, values = _user_scope(user_id, asset_id, ext_id)
    result = await (conn or db).execute(
        query=f"DELETE FROM assets WHERE {where}",  # noqa: S608
        values=values,
    )
    return result.rowcount > 0


async def get_user_assets(
    user_id: str,
    filters: Filters[AssetFilters] | None = None,
    conn: Connection | None = None,
    *,
    ext_id: str | None = None,
) -> Page[AssetInfo]:
    filters = filters or Filters()
    filters.sortby = filters.sortby or "created_at"
    where = ["user_id = :user_id"]
    values = {"user_id": user_id}
    if ext_id is not None:
        where.append("ext_id = :ext_id")
        values["ext_id"] = ext_id
    fields = _METADATA if ext_id is not None else _INFO
    return await (conn or db).fetch_page(
        query=f"SELECT {fields} FROM assets",  # noqa: S608
        where=where,
        values=values,
        filters=filters,
        model=AssetInfo,
        table_name="assets",
    )


async def get_user_assets_count(user_id: str, conn: Connection | None = None) -> int:
    result = await (conn or db).execute(
        query="SELECT COUNT(*) as count FROM assets WHERE user_id = :user_id",
        values={"user_id": user_id},
    )
    row = result.mappings().first()
    return row.get("count", 0)


def _user_scope(
    user_id: str, asset_id: str, ext_id: str | None
) -> tuple[str, dict[str, str]]:
    where = "id = :asset_id AND user_id = :user_id"
    values = {"asset_id": asset_id, "user_id": user_id}
    if ext_id is not None:
        where += " AND ext_id = :ext_id"
        values["ext_id"] = ext_id
    return where, values
