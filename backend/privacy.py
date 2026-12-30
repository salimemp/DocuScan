"""Verified, durable deletion of user-owned data. No client-selected owner IDs."""
import asyncio
import hashlib
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Header
from pydantic import BaseModel, Field
from auth import require_auth
from db import db

privacy_router = APIRouter(prefix="/privacy", tags=["Privacy"])


class DeletionChallenge(BaseModel):
    scope: Literal["document", "documents", "account"]
    document_id: str | None = Field(default=None, max_length=100)


class ConfirmDeletion(DeletionChallenge):
    code: str = Field(pattern=r"^\d{8}$")
    confirmation: Literal["DELETE"]


def now():
    return datetime.now(timezone.utc)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


async def request_challenge(data, user):
    if data.scope == "document":
        if not data.document_id or not await db.documents.find_one({"id": data.document_id, "owner_id": user["user_id"]}):
            raise HTTPException(404, "Document not found")
    elif data.document_id:
        raise HTTPException(400, "Document ID is only valid for single-document deletion")
    # Atomically throttle per account, even across workers.
    cutoff = now() - timedelta(seconds=60)
    result = await db.users.update_one(
        {"user_id": user["user_id"], "$or": [{"deletion_code_sent_at": {"$lt": cutoff}}, {"deletion_code_sent_at": {"$exists": False}}]},
        {"$set": {"deletion_code_sent_at": now()}},
    )
    if not result.modified_count:
        raise HTTPException(429, "Wait one minute before requesting another code")
    key = os.environ.get("RESEND_API_KEY")
    if not key:
        raise HTTPException(503, "Verification email is unavailable; no data has been deleted")
    code = f"{secrets.randbelow(100_000_000):08d}"
    challenge_id = user["user_id"]
    await db.deletion_challenges.replace_one({"_id": challenge_id}, {
        "_id": challenge_id, "scope": data.scope, "document_id": data.document_id,
        "code_hash": digest(code), "attempts": 0, "expires_at": now() + timedelta(minutes=10),
    }, upsert=True)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            result = await client.post("https://api.resend.com/emails", headers={"Authorization": f"Bearer {key}"}, json={
                "from": os.environ.get("EMAIL_FROM", "DocScan Pro <noreply@docscanpro.app>"),
                "to": [user["email"]], "subject": "Confirm your DocScan Pro deletion request",
                "text": f"Your deletion confirmation code is {code}. It expires in 10 minutes. Scope: {data.scope}. If you did not request this, do not share the code.",
            })
            result.raise_for_status()
    except httpx.HTTPError:
        await db.deletion_challenges.delete_one({"_id": challenge_id})
        raise HTTPException(503, "Could not send verification email; no data has been deleted")
    return {"message": "Confirmation code sent to your account email", "expires_in": 600}


@privacy_router.post("/deletion-challenge")
async def deletion_challenge(data: DeletionChallenge, user=Depends(require_auth)):
    return await request_challenge(data, user)


async def consume_confirmation(data, user):
    query = {"_id": user["user_id"], "scope": data.scope, "document_id": data.document_id,
             "expires_at": {"$gt": now()}, "attempts": {"$lt": 5}}
    challenge = await db.deletion_challenges.find_one_and_update(query, {"$inc": {"attempts": 1}})
    if not challenge or not secrets.compare_digest(challenge["code_hash"], digest(data.code)):
        raise HTTPException(403, "Invalid or expired confirmation code")
    # Consume once, atomically; concurrent replay cannot schedule another deletion.
    result = await db.deletion_challenges.delete_one({"_id": user["user_id"], "code_hash": challenge["code_hash"]})
    if not result.deleted_count:
        raise HTTPException(403, "Confirmation code already used")


async def schedule_deletion(data, user):
    if user.get("deletion_pending"):
        raise HTTPException(409, "A bulk deletion is already in progress")
    if data.scope == "document" and not await db.documents.find_one({"id": data.document_id, "owner_id": user["user_id"]}):
        raise HTTPException(404, "Document not found")
    await consume_confirmation(data, user)
    job_id = str(uuid.uuid4())
    receipt = secrets.token_urlsafe(32)
    await db.deletion_jobs.insert_one({"_id": job_id, "owner_id": user["user_id"], "scope": data.scope,
        "document_id": data.document_id, "status": "pending", "created_at": now(), "receipt_hash": digest(receipt)})
    return {"job_id": job_id, "receipt": receipt, "status": "pending", "message": "Deletion queued; check status for completion"}


@privacy_router.post("/delete-data", status_code=202)
async def delete_data(data: ConfirmDeletion, user=Depends(require_auth)):
    return await schedule_deletion(data, user)


