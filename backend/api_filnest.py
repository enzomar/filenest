from fastapi import (
    APIRouter, UploadFile, File, Form, HTTPException, Request,
    Security, Query as FastAPIQuery, status
)
from typing import Optional, Dict, Any, List
from datetime import datetime
from pydantic import BaseModel, Field
from tempfile import NamedTemporaryFile
import uuid
import json
import os
import shutil

from slowapi import Limiter
from slowapi.util import get_remote_address

from security import get_api_key
from storage import (
    save_uploadfile,
    insert_file_metadata,
    get_file_metadata_by_id,
    remove_file_metadata,
    update_metadata as update_metadata_helper,
    settings,
    create_bucket as create_bucket_helper,
    delete_bucket as delete_bucket_helper,
    list_buckets as list_buckets_helper,
    search_metadata,
    validate_bucket_name,
    check_bucket_quota
)

router = APIRouter(prefix="/api/v1")

# Initialize rate limiter for this router
limiter = Limiter(key_func=get_remote_address)

# -------------------------------
# Models
# -------------------------------

class StatusResponse(BaseModel):
    """Standard response indicating success or failure status."""
    status: str = Field(..., example="success")
    message: str

class FileUploadResponse(BaseModel):
    """Response returned after a successful file upload."""
    id: str
    file_url: str

class FileRecord(BaseModel):
    """Detailed information about a file record."""
    id: str
    file_url: str
    metadata: Optional[Dict[str, Any]] = None
    ttl_seconds: Optional[int] = None
    upload_time: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

class FileRecordSummary(BaseModel):
    """Summary information of a file record for listings."""
    id: str
    file_url: str

class BucketListResponse(BaseModel):
    """List of bucket names."""
    buckets: List[str]

class MetadataFieldUpdate(BaseModel):
    """Request body for updating a single metadata field."""
    key: str
    value: Any

import re

# -------------------------------
# Utility Functions
# -------------------------------

def validate_filename(filename: str) -> str:
    """
    Sanitize the filename to prevent path traversal attacks.
    
    - Extracts only the base filename (removes directory components)
    - Removes null bytes and control characters
    - Replaces dangerous characters
    - Limits filename length
    """
    if not filename:
        raise ValueError("Filename cannot be empty")
    
    # Extract only the base filename (handles both Unix and Windows paths)
    filename = os.path.basename(filename)
    
    # Remove null bytes and control characters
    filename = filename.replace('\x00', '').replace('\n', '').replace('\r', '')
    
    # Remove any remaining path separators (defense in depth)
    filename = filename.replace('/', '').replace('\\', '')
    
    # Remove leading/trailing dots and spaces
    filename = filename.strip('. ')
    
    # Limit filename length
    if len(filename) > 255:
        name, ext = os.path.splitext(filename)
        filename = name[:255 - len(ext)] + ext
    
    if not filename:
        raise ValueError("Invalid filename after sanitization")
    
    return filename

# -------------------------------
# Bucket Routes
# -------------------------------

@router.post("/buckets/{bucket}", response_model=StatusResponse, tags=["Buckets"])
@limiter.limit("30/minute")
def create_bucket(request: Request, bucket: str, api_key: str = Security(get_api_key)):
    """
    Create a new bucket with the specified name.

    - Bucket names must be 3-63 characters, start with alphanumeric,
      and contain only alphanumeric characters, dots, hyphens, or underscores.
    - Returns 409 Conflict if the bucket already exists.
    - Returns 400 if bucket name is invalid.
    """
    try:
        validate_bucket_name(bucket)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(e))
    
    create_bucket_helper(bucket)
    return {"status": "success", "message": f"Bucket '{bucket}' created."}

@router.get("/buckets/{bucket}/quota", tags=["Buckets"])
@limiter.limit("60/minute")
def get_bucket_quota(request: Request, bucket: str, api_key: str = Security(get_api_key)):
    """
    Get quota information for a specific bucket.

    Returns current usage, quota limit, available space, and percent used.
    """
    try:
        validate_bucket_name(bucket)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(e))
    
    return check_bucket_quota(bucket)

