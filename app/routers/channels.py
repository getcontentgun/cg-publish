import asyncio
from dataclasses import asdict

from fastapi import APIRouter, Request

from app.accounts import Accounts, NotPossible
from app.auth import CurrentTenant
from app.channel import ChannelError
from app.crypto import SealError
from app.errors import ApiError
from app.store import TIKTOK, Store

router = APIRouter()

# The remote MCP server waits 30 seconds for the answer.
TIMEOUT_S = 20.0


@router.get("/v1/channels")
async def list_channels(request: Request, tenant: CurrentTenant) -> dict:
    store: Store = request.app.state.store
    return {"ok": True, "channels": [asdict(channel) for channel in store.channels(tenant.name)]}


@router.get("/v1/channels/tiktok")
async def describe_tiktok(request: Request, tenant: CurrentTenant) -> dict:
    """What the account may publish right now, which its owner decides in the app of TikTok."""
    accounts: Accounts = request.app.state.accounts
    store: Store = request.app.state.store
    connected = {channel.channel: channel for channel in store.channels(tenant.name)}
    try:
        async with asyncio.timeout(TIMEOUT_S):
            account = await accounts.open(tenant.name, TIKTOK)
            limits = await account.limits()
    except TimeoutError:
        raise ApiError(502, "TikTok did not answer in time.") from None
    except NotPossible as error:
        raise ApiError(404, str(error)) from None
    except (SealError, ChannelError) as error:
        raise ApiError(502, str(error)) from None
    return {"ok": True, "channel": asdict(connected[TIKTOK]) | asdict(limits)}