@privacy_router.get("/deletions/{job_id}")
async def deletion_status(job_id: str, x_deletion_receipt: str = Header(default="")):
    job = await db.deletion_jobs.find_one({"_id": job_id, "receipt_hash": digest(x_deletion_receipt)}, {"_id": 0, "status": 1, "scope": 1})
    if not job:
        raise HTTPException(404, "Deletion request not found")
    return job


def descriptors(value):
    if isinstance(value, dict):
        if value.get("kind") in {"r2", "s3"} and value.get("key"):
            yield value
        for nested in value.values():
            yield from descriptors(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from descriptors(nested)


async def erase_record(collection, record):
    from storage import get_storage
    seen = set()
    trusted_fields = {k: record[k] for k in ("image_descriptor", "image_thumbnail_descriptor", "crypto_sources") if k in record}
    for item in descriptors(trusted_fields):
        # A document body is untrusted. Never delete keys supplied as nested
        # metadata by a client; only server-owned upload prefixes are valid.
        if not item["key"].startswith(f"owners/{record['owner_id']}/"):
            raise RuntimeError("Legacy storage object requires verified ownership migration")
        key = (item.get("bucket"), item["key"])
        if key not in seen:
            await asyncio.to_thread(get_storage().delete_image, item)
            seen.add(key)
    await collection.delete_one({"_id": record["_id"], "owner_id": record["owner_id"]})
    if record.get('id'):
        await db.document_grants.delete_many({"document_id": record['id'], "owner_id": record['owner_id']})
        await db.image_cleanup_jobs.update_many({"document_id": record['id'], "owner_id": record['owner_id']}, {"$set": {"status": "completed", "completed_at": now()}, "$unset": {"sources": "", "owner_id": "", "document_id": ""}})


async def process_deletion(job):
    owner = job["owner_id"]
    scope = job["scope"]
    if scope != "document":
        # Prevent new writes before starting a bulk deletion; resumes after crashes.
        await db.users.update_one({"user_id": owner}, {"$set": {"deletion_pending": True}})
    if scope == "account":
        user = await db.users.find_one({"user_id": owner})
        if user and user.get("stripe_customer_id"):
            import stripe
            # Cancelling at the provider must succeed before removing local identity.
            customer = await asyncio.to_thread(stripe.Customer.delete, user["stripe_customer_id"])
            if not customer.get("deleted"):
                raise RuntimeError("Billing cancellation did not complete")
    query = {"owner_id": owner}
    if scope == "document":
        query["id"] = job["document_id"]
    async for record in db.documents.find(query):
        await erase_record(db.documents, record)
    if scope == "account":
        for name in ("contacts", "signatures"):
            async for record in db[name].find({"owner_id": owner}):
                await erase_record(db[name], record)
        for name in ("sessions", "password_resets", "email_verifications", "magic_links", "webauthn_challenges", "subscriptions", "used_refresh_tokens", "daily_usage"):
            await db[name].delete_many({"user_id": owner})
        await db.deletion_challenges.delete_one({"_id": owner})
        await db.checkout_intents.delete_many({"user_id": owner})
        # Remove personally supplied feedback/deletion requests associated with
        # the verified account email; never use a client-supplied email here.
        if user:
            for name in ("feedback", "deletion_requests"):
                await db[name].delete_many({"email": user["email"]})
        await db.document_grants.delete_many({"recipient_email": user['email']} if user else {"owner_id": owner})
        await db.users.delete_one({"user_id": owner})
    elif scope == "documents":
        await db.users.update_one({"user_id": owner}, {"$unset": {"deletion_pending": ""}})
    await db.deletion_jobs.update_one({"_id": job["_id"]}, {"$set": {"status": "completed", "completed_at": now()}, "$unset": {"owner_id": "", "document_id": "", "lease_until": ""}})


async def deletion_worker():
    from pymongo import ReturnDocument
    while True:
        # A long lease avoids duplicate workers; a crashed job is retried on restart.
        try:
            job = await db.deletion_jobs.find_one_and_update(
                {"status": {"$in": ["pending", "processing", "retry"]}, "$or": [{"lease_until": {"$lt": now()}}, {"lease_until": {"$exists": False}}]},
                {"$set": {"status": "processing", "lease_until": now() + timedelta(hours=1)}},
                return_document=ReturnDocument.AFTER)
        except Exception:
            await asyncio.sleep(5)
            continue
        if not job:
            await asyncio.sleep(5)
            continue
        try:
            await process_deletion(job)
        except Exception:
            # Keep private failure details out of the API; retain work for retry.
            import logging
            logging.getLogger(__name__).exception("Deletion job failed: %s", job["_id"])
            await db.deletion_jobs.update_one({"_id": job["_id"]}, {"$set": {"status": "retry", "lease_until": now() + timedelta(minutes=5)}})