@router.get("/buckets", response_model=BucketListResponse, tags=["Buckets"])
@limiter.limit("60/minute")
def list_buckets(request: Request, api_key: str = Security(get_api_key)):
    """
    List all existing buckets.

    Returns a list of bucket names.
    """
    return {"buckets": list_buckets_helper()}

@router.delete("/buckets/{bucket}", status_code=status.HTTP_204_NO_CONTENT, tags=["Buckets"])
@limiter.limit("30/minute")
def delete_bucket(request: Request, bucket: str, api_key: str = Security(get_api_key)):
    """
    Delete the specified bucket and all its contents.

    - Returns 404 if the bucket does not exist.
    - Returns 400 if bucket name is invalid.
    """
    try:
        validate_bucket_name(bucket)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(e))
    
    try:
        delete_bucket_helper(bucket)
    except ValueError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(e))
    return None

# -------------------------------
# Records Routes
# -------------------------------

@router.post("/buckets/{bucket}/records/", response_model=FileUploadResponse, tags=["Records"])
@limiter.limit("100/minute")
async def create_record(
    request: Request,
    bucket: str,
    file: UploadFile = File(...),
    ttl_seconds: Optional[int] = Form(None),
    metadata_json: Optional[str] = Form(None),
    api_key: str = Security(get_api_key)
):
    """
    Upload a new file record to the specified bucket.

    - **bucket**: Name of the bucket. If the bucket does not exist, it will be created automatically.
    - **file**: The file to upload.
    - **ttl_seconds**: Optional TTL (time to live) in seconds for the file. Defaults to 3600 seconds if omitted or invalid. Set to 0 to disable it.
    - **metadata_json**: Optional JSON string with additional metadata for the file.
    - **api_key**: API key for authorization.

    Returns the ID and accessible URL of the uploaded file.
    """
    try:
        validate_bucket_name(bucket)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(e))
    
    create_bucket_helper(bucket, exist_ok=True)
    ttl = ttl_seconds if ttl_seconds is not None and ttl_seconds >= 0 else 3600

    file_id = str(uuid.uuid4())
    try:
        safe_filename = validate_filename(file.filename)
    except ValueError as e:
        raise HTTPException(400, detail=str(e))
        
    temp_file = NamedTemporaryFile(delete=False)
    temp_path = temp_file.name
    temp_file.close()
    
    try:
        await save_uploadfile(file, temp_path)
        
        # Check bucket quota before proceeding
        file_size = os.path.getsize(temp_path)
        quota_check = check_bucket_quota(bucket, file_size)
        if not quota_check["allowed"]:
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=quota_check["error"]
            )

        metadata = None
        if metadata_json:
            try:
                metadata = json.loads(metadata_json)
            except json.JSONDecodeError:
                raise HTTPException(400, detail="Invalid JSON metadata")

        final_path = os.path.join(settings.STORAGE_DIR, bucket, safe_filename)
        os.makedirs(os.path.dirname(final_path), exist_ok=True)
        
        # Move file first, then insert metadata
        # If metadata insert fails, we can clean up the file
        shutil.move(temp_path, final_path)
        temp_path = None  # File moved successfully, don't clean up temp
        
        try:
            insert_file_metadata(file_id, safe_filename, bucket, ttl, metadata)
        except Exception as e:
            # Rollback: remove the file since metadata insert failed
            if os.path.exists(final_path):
                os.remove(final_path)
            raise HTTPException(500, detail=f"Failed to save metadata: {str(e)}")

        return {"id": file_id, "file_url": f"{request.base_url}files/{bucket}/{safe_filename}"}
        
    finally:
        # Clean up temp file if it still exists (error during upload)
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)

@router.get("/buckets/{bucket}/records/{record_id}", response_model=FileRecord, tags=["Records"])
@limiter.limit("120/minute")
def get_record(request: Request, bucket: str, record_id: str, api_key: str = Security(get_api_key)):
    """
    Retrieve detailed metadata and info for a single record by its ID in a bucket.

    - Returns 404 if the record is not found.
    """
    try:
        validate_bucket_name(bucket)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(e))
    
    record = get_file_metadata_by_id(record_id, bucket)
    if not record:
        raise HTTPException(404, detail="Record not found")
    return {
        "id": record["id"],
        "file_url": f"{request.base_url}files/{bucket}/{record['filename']}",
        "metadata": record.get("metadata"),
        "ttl_seconds": record.get("ttl_seconds"),
        "upload_time": record.get("upload_time"),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at")
    }

