import os
import json
from pydantic_settings import BaseSettings
from typing import Dict, Any

ENV = os.environ.get("ENV", "prod").lower()  # Define this at module level

# API Keys file path
API_KEYS_FILE = os.environ.get("API_KEYS_FILE", "./data/api_keys.json")

def load_api_keys() -> Dict[str, Any]:
    """Load API keys from JSON file."""
    if os.path.exists(API_KEYS_FILE):
        try:
            with open(API_KEYS_FILE, 'r') as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return {}

def save_api_keys(keys: Dict[str, Any]) -> None:
    """Save API keys to JSON file."""
    os.makedirs(os.path.dirname(API_KEYS_FILE), exist_ok=True)
    with open(API_KEYS_FILE, 'w') as f:
        json.dump(keys, f, indent=2)

class Settings(BaseSettings):
    API_KEY: str = "supersecretapikey"  # Master/default API key
    API_KEY_NAME: str = "x-api-key"
    MAX_FILE_SIZE: int = 10 * 1024 * 1024  # 10MB
    BUCKET_QUOTA_BYTES: int = 1 * 1024 * 1024 * 1024  # 1GB per bucket (0 = unlimited)
    STORAGE_DIR: str = "storage"
    DB_PATH: str = "./data/records_metadata.sqlite"
    CORS_ORIGINS: list[str] = ["http://localhost:8000"]
    NGINX_LOG_PATH: str = "/var/log/nginx/access.log"  # Path to nginx access log
    ENV: str = ENV  # Include ENV if you want to access it from settings later
    class Config:
        env_file = "../.env" if ENV == "dev" else ".env"

settings = Settings()
