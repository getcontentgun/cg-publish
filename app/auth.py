from typing import Annotated

from fastapi import Depends, Header, Request

from app.errors import ApiError
from app.tenants import Internal, Tenant, Tenants

TENANT_HEADER = "X-Contentgun-Tenant"
UNAUTHORIZED_HEADERS = {"WWW-Authenticate": "Bearer"}
NOT_ENABLED = "Publishing is not enabled for this tenant."


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise ApiError(401, "Unauthorized.", UNAUTHORIZED_HEADERS)
    presented = authorization[len("Bearer ") :].strip()
    if not presented:
        raise ApiError(401, "Unauthorized.", UNAUTHORIZED_HEADERS)
    return presented


def enabled(tenant: Tenant | None) -> Tenant:
    if tenant is None or not tenant.publish:
        raise ApiError(403, NOT_ENABLED)
    return tenant


async def current_tenant(
    request: Request,
    authorization: str | None = Header(default=None),
    tenant_header: str | None = Header(default=None, alias=TENANT_HEADER),
) -> Tenant:
    tenants: Tenants = request.app.state.tenants
    match = tenants.authenticate(_bearer(authorization))
    if match is None:
        raise ApiError(401, "Unauthorized.", UNAUTHORIZED_HEADERS)
    if match is not Internal.ACCESS:
        return enabled(match)

    name = (tenant_header or "").strip()
    if not name:
        raise ApiError(400, f"The internal key needs the header {TENANT_HEADER}.")
    tenant = tenants.find(name)
    if tenant is None:
        raise ApiError(400, f"The header {TENANT_HEADER} names no known tenant.")
    return enabled(tenant)


CurrentTenant = Annotated[Tenant, Depends(current_tenant)]
