import os
import pytest
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

# Import from the storage module
from storage import (
    get_bucket_path, get_object_path,
    save_file_bytes, save_uploadfile,
    insert_file_metadata, get_file_metadata_by_id,
    remove_file_metadata, update_metadata,
    get_bucket_db, initialize_bucket_database,
    is_expired, create_bucket, delete_bucket, list_buckets,
    cleanup_bucket, ensure_directories, validate_bucket_name,
    check_database_health
)
from settings import settings

@pytest.fixture(autouse=True)
def isolate_db_and_storage(tmp_path, monkeypatch):
    # Redirect STORAGE_ROOT and DB_PATH to tmp directory for testing
    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "data" / "test.sqlite"))

    # Re-create dirs for tests isolation
    ensure_directories()

    yield
    # cleanup after test if needed


@pytest.mark.asyncio
async def test_save_file_bytes_and_uploadfile(tmp_path):
    # Prepare bytes data
    data = b"Hello, World!"
    file_path = tmp_path / "dummyfile.txt"

    # Test save_file_bytes
    await save_file_bytes(str(file_path), data)
    assert file_path.exists()
    assert file_path.read_bytes() == data

    # Mock an UploadFile-like async object with read method
    class DummyUploadFile:
        def __init__(self, content):
            self._content = content
            self._pos = 0
        async def seek(self, pos):
            self._pos = pos
        async def read(self, n=-1):
            if self._pos >= len(self._content):
                return b""
            if n < 0:
                chunk = self._content[self._pos :]
                self._pos = len(self._content)
                return chunk
            chunk = self._content[self._pos : self._pos + n]
            self._pos += n
            return chunk

    dummy_file = DummyUploadFile(data)
    upload_path = tmp_path / "uploadfile.txt"
    await save_uploadfile(dummy_file, str(upload_path))
    assert upload_path.exists()
    assert upload_path.read_bytes() == data


def test_get_paths():
    bucket = "mybucket"
    key = "myfile.txt"
    bucket_path = get_bucket_path(bucket)
    assert bucket in bucket_path

    object_path = get_object_path(bucket, key)
    assert bucket in object_path
    assert key in object_path


def test_insert_get_remove_update_metadata():
    file_id = "testid"
    filename = "file.txt"
    bucket = "bucket1"
    ttl_seconds = 3600
    metadata = {"foo": "bar"}

    # Create bucket first (initializes per-bucket DB)
    create_bucket(bucket, exist_ok=True)
    
    insert_file_metadata(file_id, filename, bucket, ttl_seconds, metadata)
    meta = get_file_metadata_by_id(file_id, bucket)
    assert meta is not None
    assert meta["id"] == file_id
    assert meta["bucket"] == bucket
    assert meta["filename"] == filename
    assert meta["metadata"] == metadata

    # Update metadata
    new_metadata = {"foo": "baz"}
    updated = update_metadata(file_id, bucket, new_metadata)
    assert updated is True

    updated_meta = get_file_metadata_by_id(file_id, bucket)
    assert updated_meta["metadata"] == new_metadata

    # Remove metadata
    remove_file_metadata(file_id, bucket)
    deleted_meta = get_file_metadata_by_id(file_id, bucket)
    assert deleted_meta is None


def test_ttl_expiration():
    """Test that TTL expiration works correctly."""
    bucket = "ttl_test_bucket"
    create_bucket(bucket, exist_ok=True)
    
    # Create a record with TTL that has already expired
    file_id = "expired_file"
    insert_file_metadata(file_id, "test.txt", bucket, 1, {"test": True})
    
    # Wait for expiration
    import time
    time.sleep(1.5)
    
    # Record should be expired and return None
    meta = get_file_metadata_by_id(file_id, bucket)
    assert meta is None, "Expired record should return None"


def test_ttl_zero_never_expires():
    """Test that TTL of 0 means no expiration."""
    bucket = "no_expire_bucket"
    create_bucket(bucket, exist_ok=True)
    
    file_id = "no_expire_file"
    insert_file_metadata(file_id, "test.txt", bucket, 0, {"test": True})
    
    # Record should still be accessible
    meta = get_file_metadata_by_id(file_id, bucket)
    assert meta is not None
    assert meta["id"] == file_id


def test_list_buckets():
    """Test bucket listing works with per-bucket DBs."""
    bucket1 = "list_test_1"
    bucket2 = "list_test_2"
    
    create_bucket(bucket1, exist_ok=True)
    create_bucket(bucket2, exist_ok=True)
    
    # Insert a file to ensure DB is created
    insert_file_metadata("f1", "a.txt", bucket1, 0, {})
    insert_file_metadata("f2", "b.txt", bucket2, 0, {})
    
    buckets = list_buckets()
    assert bucket1 in buckets
    assert bucket2 in buckets


@pytest.mark.asyncio
async def test_cleanup_bucket():
    """Test cleanup removes expired files."""
    bucket = "cleanup_test"
    create_bucket(bucket, exist_ok=True)
    
    # Create an already-expired record
    insert_file_metadata("to_delete", "delete_me.txt", bucket, 1, {})
    
    # Create a non-expiring record
    insert_file_metadata("keep_me", "keep.txt", bucket, 0, {})
    
    import time
    time.sleep(1.5)
    
    deleted = await cleanup_bucket(bucket)
    assert deleted == 1
    
    # Verify the non-expiring record still exists
    meta = get_file_metadata_by_id("keep_me", bucket)
    assert meta is not None


def test_validate_bucket_name():
    """Test bucket name validation."""
    # Valid names
    assert validate_bucket_name("mybucket") == "mybucket"
    assert validate_bucket_name("my-bucket") == "my-bucket"
    assert validate_bucket_name("my_bucket") == "my_bucket"
    assert validate_bucket_name("my.bucket") == "my.bucket"
    assert validate_bucket_name("bucket123") == "bucket123"
    
    # Invalid names - should raise ValueError
    with pytest.raises(ValueError):
        validate_bucket_name("")  # Empty
    
    with pytest.raises(ValueError):
        validate_bucket_name("ab")  # Too short
    
    with pytest.raises(ValueError):
        validate_bucket_name("../etc")  # Path traversal
    
    with pytest.raises(ValueError):
        validate_bucket_name("bucket/name")  # Contains slash
    
    with pytest.raises(ValueError):
        validate_bucket_name("-bucket")  # Starts with hyphen


def test_database_health_check():
    """Test database health check."""
    health = check_database_health()
    assert health["status"] == "healthy"
    assert "storage_dir" in health
