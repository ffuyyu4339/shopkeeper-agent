from pydantic import BaseModel


class MeSchema(BaseModel):
    subject: str
    tenant_id: str
    roles: list[str]
    scopes: list[str]
    auth_method: str
