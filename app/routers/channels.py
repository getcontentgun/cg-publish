from dataclasses import asdict

from fastapi import APIRouter, Request

from app.auth import CurrentTenant
from app.store import Store

router = APIRouter()


@router.get("/v1/channels")
async def list_channels(request: Request, tenant: CurrentTenant) -> dict:
    store: Store = request.app.state.store
    connection = store.connection(tenant.name)
    channels = () if connection is None else connection.channels
    return {"ok": True, "channels": [asdict(channel) for channel in channels]}
