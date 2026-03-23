from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """从环境变量与项目根目录 `.env` 读取配置（不把密钥写进代码）。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ai_builders_base_url: str = "https://space.ai-builders.com/backend/v1"
    ai_builder_token: str
    ai_builders_chat_model: str = "gpt-5"


@lru_cache
def get_settings() -> Settings:
    return Settings()
