import json
import urllib.parse

import httpx
from aiohttp import web

from astrbot.api import logger

from .database import Database


class OAuthService:
    """WakaTime OAuth 流程：token 交换、刷新、回调处理"""

    def __init__(
        self,
        db: Database,
        base_url: str,
        client_id: str,
        client_secret: str,
        callback_url: str,
    ):
        self.db = db
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.callback_url = callback_url

    # ---- 响应解析 ----

    @staticmethod
    def _parse_token_response(resp: httpx.Response) -> dict | None:
        """解析 token 响应，兼容 JSON 和 application/x-www-form-urlencoded"""
        text = resp.text.strip()
        try:
            return json.loads(text)
        except (json.JSONDecodeError, ValueError):
            pass
        try:
            return dict(urllib.parse.parse_qsl(text))
        except Exception:
            logger.error(f"WakaTime token response 无法解析: {text}")
            return None

    # ---- Token 交换 / 刷新 ----

    async def exchange_code(self, code: str) -> dict | None:
        """用 authorization code 换取 access_token / refresh_token"""
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self.base_url}/oauth/token",
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "redirect_uri": self.callback_url,
                    "grant_type": "authorization_code",
                    "code": code,
                },
            )
            if resp.status_code != 200:
                logger.error(
                    f"WakaTime token exchange failed: {resp.status_code} {resp.text}"
                )
                return None
            return self._parse_token_response(resp)

    async def refresh_access_token(self, refresh_token: str) -> dict | None:
        """使用 refresh_token 刷新 access_token"""
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self.base_url}/oauth/token",
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                },
            )
            if resp.status_code != 200:
                logger.error(
                    f"WakaTime token refresh failed: {resp.status_code} {resp.text}"
                )
                return None
            return self._parse_token_response(resp)

    # ---- aiohttp 回调处理 ----

    async def handle_callback(self, request: web.Request) -> web.Response:
        """处理 WakaTime OAuth 回调"""
        code = request.query.get("code")
        state = request.query.get("state")

        if not code or not state:
            return web.Response(text="缺少 code 或 state 参数", status=400)

        sender_id = await self.db.consume_state(state)
        if not sender_id:
            return web.Response(
                text="无效的 state，请重新使用 /waka bind 绑定", status=400
            )

        token_data = await self.exchange_code(code)
        if token_data is None:
            return web.Response(text="Token 获取失败，请重试", status=500)

        await self.db.save_token(sender_id, token_data)

        return web.Response(
            text="✅ 绑定成功！你现在可以在聊天中使用 /waka 指令查看你的 WakaTime 数据了。",
            content_type="text/plain",
            charset="utf-8",
        )
