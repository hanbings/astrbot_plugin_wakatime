import json
import secrets
import urllib.parse
from datetime import datetime, timedelta

import asyncpg
import httpx
from aiohttp import web

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register
from astrbot.api import logger, AstrBotConfig


@register("astrbot_plugin_wakatime", "hanbings", "WakaTime 数据查询与绑定插件", "1.0.0")
class WakaTimePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.db_pool: asyncpg.Pool | None = None
        self.web_runner: web.AppRunner | None = None

    async def initialize(self):
        """插件初始化：连接数据库、建表、启动 OAuth 回调服务器"""

        # 数据库
        try:
            self.db_pool = await asyncpg.create_pool(
                host=self.config.get("pg_host", "localhost"),
                port=self.config.get("pg_port", 5432),
                user=self.config.get("pg_user", "postgres"),
                password=self.config.get("pg_password", ""),
                database=self.config.get("pg_database", "wakatime"),
            )

            async with self.db_pool.acquire() as conn:
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS wakatime_users (
                        id              SERIAL PRIMARY KEY,
                        sender_id       VARCHAR(255) UNIQUE NOT NULL,
                        access_token    TEXT NOT NULL,
                        refresh_token   TEXT,
                        token_expires_at TIMESTAMPTZ,
                        created_at      TIMESTAMPTZ DEFAULT NOW(),
                        updated_at      TIMESTAMPTZ DEFAULT NOW()
                    )
                    """
                )
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS wakatime_states (
                        id          SERIAL PRIMARY KEY,
                        sender_id   VARCHAR(255) NOT NULL,
                        state       VARCHAR(255) UNIQUE NOT NULL,
                        created_at  TIMESTAMPTZ DEFAULT NOW()
                    )
                    """
                )
            logger.info("WakaTime 数据库连接成功")
        except Exception as e:
            logger.error(f"WakaTime 数据库连接失败: {e}")
            logger.error("请检查 pg_host / pg_port / pg_user / pg_password / pg_database 配置是否正确")
            logger.error("如果在 Docker 中运行，pg_host 不能使用 localhost，需要使用容器名或 host.docker.internal")
            raise

        # aiohttp 回调服务器
        callback_url = self.config.get("wakatime_callback_url", "")
        parsed = urllib.parse.urlparse(callback_url)
        callback_path = parsed.path or "/callback"

        app = web.Application()
        app.router.add_get(callback_path, self._oauth_callback)

        self.web_runner = web.AppRunner(app)
        await self.web_runner.setup()

        host = self.config.get("callback_server_host", "0.0.0.0")
        port = self.config.get("callback_server_port", 8587)
        site = web.TCPSite(self.web_runner, host, port)
        await site.start()
        logger.info(f"WakaTime OAuth 回调服务器已启动: {host}:{port}{callback_path}")

    async def terminate(self):
        """插件卸载：清理资源"""
        if self.web_runner:
            await self.web_runner.cleanup()
        if self.db_pool:
            await self.db_pool.close()
        logger.info("WakaTime 插件已卸载")

    async def _oauth_callback(self, request: web.Request) -> web.Response:
        """处理 WakaTime OAuth 回调，用 code 换取 token 并绑定用户"""
        code = request.query.get("code")
        state = request.query.get("state")

        if not code or not state:
            return web.Response(text="缺少 code 或 state 参数", status=400)

        # 校验 state
        async with self.db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT sender_id FROM wakatime_states WHERE state = $1", state
            )
            if not row:
                return web.Response(text="无效的 state，请重新使用 /waka bind 绑定", status=400)

            sender_id: str = row["sender_id"]
            # 删除已使用的 state
            await conn.execute("DELETE FROM wakatime_states WHERE state = $1", state)

        # 用 authorization code 交换 token
        token_data = await self._exchange_code(code)
        if token_data is None:
            return web.Response(text="Token 获取失败，请重试", status=500)

        await self._save_token(sender_id, token_data)

        return web.Response(
            text="✅ 绑定成功！你现在可以在聊天中使用 /waka 指令查看你的 WakaTime 数据了。",
            content_type="text/plain",
            charset="utf-8",
        )

    @staticmethod
    def _parse_token_response(resp: httpx.Response) -> dict | None:
        """解析 token 响应，兼容 JSON 和 application/x-www-form-urlencoded 两种格式"""
        text = resp.text.strip()
        # 先尝试 JSON
        try:
            return json.loads(text)
        except (json.JSONDecodeError, ValueError):
            pass
        # 回退到 URL-encoded 表单格式
        try:
            return dict(urllib.parse.parse_qsl(text))
        except Exception:
            logger.error(f"WakaTime token response 无法解析: {text}")
            return None

    async def _exchange_code(self, code: str) -> dict | None:
        """用 authorization code 换取 access_token / refresh_token"""
        base_url = self.config.get("wakatime_base_url", "https://wakatime.com").rstrip("/")
        token_url = f"{base_url}/oauth/token"

        async with httpx.AsyncClient() as client:
            resp = await client.post(
                token_url,
                data={
                    "client_id": self.config.get("wakatime_client_id", ""),
                    "client_secret": self.config.get("wakatime_client_secret", ""),
                    "redirect_uri": self.config.get("wakatime_callback_url", ""),
                    "grant_type": "authorization_code",
                    "code": code,
                },
            )
            if resp.status_code != 200:
                logger.error(f"WakaTime token exchange failed: {resp.status_code} {resp.text}")
                return None
            return self._parse_token_response(resp)

    async def _refresh_access_token(self, refresh_token: str) -> dict | None:
        """使用 refresh_token 刷新 access_token"""
        base_url = self.config.get("wakatime_base_url", "https://wakatime.com").rstrip("/")
        token_url = f"{base_url}/oauth/token"

        async with httpx.AsyncClient() as client:
            resp = await client.post(
                token_url,
                data={
                    "client_id": self.config.get("wakatime_client_id", ""),
                    "client_secret": self.config.get("wakatime_client_secret", ""),
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                },
            )
            if resp.status_code != 200:
                logger.error(f"WakaTime token refresh failed: {resp.status_code} {resp.text}")
                return None
            return self._parse_token_response(resp)

    async def _save_token(self, sender_id: str, token_data: dict):
        """将 token 写入数据库（UPSERT）"""
        access_token = token_data.get("access_token", "")
        refresh_token = token_data.get("refresh_token")
        expires_in = token_data.get("expires_in")
        token_expires_at = (
            datetime.now().astimezone() + timedelta(seconds=int(expires_in))
            if expires_in
            else None
        )

        async with self.db_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO wakatime_users
                    (sender_id, access_token, refresh_token, token_expires_at, updated_at)
                VALUES ($1, $2, $3, $4, NOW())
                ON CONFLICT (sender_id) DO UPDATE SET
                    access_token     = EXCLUDED.access_token,
                    refresh_token    = EXCLUDED.refresh_token,
                    token_expires_at = EXCLUDED.token_expires_at,
                    updated_at       = NOW()
                """,
                sender_id,
                access_token,
                refresh_token,
                token_expires_at,
            )

    async def _get_valid_token(self, sender_id: str) -> str | None:
        """获取用户的有效 access_token，过期时自动刷新"""
        async with self.db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT access_token, refresh_token, token_expires_at "
                "FROM wakatime_users WHERE sender_id = $1",
                sender_id,
            )

        if not row:
            return None

        access_token: str = row["access_token"]
        refresh_token: str | None = row["refresh_token"]
        token_expires_at = row["token_expires_at"]

        # 未过期，直接返回
        if token_expires_at is None or datetime.now().astimezone() < token_expires_at:
            return access_token

        # 尝试刷新
        if not refresh_token:
            return None

        token_data = await self._refresh_access_token(refresh_token)
        if token_data is None:
            return None

        await self._save_token(sender_id, token_data)
        return token_data.get("access_token")

    @filter.command("waka")
    async def waka_handler(self, event: AstrMessageEvent):
        """处理 /waka 及 /waka bind 指令"""
        raw = event.message_str.strip()

        # 判断是否为 bind 子命令
        if "bind" in raw:
            result = await self._cmd_bind(event)
        else:
            result = await self._cmd_stats(event)

        yield event.plain_result(result)

    async def _cmd_bind(self, event: AstrMessageEvent) -> str:
        """生成 WakaTime OAuth 授权链接"""
        sender_id = event.get_sender_id()
        state = secrets.token_urlsafe(32)

        # 清除旧 state，写入新 state
        async with self.db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM wakatime_states WHERE sender_id = $1", sender_id
            )
            await conn.execute(
                "INSERT INTO wakatime_states (sender_id, state) VALUES ($1, $2)",
                sender_id,
                state,
            )

        base_url = self.config.get("wakatime_base_url", "https://wakatime.com").rstrip("/")
        client_id = self.config.get("wakatime_client_id", "")
        callback_url = self.config.get("wakatime_callback_url", "")

        params = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": callback_url,
                "scope": "read_stats,read_logged_time",
                "state": state,
            }
        )
        auth_url = f"{base_url}/oauth/authorize?{params}"

        return f"请点击以下链接绑定你的 WakaTime 账号：\n{auth_url}"

    async def _cmd_stats(self, event: AstrMessageEvent) -> str:
        """查询并格式化用户的 WakaTime 最近 7 天统计"""
        sender_id = event.get_sender_id()
        access_token = await self._get_valid_token(sender_id)

        if not access_token:
            return "你还没有绑定 WakaTime 账号，请先使用 /waka bind 进行绑定。"

        base_url = self.config.get("wakatime_base_url", "https://wakatime.com").rstrip("/")
        api_url = f"{base_url}/api/v1/users/current/stats/last_7_days"

        async with httpx.AsyncClient() as client:
            resp = await client.get(
                api_url,
                headers={"Authorization": f"Bearer {access_token}"},
            )

        if resp.status_code == 202:
            return "WakaTime 正在计算你的统计数据，请稍后再试。"
        if resp.status_code == 401:
            return "Token 已失效，请重新使用 /waka bind 绑定你的账号。"
        if resp.status_code != 200:
            return f"获取数据失败 (HTTP {resp.status_code})，请稍后重试。"

        data = resp.json().get("data", {})
        return self._format_stats(data)

    @staticmethod
    def _format_stats(data: dict) -> str:
        """将 WakaTime stats API 响应格式化为可读文本"""
        total = data.get("human_readable_total", "N/A")
        daily_avg = data.get("human_readable_daily_average", "N/A")
        range_text = data.get("human_readable_range", "最近 7 天")

        lines: list[str] = [
            f"📊 WakaTime 统计 ({range_text})",
            "",
            f"⏱ 总编码时间: {total}",
            f"📅 日均编码时间: {daily_avg}",
        ]

        # 语言 TOP 5
        languages = data.get("languages", [])
        if languages:
            lines.append("")
            lines.append("💻 语言:")
            for lang in languages[:5]:
                name = lang.get("name", "Unknown")
                pct = lang.get("percent", 0)
                text = lang.get("text", "")
                lines.append(f"  {name} - {pct:.1f}% ({text})")

        # 项目 TOP 5
        projects = data.get("projects", [])
        if projects:
            lines.append("")
            lines.append("📝 项目:")
            for proj in projects[:5]:
                name = proj.get("name", "Unknown")
                pct = proj.get("percent", 0)
                text = proj.get("text", "")
                lines.append(f"  {name} - {pct:.1f}% ({text})")

        # 编辑器 TOP 3
        editors = data.get("editors", [])
        if editors:
            lines.append("")
            lines.append("🔧 编辑器:")
            for ed in editors[:3]:
                name = ed.get("name", "Unknown")
                pct = ed.get("percent", 0)
                text = ed.get("text", "")
                lines.append(f"  {name} - {pct:.1f}% ({text})")

        return "\n".join(lines)
