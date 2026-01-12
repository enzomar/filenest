from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional
import os
import secrets
import re

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from pydantic import BaseModel

from settings import settings, load_api_keys, save_api_keys
from api_filnest import router as filenest_router
from api_s3 import router as s3_router
from storage import cleanup_all_buckets, check_database_health, get_system_stats
from security import is_valid_api_key, get_api_key_info

# Initialize rate limiter
limiter = Limiter(key_func=get_remote_address)

app = FastAPI(
    title="Filenest: File and Metadata Storage API",
    description="""
Filenest API is a lightweight, secure file storage and metadata tagging system. It supports bucket creation, file uploads, metadata updates, and TTL (time-to-live) for automatic expiration.

Designed for developers and technical users as well as non-technical admins using a simple UI.
""",
    version="1.0.0",

              docs_url='/api/docs',
              redoc_url='/api/redoc',
              openapi_url='/api/openapi.json'
)

# Add rate limiter to app state
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(filenest_router)
# app.include_router(s3_router, prefix="/api")

@app.get("/health", include_in_schema=False)
async def health_check():
    """Basic health check endpoint."""
    return {"status": "ok"}

@app.get("/health/detailed", include_in_schema=False)
async def detailed_health_check():
    """Detailed health check including database status."""
    db_health = check_database_health()
    
    overall_status = "ok" if db_health["status"] == "healthy" else "degraded"
    
    return {
        "status": overall_status,
        "components": {
            "database": db_health,
            "storage": {
                "status": "healthy" if os.path.isdir(settings.STORAGE_DIR) else "unhealthy",
                "path": settings.STORAGE_DIR
            }
        }
    }

@app.post("/cleanup-expired", include_in_schema=False)
@limiter.limit("10/hour")
async def trigger_full_cleanup(request: Request):
    api_key = request.headers.get("x-api-key")
    if not is_valid_api_key(api_key):
        raise HTTPException(status_code=403, detail="Forbidden")
    await cleanup_all_buckets()
    return {"detail": "All expired files cleaned up."}

@app.get("/api/stats", include_in_schema=False)
@limiter.limit("30/minute")
async def get_stats(request: Request):
    """Get system statistics. Requires API key."""
    api_key = request.headers.get("x-api-key")
    if not is_valid_api_key(api_key):
        raise HTTPException(status_code=403, detail="Forbidden")
    return get_system_stats()

# ---------------------------------
# API Key Validation Endpoint
# ---------------------------------

@app.post("/api/auth/validate", include_in_schema=False)
@limiter.limit("30/minute")
async def validate_api_key(request: Request):
    """Validate an API key and return key info."""
    api_key = request.headers.get("x-api-key")
    if is_valid_api_key(api_key):
        info = get_api_key_info(api_key)
        return {"valid": True, "info": info}
    return {"valid": False}

# ---------------------------------
# API Key Management Endpoints
# ---------------------------------

class CreateApiKeyRequest(BaseModel):
    name: str
    role: str = "user"  # user or admin

@app.get("/api/admin/keys", include_in_schema=False)
@limiter.limit("30/minute")
async def list_api_keys(request: Request):
    """List all API keys (admin only)."""
    api_key = request.headers.get("x-api-key")
    if api_key != settings.API_KEY:  # Only master key can manage keys
        raise HTTPException(status_code=403, detail="Admin access required")
    
    stored_keys = load_api_keys()
    # Return keys without exposing the full key (show only last 8 chars)
    result = []
    for key, info in stored_keys.items():
        result.append({
            "key_preview": f"...{key[-8:]}",
            "name": info.get("name", "Unknown"),
            "role": info.get("role", "user"),
            "active": info.get("active", True),
            "created_at": info.get("created_at"),
            "last_used": info.get("last_used")
        })
    return {"keys": result, "total": len(result)}

