from datetime import datetime

import httpx

from .database import Database
from .oauth import OAuthService


class WakaTimeAPI:
    """WakaTime REST API 客户端"""

    def __init__(self, db: Database, oauth: OAuthService, base_url: str):
        self.db = db
        self.oauth = oauth
        self.base_url = base_url.rstrip("/")

    async def get_valid_token(self, sender_id: str) -> str | None:
        """获取用户的有效 access_token，过期时自动刷新"""
        record = await self.db.get_token(sender_id)
        if not record:
            return None

        access_token: str = record["access_token"]
        refresh_token: str | None = record["refresh_token"]
        token_expires_at = record["token_expires_at"]

        # 未过期，直接返回
        if token_expires_at is None or datetime.now().astimezone() < token_expires_at:
            return access_token

        # 尝试刷新
        if not refresh_token:
            return None

        token_data = await self.oauth.refresh_access_token(refresh_token)
        if token_data is None:
            return None

        await self.db.save_token(sender_id, token_data)
        return token_data.get("access_token")

    async def fetch_stats(
        self, access_token: str, range_name: str = "last_7_days"
    ) -> tuple[int, dict]:
        """
        请求 WakaTime stats API。

        返回 (http_status_code, response_body_dict)。
        非 200 时 body 为空 dict。
        """
        url = f"{self.base_url}/api/v1/users/current/stats/{range_name}"
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                url, headers={"Authorization": f"Bearer {access_token}"}
            )
        return resp.status_code, resp.json() if resp.status_code == 200 else {}
