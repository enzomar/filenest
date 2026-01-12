import os
import shutil
import aiofiles
import sqlite3
import logging
import re
from datetime import datetime, timedelta, timezone
from settings import settings
import json
from contextlib import contextmanager
from typing import Optional, Dict, Any, List

logger = logging.getLogger(__name__)

# ---------------------------------
# Validation
# ---------------------------------

# Bucket name pattern: alphanumeric, dots, hyphens, underscores; 3-63 chars
BUCKET_NAME_PATTERN = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9._-]{2,62}$')

def validate_bucket_name(bucket_name: str) -> str:
    """
    Validate bucket name to prevent injection attacks.
    
    Rules:
    - Must start with alphanumeric
    - Can contain alphanumeric, dots, hyphens, underscores
    - Length: 3-63 characters
    - No path traversal characters
    """
    if not bucket_name:
        raise ValueError("Bucket name cannot be empty")
    
    # Check for path traversal attempts
    if '..' in bucket_name or '/' in bucket_name or '\\' in bucket_name:
        raise ValueError("Invalid bucket name: path traversal not allowed")
    
    if not BUCKET_NAME_PATTERN.match(bucket_name):
        raise ValueError(
            "Invalid bucket name. Must be 3-63 characters, start with alphanumeric, "
            "and contain only alphanumeric characters, dots, hyphens, or underscores."
        )
    
    return bucket_name

# ---------------------------------
# Directory Initialization
# ---------------------------------

def ensure_directories():
    """Ensure required directories exist."""
    os.makedirs(settings.STORAGE_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(settings.DB_PATH) or ".", exist_ok=True)

# Create directories on module load
ensure_directories()

# ---------------------------------
# Per-Bucket Database Management
# ---------------------------------

def get_bucket_db_path(bucket_name: str) -> str:
    """Get the SQLite database path for a specific bucket."""
    db_dir = os.path.dirname(settings.DB_PATH) or "data"
    os.makedirs(db_dir, exist_ok=True)
    return os.path.join(db_dir, f"bucket_{bucket_name}.sqlite")

def initialize_bucket_database(bucket_name: str):
    """Initialize the database for a specific bucket."""
    db_path = get_bucket_db_path(bucket_name)
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA busy_timeout=5000")  # Wait up to 5s on locks

        conn.execute('''
            CREATE TABLE IF NOT EXISTS files (
                id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                upload_time_unix REAL NOT NULL,
                ttl_seconds INTEGER DEFAULT 0,
                metadata TEXT,
                created_at TEXT,
                updated_at TEXT
            )
        ''')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_filename ON files (filename)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_ttl ON files (ttl_seconds)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_upload_ttl ON files (upload_time_unix, ttl_seconds)')
        conn.commit()

@contextmanager
def get_bucket_db(bucket_name: str):
    """Get a database connection for a specific bucket."""
    db_path = get_bucket_db_path(bucket_name)
    
    # Initialize if database doesn't exist
    if not os.path.exists(db_path):
        initialize_bucket_database(bucket_name)
    
    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=10.0)
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def check_database_health() -> Dict[str, Any]:
    """Check database connectivity and return health status."""
    try:
        db_dir = os.path.dirname(settings.DB_PATH) or "data"
        
        # Check if data directory is accessible
        if not os.path.exists(db_dir):
            return {"status": "unhealthy", "error": "Data directory does not exist"}
        
        # Check if we can write to the directory
        test_file = os.path.join(db_dir, ".health_check")
        try:
            with open(test_file, 'w') as f:
                f.write("ok")
            os.remove(test_file)
        except (IOError, OSError) as e:
            return {"status": "unhealthy", "error": f"Cannot write to data directory: {e}"}
        
        # Check existing bucket databases
        buckets = list_buckets()
        bucket_count = len(buckets)
        
        # Test connectivity to one bucket if any exist
        if buckets:
            try:
                with get_bucket_db(buckets[0]) as conn:
                    conn.execute("SELECT 1").fetchone()
            except sqlite3.Error as e:
                return {"status": "unhealthy", "error": f"Database query failed: {e}"}
        
        return {
            "status": "healthy",
            "bucket_count": bucket_count,
            "storage_dir": settings.STORAGE_DIR,
            "data_dir": db_dir
        }
        
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}

