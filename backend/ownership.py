"""Fail-closed ownership boundary for document-related collections.

Legacy records without owner_id are deliberately quarantined. Migration must use
verified ownership evidence; clients can never claim records by sending an ID.
"""
from contextvars import ContextVar
from fastapi import Depends, HTTPException, Request
from auth import require_auth
from db import db as raw_db

principal = ContextVar("document_principal", default=None)


async def owner_scope(request: Request, user=Depends(require_auth)):
    if request.headers.get("X-Client-Owner") and request.headers["X-Client-Owner"] != user["user_id"]:
        raise HTTPException(409, "Account changed; request cancelled")
    if user.get("deletion_pending"):
        raise HTTPException(409, "Account deletion is in progress")
    user = dict(user)
    token = principal.set(user)
    reservation = None
    try:
        from datetime import datetime, timezone, timedelta
        from subscriptions import SUBSCRIPTION_TIERS, get_free_tier_limits
        tier = SUBSCRIPTION_TIERS.get(user.get("subscription_tier"), {})
        limits = tier.get("limits", get_free_tier_limits())
        if request.url.path.endswith("/export"):
            fmt = request.query_params.get("format", "pdf").lower()
            formats = limits.get("export_formats", ["pdf", "txt"])
            if formats != "all" and "all" not in formats and fmt not in formats:
                raise HTTPException(403, "Your plan does not include this export format")
        if request.url.path in {"/api/scan", "/api/batch-scan", "/api/business-cards/scan"}:
            from usage import reserve_daily
            body = await request.json()
            units = len(body.get('images', [])) if request.url.path.endswith('/batch-scan') else 1
            reservation = await reserve_daily(user['user_id'], limits.get('scans_per_day', 5), units)
        doc_id = request.path_params.get("doc_id")
        if not doc_id and request.method in {"POST", "PUT", "PATCH"}:
            try:
                body = await request.json()
                doc_id = body.get("document_id") if isinstance(body, dict) else None
            except ValueError:
                pass
        if doc_id:
            doc = await raw_db.documents.find_one({"id": doc_id, "owner_id": user["user_id"]})
            if not doc:
                can_read_shared = request.method == 'GET' and request.url.path.endswith(doc_id) or request.method == 'POST' and request.url.path.endswith('/export')
                if can_read_shared:
                    from sharing import shared_document
                    doc = await shared_document(doc_id, user)
                    if doc:
                        user['_shared_document_id'] = doc_id
                        user['_shared_owner_id'] = doc['owner_id']
                if not doc:
                    raise HTTPException(404, "Document not found")
            if doc.get("crypto_state") == "cleanup" and request.method != "DELETE":
                raise HTTPException(423, "Plaintext object cleanup is in progress")
            is_delete = request.method == "DELETE" and request.url.path.endswith(doc_id)
            is_verify = request.url.path.endswith("/verify-password")
            is_decrypt = request.url.path.endswith(("/decrypt-document", "/remove-encryption"))
            if doc.get("is_locked") and not is_delete and not is_verify:
                password = request.headers.get("X-Document-Password", "")
                if not password and request.method == "DELETE" and request.url.path.endswith("/password"):
                    password = (await request.json()).get("password", "")
                from helpers import verify_password as verify_document_password
                if not password or not verify_document_password(password, doc.get("password_hash", "")):
                    raise HTTPException(423, "Document password required")
            if doc.get("is_encrypted") and not is_delete and not is_decrypt:
                raise HTTPException(423, "Decrypt the document through the security API first")
        yield user
    except Exception:
        if reservation:
            from usage import refund_daily
            await refund_daily(reservation)
        raise
    finally:
        principal.reset(token)


class OwnedCollection:
    def __init__(self, collection, name="documents"):
        self.collection = collection
        self.name = name

    def query(self, query=None, shared_read=False):
        user = principal.get()
        if not user:
            raise HTTPException(401, "Authentication required")
        identity = {"owner_id": user["user_id"]}
        if shared_read and self.name == 'documents' and user.get('_shared_document_id'):
            identity = {"$or": [identity, {"id": user['_shared_document_id'], "owner_id": user['_shared_owner_id']}]}
        return {"$and": [identity, query or {}, {"crypto_state": {"$ne": "cleanup"}}]}

    def find(self, query=None, *args, **kwargs):
        return self.collection.find(self.query(query), *args, **kwargs)

    async def find_one(self, query=None, *args, **kwargs):
        return await self.collection.find_one(self.query(query, shared_read=True), *args, **kwargs)

    async def count_documents(self, query=None, **kwargs):
        return await self.collection.count_documents(self.query(query), **kwargs)

    async def insert_one(self, document, **kwargs):
        self.query()
        document["owner_id"] = principal.get()["user_id"]
        document["_revision"] = 0
        return await self.collection.insert_one(document, **kwargs)

    async def update_one(self, query, update, **kwargs):
        if kwargs.get("upsert"):
            raise ValueError("Owned records must be created through insert_one")
        for changes in update.values():
            if isinstance(changes, dict) and any(k.split('.')[0] == "owner_id" for k in changes):
                raise HTTPException(400, "Ownership cannot be changed")
        if any(str(v).split('.')[0] == "owner_id" for v in update.get("$rename", {}).values()):
            raise HTTPException(400, "Ownership cannot be changed")
        update = {**update, "$inc": {**update.get("$inc", {}), "_revision": 1}}
        return await self.collection.update_one(self.query(query), update, **kwargs)

    async def delete_one(self, query, **kwargs):
        return await self.collection.delete_one(self.query(query), **kwargs)

    def aggregate(self, pipeline, **kwargs):
        # No cross-collection or write stages in user-facing aggregations.
        if any(next(iter(stage)) not in {"$match", "$group", "$sort", "$limit", "$project", "$count"} for stage in pipeline):
            raise HTTPException(400, "Unsupported aggregation")
        return self.collection.aggregate([{"$match": self.query()}, *pipeline], **kwargs)


class OwnedDatabase:
    def __getattr__(self, name):
        if name not in {"documents", "contacts", "signatures"}:
            raise AttributeError("Use the raw database only for explicitly scoped system operations")
        return OwnedCollection(raw_db[name], name)


owned_db = OwnedDatabase()
