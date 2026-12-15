from dataclasses import dataclass
from starlette.requests import Request


@dataclass
class HTTPAuthorizationCredentials:
    scheme: str
    credentials: str


class HTTPBearer:
    def __init__(self, auto_error=True):
        self.auto_error = auto_error

    async def __call__(self, request: Request):
        h = request.headers.get("authorization") or ""
        esquema, _, cred = h.partition(" ")
        if esquema.lower() != "bearer" or not cred:
            return None
        return HTTPAuthorizationCredentials(esquema, cred)
