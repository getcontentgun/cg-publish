from fastapi import APIRouter, Request, Response

from app.errors import ApiError
from app.feed import PAST_S, calendar
from app.store import CANCELLED, Store

router = APIRouter()

# The URL itself is the secret, so any page that knows it may read the calendar.
HEADERS = {"Access-Control-Allow-Origin": "*", "Cache-Control": "private, max-age=300"}


@router.api_route("/c/{token}.ics", methods=["GET", "HEAD"])
async def get_calendar(request: Request, token: str) -> Response:
    store: Store = request.app.state.store
    name = store.tenant_of_feed(token)
    tenant = None if name is None else request.app.state.tenants.find(name)
    if tenant is None or not tenant.publish:
        raise ApiError(404, "Not found.")
    connection = store.connection(tenant.name)
    since = int(request.app.state.clock()) - PAST_S
    posts = [
        post
        for post in store.posts(tenant.name, since=since)
        if any(target.status != CANCELLED for target in post.targets)
    ]
    title = "ContentGun" if connection is None else f"ContentGun: {connection.page_name}"
    return Response(calendar(title, posts), media_type="text/calendar", headers=HEADERS)