def get_system_stats() -> Dict[str, Any]:
    """Get comprehensive system statistics."""
    import psutil
    from datetime import datetime
    
    stats = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "storage": {},
        "buckets": [],
        "system": {},
        "database": {}
    }
    
    # Storage stats
    storage_path = settings.STORAGE_DIR
    if os.path.exists(storage_path):
        total_size = 0
        total_files = 0
        for root, dirs, files in os.walk(storage_path):
            for f in files:
                fp = os.path.join(root, f)
                try:
                    total_size += os.path.getsize(fp)
                    total_files += 1
                except OSError:
                    pass
        
        stats["storage"] = {
            "path": storage_path,
            "total_files": total_files,
            "total_size_bytes": total_size,
            "total_size_human": _format_size(total_size)
        }
        
        # Disk usage for storage partition
        try:
            disk = psutil.disk_usage(storage_path)
            stats["storage"]["disk"] = {
                "total_bytes": disk.total,
                "used_bytes": disk.used,
                "free_bytes": disk.free,
                "percent_used": disk.percent,
                "total_human": _format_size(disk.total),
                "used_human": _format_size(disk.used),
                "free_human": _format_size(disk.free)
            }
        except Exception as e:
            stats["storage"]["disk_error"] = str(e)
    
    # Per-bucket stats
    buckets = list_buckets()
    bucket_stats = []
    total_records = 0
    total_expired = 0
    
    now_unix = datetime.now(timezone.utc).timestamp()
    
    for bucket_name in buckets:
        bucket_info = {
            "name": bucket_name,
            "files": 0,
            "size_bytes": 0,
            "records": 0,
            "expired_records": 0
        }
        
        # File system stats
        bucket_path = get_bucket_path(bucket_name)
        if os.path.exists(bucket_path):
            for f in os.listdir(bucket_path):
                fp = os.path.join(bucket_path, f)
                if os.path.isfile(fp):
                    bucket_info["files"] += 1
                    try:
                        bucket_info["size_bytes"] += os.path.getsize(fp)
                    except OSError:
                        pass
        
        bucket_info["size_human"] = _format_size(bucket_info["size_bytes"])
        
        # Quota info
        quota = settings.BUCKET_QUOTA_BYTES
        if quota > 0:
            bucket_info["quota_bytes"] = quota
            bucket_info["quota_human"] = _format_size(quota)
            bucket_info["quota_available_bytes"] = max(0, quota - bucket_info["size_bytes"])
            bucket_info["quota_available_human"] = _format_size(bucket_info["quota_available_bytes"])
            bucket_info["quota_percent_used"] = round((bucket_info["size_bytes"] / quota) * 100, 2)
        else:
            bucket_info["quota_bytes"] = 0
            bucket_info["quota_human"] = "Unlimited"
            bucket_info["quota_percent_used"] = 0
        
        # Database stats
        db_path = get_bucket_db_path(bucket_name)
        if os.path.exists(db_path):
            try:
                with get_bucket_db(bucket_name) as conn:
                    # Total records
                    cursor = conn.execute("SELECT COUNT(*) FROM files")
                    bucket_info["records"] = cursor.fetchone()[0]
                    total_records += bucket_info["records"]
                    
                    # Expired records (not yet cleaned up)
                    cursor = conn.execute('''
                        SELECT COUNT(*) FROM files
                        WHERE ttl_seconds > 0
                        AND (upload_time_unix + ttl_seconds) <= ?
                    ''', (now_unix,))
                    bucket_info["expired_records"] = cursor.fetchone()[0]
                    total_expired += bucket_info["expired_records"]
                    
                    # DB file size
                    bucket_info["db_size_bytes"] = os.path.getsize(db_path)
                    bucket_info["db_size_human"] = _format_size(bucket_info["db_size_bytes"])
            except Exception as e:
                bucket_info["db_error"] = str(e)
        
        bucket_stats.append(bucket_info)
    
    stats["buckets"] = bucket_stats
    
    # Global quota setting info
    quota = settings.BUCKET_QUOTA_BYTES
    stats["bucket_summary"] = {
        "count": len(buckets),
        "total_records": total_records,
        "total_expired_records": total_expired,
        "quota_per_bucket_bytes": quota,
        "quota_per_bucket_human": _format_size(quota) if quota > 0 else "Unlimited"
    }
    
    # System stats
    try:
        stats["system"] = {
            "cpu_percent": psutil.cpu_percent(interval=0.1),
            "memory": {
                "total_bytes": psutil.virtual_memory().total,
                "available_bytes": psutil.virtual_memory().available,
                "percent_used": psutil.virtual_memory().percent,
                "total_human": _format_size(psutil.virtual_memory().total),
                "available_human": _format_size(psutil.virtual_memory().available)
            },
            "load_average": list(psutil.getloadavg()) if hasattr(psutil, 'getloadavg') else None
        }
    except Exception as e:
        stats["system"]["error"] = str(e)
    
    # Database directory stats
    db_dir = os.path.dirname(settings.DB_PATH) or "data"
    if os.path.exists(db_dir):
        db_total_size = 0
        db_file_count = 0
        for f in os.listdir(db_dir):
            fp = os.path.join(db_dir, f)
            if os.path.isfile(fp):
                db_file_count += 1
                try:
                    db_total_size += os.path.getsize(fp)
                except OSError:
                    pass
        
        stats["database"] = {
            "path": db_dir,
            "file_count": db_file_count,
            "total_size_bytes": db_total_size,
            "total_size_human": _format_size(db_total_size)
        }
    
    return stats

