from fastapi import APIRouter, HTTPException, Request, WebSocket, status
from fastapi.responses import JSONResponse

from lnbits.core.crud import get_installed_extension
from lnbits.core.services.extensions import WasmInvocationCapacityError
from lnbits.core.wasm_ext.api.inbound_websockets import inbound_websockets
from lnbits.core.wasm_ext.api.websockets import wasm_extension_websocket_hub

from ..services import websocket_manager

websocket_router = APIRouter(prefix="/api/v1/ws", tags=["Websocket"])
extension_websocket_router = APIRouter(
    prefix="/api/v1/ext/ws",
    tags=["Extension Websocket"],
)


@websocket_router.websocket("/{item_id}")
async def websocket_connect(websocket: WebSocket, item_id: str) -> None:
    conn = await websocket_manager.connect(item_id, websocket)
    await websocket_manager.listen(conn)


@websocket_router.websocket("/ext/{ext_id}")
@websocket_router.websocket("/ext/{ext_id}/{token}")
async def wasm_websocket_client(websocket: WebSocket, ext_id: str) -> None:
    await inbound_websockets.serve(ext_id, websocket)


@websocket_router.get("/ext/{ext_id}/{token}", include_in_schema=False)
@websocket_router.get("/ext/{ext_id}", include_in_schema=False)
async def wasm_websocket_information(request: Request, ext_id: str):
    token = request.path_params.get("token")
    media_type = inbound_websockets.info_media_type(ext_id)
    if not media_type:
        if token is None:
            # Preserve the existing two-segment HTTP broadcast route.
            return await websocket_update_get("ext", ext_id)
        raise HTTPException(404)
    try:
        document = await inbound_websockets.information(ext_id, token)
    except WasmInvocationCapacityError as exc:
        raise HTTPException(503) from exc
    except PermissionError:
        document = None
    if document is None:
        raise HTTPException(404)
    return JSONResponse(
        document,
        media_type=media_type,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, OPTIONS",
            "Access-Control-Allow-Headers": "Accept",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@extension_websocket_router.websocket("/{ext_id}/{item_id}")
async def extension_websocket_connect(
    websocket: WebSocket,
    ext_id: str,
    item_id: str,
) -> None:
    installed_ext = await get_installed_extension(ext_id)
    installed_permission_ids = (
        {permission.id for permission in installed_ext.permissions or []}
        if installed_ext
        else set()
    )
    if (
        not installed_ext
        or not installed_ext.active
        or not installed_ext.is_wasm
        or "websocket.subscribe" not in installed_permission_ids
    ):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        conn = await wasm_extension_websocket_hub.connect(ext_id, item_id, websocket)
    except ValueError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await wasm_extension_websocket_hub.listen(conn)


@websocket_router.post("/{item_id}")
async def websocket_update_post(item_id: str, data: str):
    try:
        await websocket_manager.send(item_id, data)
        return {"sent": True, "data": data}
    except Exception:
        return {"sent": False, "data": data}


@websocket_router.get("/{item_id}/{data}")
async def websocket_update_get(item_id: str, data: str):
    try:
        await websocket_manager.send(item_id, data)
        return {"sent": True, "data": data}
    except Exception:
        return {"sent": False, "data": data}
