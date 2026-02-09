import asyncio
import secrets
import urllib.parse

from aiohttp import web

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register
from astrbot.api import logger, AstrBotConfig

from .database import Database
from .oauth import OAuthService
from .api import WakaTimeAPI
from .formatter import format_stats


VALID_RANGES = ("last_7_days", "last_30_days", "last_6_months", "last_year", "all_time")

RANGE_LABELS: dict[str, str] = {
    "last_7_days": "最近 7 天",
    "last_30_days": "最近 30 天",
    "last_6_months": "最近 6 个月",
    "last_year": "最近 1 年",
    "all_time": "所有时间",
}

HELP_TEXT = (
    "📖 WakaTime 插件帮助\n"
    "\n"
    "/waka bind          - 绑定 WakaTime 账号\n"
    "/waka unbind        - 解除绑定\n"
    "/waka               - 查看最近 7 天统计\n"
    "/waka last_7_days   - 查看最近 7 天统计\n"
    "/waka last_30_days  - 查看最近 30 天统计\n"
    "/waka last_6_months - 查看最近 6 个月统计\n"
    "/waka last_year     - 查看最近 1 年统计\n"
    "/waka all_time      - 查看所有时间统计\n"
    "/waka help          - 显示本帮助信息"
)


@register("astrbot_plugin_wakatime", "hanbings", "WakaTime 数据查询与绑定插件", "1.0.0")
class WakaTimePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.db = Database()
        self.oauth: OAuthService | None = None
        self.waka_api: WakaTimeAPI | None = None
        self.web_runner: web.AppRunner | None = None

    # ---- 生命周期 ----

    async def initialize(self):
        """插件初始化：连接数据库、建表、启动 OAuth 回调服务器"""

        # 数据库
        await self.db.connect(
            host=self.config.get("pg_host", "localhost"),
            port=self.config.get("pg_port", 5432),
            user=self.config.get("pg_user", "postgres"),
            password=self.config.get("pg_password", ""),
            database=self.config.get("pg_database", "wakatime"),
        )

        # OAuth 服务
        base_url = self.config.get("wakatime_base_url", "https://wakatime.com")
        self.oauth = OAuthService(
            db=self.db,
            base_url=base_url,
            client_id=self.config.get("wakatime_client_id", ""),
            client_secret=self.config.get("wakatime_client_secret", ""),
            callback_url=self.config.get("wakatime_callback_url", ""),
        )

        # WakaTime API 客户端
        self.waka_api = WakaTimeAPI(db=self.db, oauth=self.oauth, base_url=base_url)

        # aiohttp 回调服务器
        callback_url = self.config.get("wakatime_callback_url", "")
        parsed = urllib.parse.urlparse(callback_url)
        callback_path = parsed.path or "/callback"

        app = web.Application()
        app.router.add_get(callback_path, self.oauth.handle_callback)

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
        await self.db.close()
        logger.info("WakaTime 插件已卸载")

    # ---- 指令路由 ----

    @filter.command("waka")
    async def waka_handler(self, event: AstrMessageEvent):
        """处理 /waka 及其子命令"""
        raw = event.message_str.strip()

        if "help" in raw:
            yield event.plain_result(HELP_TEXT)
            return

        if "unbind" in raw:
            yield event.plain_result(await self._cmd_unbind(event))
            return

        if "bind" in raw:
            yield event.plain_result(await self._cmd_bind(event))
            return

        # 从消息中解析 range，默认 last_7_days
        range_name = "last_7_days"
        for r in VALID_RANGES:
            if r in raw:
                range_name = r
                break

        async for msg in self._cmd_stats(event, range_name):
            yield msg

    # ---- 子命令实现 ----

    async def _cmd_bind(self, event: AstrMessageEvent) -> str:
        """生成 WakaTime OAuth 授权链接"""
        sender_id = event.get_sender_id()
        state = secrets.token_urlsafe(32)

        await self.db.save_state(sender_id, state)

        params = urllib.parse.urlencode(
            {
                "client_id": self.config.get("wakatime_client_id", ""),
                "response_type": "code",
                "redirect_uri": self.config.get("wakatime_callback_url", ""),
                "scope": "read_stats,read_logged_time",
                "state": state,
            }
        )
        base_url = self.config.get("wakatime_base_url", "https://wakatime.com").rstrip("/")
        auth_url = f"{base_url}/oauth/authorize?{params}"

        return f"请点击以下链接绑定你的 WakaTime 账号：\n{auth_url}"

    async def _cmd_unbind(self, event: AstrMessageEvent) -> str:
        """解除 WakaTime 账号绑定"""
        sender_id = event.get_sender_id()
        deleted = await self.db.delete_token(sender_id)
        if deleted:
            return "✅ 已成功解除 WakaTime 账号绑定。"
        return "你还没有绑定 WakaTime 账号，无需解绑。\n\n" + HELP_TEXT

    async def _cmd_stats(self, event: AstrMessageEvent, range_name: str):
        """查询 WakaTime 统计数据，数据未就绪时等待 60 秒后重试"""
        sender_id = event.get_sender_id()
        access_token = await self.waka_api.get_valid_token(sender_id)
        label = RANGE_LABELS.get(range_name, range_name)

        if not access_token:
            yield event.plain_result(
                "你还没有绑定 WakaTime 账号，请先使用 /waka bind 进行绑定。\n\n" + HELP_TEXT
            )
            return

        # 第一次请求
        status_code, body = await self.waka_api.fetch_stats(access_token, range_name)

        if status_code == 401:
            yield event.plain_result(
                "Token 已失效，请重新使用 /waka bind 绑定你的账号。"
            )
            return
        if status_code not in (200, 202):
            yield event.plain_result(
                f"获取数据失败 (HTTP {status_code})，请稍后重试。"
            )
            return

        data = body.get("data", {})

        # 数据已就绪，直接返回
        if status_code == 200 and data.get("is_up_to_date", True):
            yield event.plain_result(format_stats(data))
            return

        # 数据未就绪（200 + is_up_to_date=false 或 202），等待后重试
        yield event.plain_result(
            f"⏳ WakaTime 正在计算{label}的统计数据，请等待约 60 秒..."
        )
        await asyncio.sleep(60)

        # 第二次请求
        status_code, body = await self.waka_api.fetch_stats(access_token, range_name)

        if status_code != 200:
            yield event.plain_result(
                f"重试失败 (HTTP {status_code})，请稍后再使用 /waka {range_name} 查询。"
            )
            return

        data = body.get("data", {})

        if data.get("is_up_to_date", True):
            yield event.plain_result(format_stats(data))
        else:
            yield event.plain_result(
                f"❌ WakaTime 数据仍在计算中，请稍后再使用 /waka {range_name} 查询。"
            )
