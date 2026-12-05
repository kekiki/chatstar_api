"""
Application configuration module.
Handles environment variables and settings.
"""
import os
from dotenv import load_dotenv

#develop
# load_dotenv(dotenv_path='.env.local')
# production
load_dotenv(dotenv_path='.env')

def get_env(key: str) -> str:
    val = os.getenv(key)
    if not val:
        raise Exception(f"环境变量 {key} 未配置！")
    return val

ENV_MODE = get_env("ENV_MODE")
IS_DEBUG = ENV_MODE == "develop"

# ===================== 自动读取 Railway 环境变量 =====================
HOST: str = os.getenv('APP_HOST', '0.0.0.0')
PORT: int = int(os.getenv('APP_PORT', '8000'))

# JWT 认证配置
SECRET_KEY: str = get_env('SECRET_KEY')
ALGORITHM = "HS256"
TOKEN_EXPIRE_DAYS = 30

# 数据库配置
DATABASE_URL: str = get_env('DATABASE_URL')

# Cloudflare R2
R2_ACCESS_KEY = get_env('R2_ACCESS_KEY')
R2_SECRET_KEY = get_env('R2_SECRET_KEY')
R2_ACCOUNT_ID = get_env('R2_ACCOUNT_ID')
R2_BUCKET_NAME = get_env('R2_BUCKET_NAME')
R2_ENDPOINT = get_env('R2_ENDPOINT')
R2_PUBLIC_DOMAIN = get_env('R2_PUBLIC_DOMAIN')
# Only simulated playback is switched; general R2 uploads keep their existing origin.
MEDIA_PLAYBACK_BASE_URL = os.getenv('MEDIA_PLAYBACK_BASE_URL', '').strip() or R2_PUBLIC_DOMAIN
MEDIA_LEGACY_BASE_URLS = tuple(
    value.strip() for value in os.getenv('MEDIA_LEGACY_BASE_URLS', '').split(',') if value.strip()
)

# OpenAI 兼容 AI 服务（BASE_URL 为 API 根路径，例如 https://api.openai.com/v1）
OPENAI_BASE_URL = os.getenv('OPENAI_BASE_URL', 'https://api.openai.com/v1')
OPENAI_API_KEY = os.getenv('OPENAI_API_KEY', '') if IS_DEBUG else get_env('OPENAI_API_KEY')
OPENAI_MODEL = os.getenv('OPENAI_MODEL', 'gpt-4o-mini')
