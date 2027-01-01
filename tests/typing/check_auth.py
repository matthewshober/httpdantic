from pydantic import BaseModel
from typing_extensions import override

from httpdantic import BaseRequest, post
from httpdantic.auth import RefreshingTokenAuth, Token, TokenFlow, fetch


class Tokens(BaseModel):
    access_token: str
    expires_in: float


@post("/oauth/token", auth=None)
class GetToken(BaseRequest[Tokens]):
    client_id: str


class ClientCredentials(RefreshingTokenAuth):
    @override
    def fetch_token(self, previous: Token | None) -> TokenFlow:
        tokens = yield from fetch(GetToken(client_id="id"))
        return Token(tokens.access_token, expires_in=tokens.expires_in)


class ReturnsTheModel(RefreshingTokenAuth):
    @override
    def fetch_token(self, previous: Token | None) -> TokenFlow:
        tokens = yield from fetch(GetToken(client_id="id"))
        return tokens  # type: ignore[return-value]  # pyright: ignore[reportReturnType]  # ty: ignore[invalid-explicit-return]


ClientCredentials()
RefreshingTokenAuth()  # type: ignore[abstract]  # pyright: ignore[reportAbstractUsage]  # ty: ignore[abstract-class-instantiation]
