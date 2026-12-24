# ========================================================================== #
#                                                                            #
#    KVMD - The main PiKVM daemon.                                           #
#                                                                            #
#    Copyright (C) 2018-2024  Maxim Devaev <mdevaev@gmail.com>               #
#                                                                            #
#    This program is free software: you can redistribute it and/or modify    #
#    it under the terms of the GNU General Public License as published by    #
#    the Free Software Foundation, either version 3 of the License, or       #
#    (at your option) any later version.                                     #
#                                                                            #
#    This program is distributed in the hope that it will be useful,         #
#    but WITHOUT ANY WARRANTY; without even the implied warranty of          #
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the           #
#    GNU General Public License for more details.                            #
#                                                                            #
#    You should have received a copy of the GNU General Public License       #
#    along with this program.  If not, see <https://www.gnu.org/licenses/>.  #
#                                                                            #
# ========================================================================== #


import base64

from typing import Any

from aiohttp.web import Request
from aiohttp.web import Response
from aiohttp.web import HTTPFound
from aiohttp.web import HTTPNotFound
from yarl import URL

from ....htserver import UnauthorizedError
from ....htserver import ForbiddenError
from ....htserver import HttpExposed
from ....htserver import exposed_http
from ....htserver import set_cookies
from ....htserver import make_json_response
from ....htserver import set_request_auth_info
from ....htserver import get_request_unix_credentials

from ....validators import check_string_in_list
from ....validators.auth import valid_user
from ....validators.auth import valid_passwd
from ....validators.auth import valid_expire
from ....validators.auth import valid_auth_token

from ..auth import AuthManager

# =====
_COOKIE_AUTH_TOKEN = "auth_token"


async def _check_xhdr(auth: AuthManager, _: HttpExposed, req: Request) -> bool:
    user = req.headers.get("X-KVMD-User", "")
    if user:
        user = valid_user(user)
        passwd = req.headers.get("X-KVMD-Passwd", "")
        set_request_auth_info(req, f"{user} (xhdr)")
        if (await auth.authorize(user, valid_passwd(passwd))):
            return True
        raise ForbiddenError()
    return False


async def _check_token(auth: AuthManager, _: HttpExposed, req: Request) -> bool:
    token = req.cookies.get(_COOKIE_AUTH_TOKEN, "")
    if token:
        user = auth.check(valid_auth_token(token))
        if user:
            set_request_auth_info(req, f"{user} (token)", token=token)
            return True
        set_request_auth_info(req, "- (token)")
        raise ForbiddenError()
    return False


async def _check_basic(auth: AuthManager, _: HttpExposed, req: Request) -> bool:
    basic_auth = req.headers.get("Authorization", "")
    if basic_auth and basic_auth[:6].lower() == "basic ":
        try:
            (user, passwd) = base64.b64decode(basic_auth[6:]).decode("utf-8").split(":")
        except Exception:
            raise UnauthorizedError()
        user = valid_user(user)
        set_request_auth_info(req, f"{user} (basic)")
        if (await auth.authorize(user, valid_passwd(passwd))):
            return True
        raise ForbiddenError()
    return False


async def _check_usc(auth: AuthManager, exposed: HttpExposed, req: Request) -> bool:
    if exposed.allow_usc:
        creds = get_request_unix_credentials(req)
        if creds is not None:
            user = auth.check_unix_credentials(creds)
            if user:
                set_request_auth_info(req, f"{user}[{creds.uid}] (unix)")
                return True
        raise UnauthorizedError()
    return False


async def check_request_auth(auth: AuthManager, exposed: HttpExposed, req: Request) -> None:
    if not auth.is_auth_required(exposed):
        return
    for checker in [_check_xhdr, _check_token, _check_basic, _check_usc]:
        if (await checker(auth, exposed, req)):
            return
    raise UnauthorizedError()


async def make_authlike_response(key: str, token: str|None, redirect: str|URL|None) -> Response:
    if token:
        if redirect is not None:
            ex = HTTPFound(location=redirect)
            set_cookies(ex, {key: token}, lax=True)
            raise ex
        resp = make_json_response()
        set_cookies(resp, {key: token})
        return resp
    raise ForbiddenError()


async def make_auth_response(token: str|None, redirect: str|URL|None) -> Response:
    return await make_authlike_response(_COOKIE_AUTH_TOKEN, token, redirect)


class AuthApi:
    def __init__(self, auth: AuthManager, allow_redirects: list[str]) -> None:
        self.__auth = auth
        self.__allow_redirects = set(["", *allow_redirects])

    # =====

    @exposed_http("POST", "/auth/login", auth_required=False, allow_usc=False)
    async def __login_handler(self, req: Request) -> Response:
        if self.__auth.is_auth_enabled():
            params = await req.post()
            redirect = check_string_in_list(
                arg=params.get("redirect", ""),
                name="login redirect",
                variants=self.__allow_redirects,
            )
            token = await self.__auth.login(
                user=valid_user(params.get("user", "")),
                passwd=valid_passwd(params.get("passwd", "")),
                expire=valid_expire(params.get("expire", "0")),
            )
            return await make_auth_response(token=token, redirect=redirect)
        return make_json_response()

    @exposed_http("POST", "/auth/logout", allow_usc=False)
    async def __logout_handler(self, req: Request) -> Response:
        if self.__auth.is_auth_enabled():
            token = valid_auth_token(req.cookies.get(_COOKIE_AUTH_TOKEN, ""))
            self.__auth.logout(token)
        return make_json_response()

    # XXX: This handle is used for access control so it should NEVER allow access by socket credentials
    @exposed_http("GET", "/auth/check", allow_usc=False)
    async def __check_handler(self, _: Request) -> Response:
        return make_json_response()

    @exposed_http("GET", "/auth/flows", auth_required=False, allow_usc=False)
    async def __flows_list_handler(self, _: Request) -> Response:
        return make_json_response(result={
            "flows": list(self.__auth.flow_managers.keys()),
        })

    @exposed_http("GET", "/auth/flow/{name}/check", auth_required=False, allow_usc=False)
    async def __flow_check_handler(self, req: Request) -> Response:
        name = req.match_info["name"]
        plugin = self.__auth.flow_managers.get(name)
        response: dict[str, Any] = {}
        if plugin is None:
            response.update({"enabled": False})
        else:
            response.update({"enabled": True})
            # TODO: perhaps invoke the flow plugin for additional data
            #       and merge this handler with OAuth-specific /auth/flow/oauth/providers?
            #       (see oauth.Plugin.__oauth_providers())
            # response |= await plugin.check(req)
        response["available"] = response["enabled"]
        return make_json_response(result=response)

    @exposed_http("GET", "/auth/flow/{name}/{subpath:.+}", auth_required=False, allow_usc=False)
    async def __flow_req_handler(self, req: Request) -> Response:
        name = req.match_info["name"]
        plugin = self.__auth.flow_managers.get(name)
        if plugin is None:
            raise HTTPNotFound(reason=f"Auth method \"{name}\" does not exist")
        return await plugin.dispatch(req, None)