def _format_size(size_bytes: int) -> str:
    """Format bytes into human-readable string."""
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if size_bytes < 1024.0:
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024.0
    return f"{size_bytes:.2f} PB"

# -----------------------------
# Quota Management
# -----------------------------

def get_bucket_size(bucket_name: str) -> int:
    """Get total size of files in a bucket in bytes."""
    bucket_path = get_bucket_path(bucket_name)
    total_size = 0
    
    if os.path.exists(bucket_path):
        for f in os.listdir(bucket_path):
            fp = os.path.join(bucket_path, f)
            if os.path.isfile(fp):
                try:
                    total_size += os.path.getsize(fp)
                except OSError:
                    pass
    
    return total_size

def check_bucket_quota(bucket_name: str, additional_bytes: int = 0) -> Dict[str, Any]:
    """
    Check if bucket has quota available.
    
    Returns dict with:
    - allowed: bool - whether the operation is allowed
    - current_size: int - current bucket size in bytes
    - quota: int - quota limit in bytes (0 = unlimited)
    - available: int - remaining bytes available
    - error: str - error message if not allowed
    """
    quota = settings.BUCKET_QUOTA_BYTES
    
    # If quota is 0, unlimited storage
    if quota == 0:
        return {
            "allowed": True,
            "current_size": get_bucket_size(bucket_name),
            "quota": 0,
            "quota_human": "Unlimited",
            "available": -1,  # -1 means unlimited
            "available_human": "Unlimited"
        }
    
    current_size = get_bucket_size(bucket_name)
    new_size = current_size + additional_bytes
    available = max(0, quota - current_size)
    
    result = {
        "current_size": current_size,
        "current_size_human": _format_size(current_size),
        "quota": quota,
        "quota_human": _format_size(quota),
        "available": available,
        "available_human": _format_size(available),
        "percent_used": round((current_size / quota) * 100, 2) if quota > 0 else 0
    }
    
    if new_size > quota:
        result["allowed"] = False
        result["error"] = f"Bucket quota exceeded. Quota: {_format_size(quota)}, Current: {_format_size(current_size)}, Available: {_format_size(available)}"
    else:
        result["allowed"] = True
    
    return result

# -----------------------------
# Path Utilities
# -----------------------------

def get_bucket_path(bucket_name: str) -> str:
    return os.path.join(settings.STORAGE_DIR, bucket_name)

def get_object_path(bucket_name: str, object_key: str) -> str:
    return os.path.join(get_bucket_path(bucket_name), object_key)

# -----------------------------
# Bucket Utilities
# -----------------------------

def create_bucket(bucket_name: str, exist_ok: bool = False):
    """Create a bucket directory and initialize its database."""
    bucket_path = get_bucket_path(bucket_name)
    os.makedirs(bucket_path, exist_ok=exist_ok)
    initialize_bucket_database(bucket_name)

def delete_bucket(bucket_name: str):
    """Delete a bucket, its files, and its database."""
    # Delete bucket directory and files
    bucket_path = get_bucket_path(bucket_name)
    if os.path.exists(bucket_path):
        shutil.rmtree(bucket_path)
    
    # Delete bucket-specific database
    db_path = get_bucket_db_path(bucket_name)
    if os.path.exists(db_path):
        os.remove(db_path)
    # Also remove WAL and SHM files if they exist
    for ext in ['-wal', '-shm']:
        wal_path = db_path + ext
        if os.path.exists(wal_path):
            os.remove(wal_path)

def list_buckets() -> List[str]:
    """List all buckets by finding bucket database files."""
    db_dir = os.path.dirname(settings.DB_PATH) or "data"
    if not os.path.exists(db_dir):
        return []
    
    buckets = []
    for filename in os.listdir(db_dir):
        if filename.startswith("bucket_") and filename.endswith(".sqlite"):
            bucket_name = filename[7:-7]  # Remove "bucket_" prefix and ".sqlite" suffix
            buckets.append(bucket_name)
    return buckets

