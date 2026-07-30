from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.dependencies import get_authorized_access
from app.api.schemas.me_schema import MeSchema
from app.security.authorization import AuthorizedAccess

me_router = APIRouter(tags=["identity"])


@me_router.get("/api/me", response_model=MeSchema)
async def get_me(
    access: Annotated[AuthorizedAccess, Depends(get_authorized_access)],
) -> MeSchema:
    principal = access.principal
    return MeSchema(
        subject=principal.subject,
        tenant_id=principal.tenant_id,
        roles=list(principal.roles),
        scopes=sorted(principal.scopes),
        auth_method=principal.auth_method,
    )
