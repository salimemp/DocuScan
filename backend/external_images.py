"""Move managed external images into the encrypted document envelope.

No arbitrary URLs are fetched. A durable cleanup record is committed before
plaintext objects are removed; completion is reported only after removal.
"""
import asyncio
import base64
import copy
import json
import uuid
from datetime import datetime, timezone
from fastapi import HTTPException
from db import db
from storage import get_storage

MAX_OBJECT_BYTES = 6 * 1024 * 1024
MAX_ENVELOPE_BYTES = 8 * 1024 * 1024
IMAGE_FIELDS = {"image_url", "image_thumbnail_url", "image_thumbnail", "image", "imageUri"}


def managed_assets(document, owner, storage):
    """Accept only descriptors under this owner's configured storage bucket."""
    assets = {}
    def walk(value):
        if isinstance(value, dict):
            if value.get("kind") in {"r2", "s3"}:
                key = value.get("key", "")
                if value.get("bucket") != storage.bucket or not key.startswith(f"owners/{owner}/"):
                    raise HTTPException(409, "External image requires verified ownership migration")
                assets[key] = value
            else:
                for nested in value.values():
                    walk(nested)
        elif isinstance(value, list):
            for nested in value:
                walk(nested)
    # Only canonical storage descriptors are trusted; structured_fields is
    # client content and cannot grant access to arbitrary storage objects.
    for field in ("image_descriptor", "image_thumbnail_descriptor"):
        if document.get(field):
            walk(document[field])
    return assets


def materialize_managed_images(document, storage):
    owner = document["owner_id"]
    if not hasattr(storage, "bucket"):
        assets = {}
    else:
        if storage.public_base or __import__('os').environ.get('STORAGE_PRIVATE_CONFIRMED') != 'true':
            raise HTTPException(409, "Private object storage must be verified before external-image encryption")
        assets = managed_assets(document, owner, storage)
    replacements, total = {}, 0
    for key, descriptor in assets.items():
        response = storage._client.get_object(Bucket=storage.bucket, Key=key)
        body = response["Body"]
        try:
            if response.get("ContentLength", 0) > MAX_OBJECT_BYTES:
                raise HTTPException(413, "External image exceeds the encryption size limit")
            data = body.read(MAX_OBJECT_BYTES + 1)
        finally:
            body.close()
        total += len(data)
        if len(data) > MAX_OBJECT_BYTES or total > MAX_OBJECT_BYTES:
            raise HTTPException(413, "External images exceed the combined encryption size limit")
        mime = descriptor.get("content_type", "image/jpeg")
        if mime not in {"image/jpeg", "image/png", "image/webp", "image/tiff", "image/bmp"}:
            raise HTTPException(422, "Unsupported external image type")
        inline = {"kind": "inline", "content_type": mime, "url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}
        replacements[key] = inline

    urls = {asset.get("url"): replacements[key]["url"] for key, asset in assets.items() if asset.get("url")}
    # Canonical URL fields can differ from an old descriptor's expired URL.
    for url_field, descriptor_field in (("image_url", "image_descriptor"), ("image_thumbnail_url", "image_thumbnail_descriptor")):
        descriptor = document.get(descriptor_field, {})
        if document.get(url_field) and descriptor.get("key") in replacements:
            urls[document[url_field]] = replacements[descriptor["key"]]["url"]

    def replace(value, field=""):
        if isinstance(value, dict):
            if value.get("kind") in {"s3", "r2"}:
                if value.get("key") not in replacements:
                    raise HTTPException(409, "Unmanaged image descriptor cannot be encrypted")
                return replacements[value["key"]]
            return {key: replace(nested, key) for key, nested in value.items()}
        if isinstance(value, list):
            return [replace(nested, field) for nested in value]
        if isinstance(value, str) and value in urls:
            return urls[value]
        if isinstance(value, str) and field in IMAGE_FIELDS and value.startswith(("https://", "http://")):
            raise HTTPException(409, "Unmanaged image URL cannot be encrypted; import it through authenticated storage first")
        return value

    result = replace(copy.deepcopy(document))
    if len(json.dumps(result, default=str).encode()) > MAX_ENVELOPE_BYTES:
        raise HTTPException(413, "Document exceeds the encrypted envelope limit")
    return result, list(assets.values())


async def prepare_cleanup(document, sources):
    if not sources:
        return None
    operation = str(uuid.uuid4())
    await db.image_cleanup_jobs.insert_one({"_id": operation, "document_id": document["id"], "owner_id": document["owner_id"],
        "sources": sources, "status": "prepared", "created_at": datetime.now(timezone.utc)})
    return operation


async def finish_cleanup(operation):
    job = await db.image_cleanup_jobs.find_one({"_id": operation})
    if not job or job.get("status") == "completed":
        return True
    document = await db.documents.find_one({"id": job["document_id"], "owner_id": job["owner_id"], "crypto_cleanup_id": operation, "is_encrypted": True})
    if not document:
        # A job is actionable only after its encrypted envelope is committed.
        return False
    storage = get_storage()
    for source in job["sources"]:
        if source.get("bucket") != storage.bucket or not source.get("key", "").startswith(f"owners/{job['owner_id']}/"):
            raise RuntimeError("Invalid cleanup source")
        await asyncio.to_thread(storage.delete_image, source)
    await db.documents.update_one({"_id": document["_id"], "crypto_cleanup_id": operation},
        {"$set": {"crypto_state": "ready"}, "$unset": {"crypto_sources": ""}})
    await db.image_cleanup_jobs.update_one({"_id": operation}, {"$set": {"status": "completed", "completed_at": datetime.now(timezone.utc)}, "$unset": {"sources": "", "owner_id": "", "document_id": ""}})
    return True


async def retry_image_cleanup():
    while True:
        try:
            async for job in db.image_cleanup_jobs.find({"status": {"$in": ["prepared", "pending"]}}).limit(100):
                try:
                    await finish_cleanup(job["_id"])
                except Exception:
                    # Deletion is idempotent; keep the source list for retries.
                    await db.image_cleanup_jobs.update_one({"_id": job["_id"]}, {"$set": {"status": "pending"}})
        except Exception:
            pass
        await asyncio.sleep(10)