@app.post("/api/admin/keys", include_in_schema=False)
@limiter.limit("10/minute")
async def create_api_key(request: Request, body: CreateApiKeyRequest):
    """Create a new API key (admin only)."""
    api_key = request.headers.get("x-api-key")
    if api_key != settings.API_KEY:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Generate a new secure key
    new_key = secrets.token_urlsafe(32)
    
    stored_keys = load_api_keys()
    stored_keys[new_key] = {
        "name": body.name,
        "role": body.role,
        "active": True,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "last_used": None
    }
    save_api_keys(stored_keys)
    
    return {"key": new_key, "name": body.name, "role": body.role}

@app.delete("/api/admin/keys/{key_suffix}", include_in_schema=False)
@limiter.limit("10/minute")
async def revoke_api_key(request: Request, key_suffix: str):
    """Revoke an API key by its suffix (admin only)."""
    api_key = request.headers.get("x-api-key")
    if api_key != settings.API_KEY:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    stored_keys = load_api_keys()
    
    # Find key by suffix
    target_key = None
    for key in stored_keys.keys():
        if key.endswith(key_suffix):
            target_key = key
            break
    
    if not target_key:
        raise HTTPException(status_code=404, detail="API key not found")
    
    # Revoke (set inactive) instead of deleting
    stored_keys[target_key]["active"] = False
    save_api_keys(stored_keys)
    
    return {"status": "revoked", "key_preview": f"...{target_key[-8:]}"}

# ---------------------------------
# Traffic/Logs Endpoint
# ---------------------------------

@app.get("/api/admin/traffic", include_in_schema=False)
@limiter.limit("30/minute")
async def get_traffic_logs(request: Request, lines: int = 100):
    """Get recent nginx access logs (admin only)."""
    api_key = request.headers.get("x-api-key")
    if not is_valid_api_key(api_key):
        raise HTTPException(status_code=403, detail="Forbidden")
    
    log_path = settings.NGINX_LOG_PATH
    
    # In dev mode, try a local log file
    if settings.ENV.lower() == "dev":
        log_path = "./data/access.log"
    
    logs = []
    if os.path.exists(log_path):
        try:
            with open(log_path, 'r') as f:
                # Read last N lines
                all_lines = f.readlines()
                recent_lines = all_lines[-lines:] if len(all_lines) > lines else all_lines
                
                for line in recent_lines:
                    parsed = parse_nginx_log(line.strip())
                    if parsed:
                        logs.append(parsed)
        except (IOError, PermissionError) as e:
            return {"logs": [], "error": f"Cannot read log file: {str(e)}"}
    else:
        return {"logs": [], "error": f"Log file not found: {log_path}"}
    
    return {"logs": logs, "total": len(logs)}

def parse_nginx_log(line: str) -> Optional[dict]:
    """Parse a single nginx access log line (combined format)."""
    # Common nginx log format:
    # 192.168.1.1 - - [10/Jan/2026:12:00:00 +0000] "GET /api/v1/buckets HTTP/1.1" 200 1234 "-" "Mozilla/5.0"
    pattern = r'^(\S+) \S+ \S+ \[([^\]]+)\] "(\S+) (\S+) [^"]*" (\d+) (\d+|-) "[^"]*" "([^"]*)"'
    match = re.match(pattern, line)
    
    if match:
        return {
            "ip": match.group(1),
            "timestamp": match.group(2),
            "method": match.group(3),
            "path": match.group(4),
            "status": int(match.group(5)),
            "bytes": int(match.group(6)) if match.group(6) != '-' else 0,
            "user_agent": match.group(7)
        }
    return None

# Serve frontend only in development
if settings.ENV.lower() == "dev":

    app.mount("/static", StaticFiles(directory="static"), name="static")

    @app.get("/", include_in_schema=False)
    async def serve_frontend():
        return FileResponse("static/admin.html")

    @app.get("/admin", include_in_schema=False)
    async def serve_admin():
        return FileResponse("static/admin.html")

    app.mount("/files", StaticFiles(directory=os.path.abspath("../storage")), name="files")