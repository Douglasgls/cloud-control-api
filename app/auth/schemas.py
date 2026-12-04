from pydantic import BaseModel


class TokenPayload(BaseModel):
    sub: str
    type: str
    jti: str | None = None
    exp: int | float | None = None


class AgentTokenPayload(TokenPayload):
    environment_id: str
    user_id: int
