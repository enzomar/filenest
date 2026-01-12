from fastapi.security.api_key import APIKeyHeader
from fastapi import Security, HTTPException
from typing import Optional
from settings import settings, load_api_keys

api_key_header = APIKeyHeader(name=settings.API_KEY_NAME, auto_error=False)

def is_valid_api_key(api_key: str) -> bool:
    """Check if an API key is valid (master key or in stored keys)."""
    if not api_key:
        return False
    
    # Check master key first
    if api_key == settings.API_KEY:
        return True
    
    # Check stored API keys
    stored_keys = load_api_keys()
    if api_key in stored_keys:
        key_info = stored_keys[api_key]
        # Check if key is not revoked
        if key_info.get("active", True):
            return True
    
    return False

def get_api_key_info(api_key: str) -> dict:
    """Get info about an API key."""
    if api_key == settings.API_KEY:
        return {"name": "Master Key", "role": "admin", "active": True}
    
    stored_keys = load_api_keys()
    if api_key in stored_keys:
        return stored_keys[api_key]
    
    return None

async def get_api_key(api_key: Optional[str] = Security(api_key_header)) -> str:
    if is_valid_api_key(api_key):
        return api_key
    raise HTTPException(status_code=403, detail="Invalid API Key")