# -----------------------------
# File Utilities
# -----------------------------

async def save_file_bytes(file_path: str, file_bytes: bytes):
    if len(file_bytes) > settings.MAX_FILE_SIZE:
        raise ValueError("File too large")

    os.makedirs(os.path.dirname(file_path), exist_ok=True)
    async with aiofiles.open(file_path, "wb") as out:
        await out.write(file_bytes)
    os.chmod(file_path, 0o644)

async def save_uploadfile(file, file_path: str):
    os.makedirs(os.path.dirname(file_path), exist_ok=True)
    size = 0
    await file.seek(0)
    async with aiofiles.open(file_path, "wb") as out:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > settings.MAX_FILE_SIZE:
                raise ValueError("File too large")
            await out.write(chunk)
    os.chmod(file_path, 0o644)

# -----------------------------
# Metadata Operations (Per-Bucket DB)
# -----------------------------

def insert_file_metadata(file_id: str, filename: str, bucket: str, ttl_seconds: int, metadata: Optional[Dict[str, Any]]):
    """Insert file metadata into the bucket-specific database."""
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    now_unix = now.timestamp()
    
    # Ensure bucket database is initialized
    initialize_bucket_database(bucket)
    
    with get_bucket_db(bucket) as conn:
        conn.execute('''
            INSERT INTO files (id, filename, upload_time_unix, ttl_seconds, metadata, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (file_id, filename, now_unix, ttl_seconds or 0, json.dumps(metadata or {}), now_iso, now_iso))

def get_file_metadata_by_id(file_id: str, bucket: str) -> Optional[Dict[str, Any]]:
    """Get file metadata by ID from the bucket-specific database."""
    db_path = get_bucket_db_path(bucket)
    if not os.path.exists(db_path):
        return None
        
    with get_bucket_db(bucket) as conn:
        row = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
        if not row:
            return None
        record = _row_to_dict_v2(row, bucket)
        # Check if expired
        if is_expired(record):
            return None
        return record

def remove_file_metadata(file_id: str, bucket: str):
    """Remove file metadata from the bucket-specific database."""
    db_path = get_bucket_db_path(bucket)
    if not os.path.exists(db_path):
        return
        
    with get_bucket_db(bucket) as conn:
        conn.execute("DELETE FROM files WHERE id = ?", (file_id,))

def update_metadata(file_id: str, bucket: str, metadata: Dict[str, Any]) -> bool:
    """Update metadata for a file in the bucket-specific database."""
    db_path = get_bucket_db_path(bucket)
    if not os.path.exists(db_path):
        return False
        
    now = datetime.now(timezone.utc).isoformat()
    with get_bucket_db(bucket) as conn:
        cur = conn.execute('''
            UPDATE files SET metadata = ?, updated_at = ? WHERE id = ?
        ''', (json.dumps(metadata), now, file_id))
        return cur.rowcount > 0

def _row_to_dict_v2(row, bucket: str) -> Dict[str, Any]:
    """Convert a database row to a dictionary (new per-bucket schema)."""
    upload_time_unix = row[2]
    upload_time_iso = datetime.fromtimestamp(upload_time_unix, tz=timezone.utc).isoformat()
    return {
        "id": row[0],
        "bucket": bucket,
        "filename": row[1],
        "upload_time": upload_time_iso,
        "upload_time_unix": upload_time_unix,
        "ttl_seconds": row[3],
        "metadata": json.loads(row[4]) if row[4] else {},
        "created_at": row[5],
        "updated_at": row[6],
    }

def _row_to_dict(row) -> Dict[str, Any]:
    """Convert a legacy database row to a dictionary."""
    return {
        "id": row[0],
        "bucket": row[1],
        "filename": row[2],
        "upload_time": row[3],
        "ttl_seconds": row[4],
        "metadata": json.loads(row[5]) if row[5] else {},
        "created_at": row[6],
        "updated_at": row[7],
    }

def is_expired(record: Dict[str, Any]) -> bool:
    """Check if a record has expired based on TTL."""
    try:
        ttl = record.get("ttl_seconds")
        if not ttl or ttl <= 0:
            return False  # TTL of 0 or None means no expiration
        
        # Prefer Unix timestamp for accurate comparison
        upload_time_unix = record.get("upload_time_unix")
        if upload_time_unix:
            expiry_time = upload_time_unix + ttl
            return datetime.now(timezone.utc).timestamp() > expiry_time
        
        # Fallback to ISO string parsing
        upload_time_str = record.get("upload_time")
        if not upload_time_str:
            return False
            
        upload_dt = datetime.fromisoformat(upload_time_str.replace('Z', '+00:00'))
        if upload_dt.tzinfo is None:
            upload_dt = upload_dt.replace(tzinfo=timezone.utc)
        
        expiry_dt = upload_dt + timedelta(seconds=ttl)
        return datetime.now(timezone.utc) > expiry_dt
        
    except (ValueError, TypeError, AttributeError) as e:
        logger.warning(f"Error checking expiration for record {record.get('id')}: {e}")
        return False

def search_metadata(bucket: str, key: Optional[str] = None, value: Any = None, 
                   value_type: str = "string", limit: int = 50) -> List[Dict[str, Any]]:
    """Search for file metadata in a bucket, optionally filtering by metadata key/value."""
    db_path = get_bucket_db_path(bucket)
    if not os.path.exists(db_path):
        return []
    
    now_unix = datetime.now(timezone.utc).timestamp()
    
    with get_bucket_db(bucket) as conn:
        # Use SQL-level TTL filtering for efficiency
        # Records with ttl_seconds = 0 never expire
        # Records with ttl_seconds > 0 expire when upload_time_unix + ttl_seconds < now
        cursor = conn.execute('''
            SELECT * FROM files 
            WHERE (ttl_seconds = 0 OR ttl_seconds IS NULL OR (upload_time_unix + ttl_seconds) > ?)
            LIMIT ?
        ''', (now_unix, limit * 2))
        
        results = []

        def cast(v, t):
            try:
                if t == "string": return str(v)
                if t == "boolean": return str(v).lower() == "true"
                if t == "number": return float(v) if '.' in str(v) else int(v)
                if t == "datetime": return datetime.fromisoformat(str(v))
            except (ValueError, TypeError):
                return v
            return v

        for row in cursor:
            record = _row_to_dict_v2(row, bucket)
            
            # Apply metadata key/value filter if specified
            if key and value is not None:
                meta = record.get("metadata", {})
                if meta.get(key) is None:
                    continue
                if cast(meta[key], value_type) != cast(value, value_type):
                    continue
                    
            results.append(record)
            if len(results) >= limit:
                break
                
        return results

# -----------------------------
# Cleanup
# -----------------------------

async def cleanup_all_buckets():
    """Clean up expired files from all buckets using per-bucket databases."""
    logger.info("[CLEANUP] Starting cleanup for expired files...")
    
    now_unix = datetime.now(timezone.utc).timestamp()
    total_deleted = 0
    
    # Get all buckets
    buckets = list_buckets()
    
    for bucket in buckets:
        try:
            deleted_count = await cleanup_bucket(bucket, now_unix)
            total_deleted += deleted_count
        except Exception as e:
            logger.error(f"[ERROR] Failed to cleanup bucket '{bucket}': {e}")
    
    logger.info(f"[CLEANUP] Cleanup completed. Total files deleted: {total_deleted}")


async def cleanup_bucket(bucket: str, now_unix: Optional[float] = None) -> int:
    """Clean up expired files from a specific bucket."""
    if now_unix is None:
        now_unix = datetime.now(timezone.utc).timestamp()
    
    db_path = get_bucket_db_path(bucket)
    if not os.path.exists(db_path):
        return 0
    
    deleted_count = 0
    
    with get_bucket_db(bucket) as conn:
        # Find expired records using Unix timestamp comparison
        cursor = conn.execute('''
            SELECT id, filename FROM files
            WHERE ttl_seconds > 0
            AND (upload_time_unix + ttl_seconds) <= ?
        ''', (now_unix,))
        
        expired_records = cursor.fetchall()
        
        for file_id, filename in expired_records:
            file_path = get_object_path(bucket, filename)
            
            # Delete file from filesystem
            if os.path.isfile(file_path):
                try:
                    os.remove(file_path)
                    logger.info(f"[CLEANUP] Deleted file: {file_path}")
                except OSError as e:
                    logger.error(f"[ERROR] Failed to delete {file_path}: {e}")
            else:
                logger.debug(f"[SKIP] File not found: {file_path}")
            
            # Delete metadata from database
            try:
                conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
                logger.info(f"[CLEANUP] Removed metadata for ID: {file_id}")
                deleted_count += 1
            except sqlite3.Error as e:
                logger.error(f"[ERROR] Failed to remove metadata for ID {file_id}: {e}")
    
    return deleted_count

