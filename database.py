from datetime import datetime, timedelta

import asyncpg

from astrbot.api import logger


class Database:
    """WakaTime 插件数据库层，封装 asyncpg 连接池及所有 CRUD 操作"""

    def __init__(self):
        self.pool: asyncpg.Pool | None = None

    async def connect(
        self,
        host: str = "localhost",
        port: int = 5432,
        user: str = "postgres",
        password: str = "",
        database: str = "wakatime",
    ):
        """建立连接池并初始化表结构"""
        try:
            self.pool = await asyncpg.create_pool(
                host=host, port=port, user=user, password=password, database=database
            )
            await self._create_tables()
            logger.info("WakaTime 数据库连接成功")
        except Exception as e:
            logger.error(f"WakaTime 数据库连接失败: {e}")
            logger.error(
                "请检查 pg_host / pg_port / pg_user / pg_password / pg_database 配置是否正确"
            )
            logger.error(
                "如果在 Docker 中运行，pg_host 不能使用 localhost，"
                "需要使用容器名或 host.docker.internal"
            )
            raise

    async def close(self):
        if self.pool:
            await self.pool.close()

    async def _create_tables(self):
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS wakatime_users (
                    id               SERIAL PRIMARY KEY,
                    sender_id        VARCHAR(255) UNIQUE NOT NULL,
                    access_token     TEXT NOT NULL,
                    refresh_token    TEXT,
                    token_expires_at TIMESTAMPTZ,
                    created_at       TIMESTAMPTZ DEFAULT NOW(),
                    updated_at       TIMESTAMPTZ DEFAULT NOW()
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS wakatime_states (
                    id         SERIAL PRIMARY KEY,
                    sender_id  VARCHAR(255) NOT NULL,
                    state      VARCHAR(255) UNIQUE NOT NULL,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                )
                """
            )

    # ---- state 操作 ----

    async def save_state(self, sender_id: str, state: str):
        """为用户写入新的 OAuth state（先删旧的）"""
        async with self.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM wakatime_states WHERE sender_id = $1", sender_id
            )
            await conn.execute(
                "INSERT INTO wakatime_states (sender_id, state) VALUES ($1, $2)",
                sender_id,
                state,
            )

    async def consume_state(self, state: str) -> str | None:
        """校验并消费 state，返回对应的 sender_id；无效则返回 None"""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT sender_id FROM wakatime_states WHERE state = $1", state
            )
            if not row:
                return None
            await conn.execute(
                "DELETE FROM wakatime_states WHERE state = $1", state
            )
            return row["sender_id"]

    # ---- token 操作 ----

    async def save_token(self, sender_id: str, token_data: dict):
        """保存 / 更新用户的 token（UPSERT）"""
        access_token = token_data.get("access_token", "")
        refresh_token = token_data.get("refresh_token")
        expires_in = token_data.get("expires_in")
        token_expires_at = (
            datetime.now().astimezone() + timedelta(seconds=int(expires_in))
            if expires_in
            else None
        )

        async with self.pool.acquire() as conn:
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

    async def get_token(self, sender_id: str) -> dict | None:
        """获取用户的 token 记录，返回 dict 或 None"""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT access_token, refresh_token, token_expires_at "
                "FROM wakatime_users WHERE sender_id = $1",
                sender_id,
            )
        if not row:
            return None
        return {
            "access_token": row["access_token"],
            "refresh_token": row["refresh_token"],
            "token_expires_at": row["token_expires_at"],
        }

    async def delete_token(self, sender_id: str) -> bool:
        """删除用户的绑定记录，返回是否实际删除了数据"""
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM wakatime_users WHERE sender_id = $1", sender_id
            )
            return result == "DELETE 1"
