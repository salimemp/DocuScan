"""Explicit, expiring, authenticated read grants. Never grant mutation rights."""
import hashlib
from datetime import datetime, timezone, timedelta
from fastapi import HTTPException
from db import db


async def create_read_grant(document_id, owner, recipient_email):
    email = recipient_email.strip().lower()
    identity = hashlib.sha256(f"{document_id}:{email}".encode()).hexdigest()
    await db.document_grants.update_one({"_id": identity}, {"$set": {
        "document_id": document_id, "owner_id": owner["user_id"], "recipient_email": email,
        "permission": "read", "expires_at": datetime.now(timezone.utc) + timedelta(days=7), "revoked": False,
    }}, upsert=True)
    return identity


async def shared_document(document_id, user):
    if not user.get("email_verified"):
        return None
    grant = await db.document_grants.find_one({"document_id": document_id, "recipient_email": user['email'].lower(),
        "permission": "read", "revoked": False, "expires_at": {"$gt": datetime.now(timezone.utc)}})
    if not grant:
        return None
    return await db.documents.find_one({"id": document_id, "owner_id": grant['owner_id']})