@router.delete("/buckets/{bucket}/records/{record_id}", response_model=StatusResponse, tags=["Records"])
@limiter.limit("60/minute")
def delete_record(request: Request, bucket: str, record_id: str, api_key: str = Security(get_api_key)):
    """
    Delete a record by ID from the specified bucket along with its file from storage.

    - Returns 404 if the record does not exist.
    """
    try:
        validate_bucket_name(bucket)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(e))
    
    record = get_file_metadata_by_id(record_id, bucket)
    if not record:
        raise HTTPException(404, detail="Record not found")

    remove_file_metadata(record_id, bucket)
    file_path = os.path.join(settings.STORAGE_DIR, bucket, record['filename'])
    if os.path.exists(file_path):
        os.remove(file_path)

    return {"status": "success", "message": f"File '{record['filename']}' deleted."}

@router.get("/buckets/{bucket}/records", response_model=List[FileRecordSummary], tags=["Records"])
@limiter.limit("60/minute")
def list_or_search_records(
    request: Request,
    bucket: str,
    key: Optional[str] = FastAPIQuery(None, description="Metadata key to filter by"),
    value: Optional[str] = FastAPIQuery(None, description="Metadata value to filter by"),
    value_type: str = FastAPIQuery("string", pattern="^(string|boolean|number|datetime)$", description="Type of metadata value"),
    limit: int = FastAPIQuery(50, ge=1, le=1000, description="Maximum number of records to return"),
    api_key: str = Security(get_api_key)
):
    """
    List or search records in a bucket, optionally filtered by metadata key/value.

    - **bucket**: Name of the bucket to search.
    - **key**: Metadata key to filter on.
    - **value**: Metadata value to match.
    - **value_type**: Type of the metadata value (string, boolean, number, datetime).
    - **limit**: Max number of records to return (default 50, max 1000).
    - Returns a list of file record summaries with ID and URL.
    """
    try:
        validate_bucket_name(bucket)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(e))
    
    records = search_metadata(bucket, key, value, value_type, limit)
    return [
        FileRecordSummary(
            id=record["id"],
            file_url=f"{request.base_url}files/{bucket}/{record['filename']}"
        ) for record in records
    ]

# -------------------------------
# Metadata Routes
# -------------------------------

@router.put("/buckets/{bucket}/records/{record_id}/metadata", response_model=StatusResponse, tags=["Metadata"])
@limiter.limit("60/minute")
def update_metadata(request: Request, bucket: str, record_id: str, metadata: Dict[str, Any], api_key: str = Security(get_api_key)):
    """
    Replace the entire metadata object for a given record.

    - Returns 404 if the file does not exist.
    """
    try:
        validate_bucket_name(bucket)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(e))
    
    if not update_metadata_helper(record_id, bucket, metadata):
        raise HTTPException(404, detail="File not found")
    return {"status": "success", "message": "Metadata updated."}

@router.patch("/buckets/{bucket}/records/{record_id}/metadata", tags=["Metadata"])
@limiter.limit("60/minute")
async def update_metadata_field(
    request: Request,
    bucket: str,
    record_id: str,
    update: MetadataFieldUpdate = ...,
    api_key: str = Security(get_api_key),
):
    """
    Update a single field in the metadata of a specific record.

    - **key**: Metadata field name to update.
    - **value**: New value for the field.
    - Returns 404 if the file is not found.
    - Returns 403 if API key is invalid.
    """
    try:
        validate_bucket_name(bucket)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(e))
    
    record = get_file_metadata_by_id(record_id, bucket)
    if not record:
        raise HTTPException(status_code=404, detail="File not found")

    metadata = record.get("metadata", {})
    metadata[update.key] = update.value

    updated = update_metadata_helper(record_id, bucket, metadata)
    if not updated:
        raise HTTPException(status_code=500, detail="Failed to update metadata")

    return {"message": "Metadata field updated", "metadata": metadata}
