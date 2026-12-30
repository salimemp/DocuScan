"""Evidence-bound legacy migration. Dry-run by default; no ownership guesses.

Run from backend: python -m admin.migrate_ownership --inventory inventory.json
An approved manifest must map each record to an existing user and bind the
exact inventory fingerprint. Applying also requires maintenance mode.
"""
import argparse
import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
from datetime import datetime, timezone

COLLECTIONS = {"documents", "contacts", "signatures"}


def fingerprint(record):
    encoded = json.dumps(record, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def validate_manifest(manifest, approved_hash=None):
    if manifest.get("schema_version") != 1 or not isinstance(manifest.get("records"), list):
        raise ValueError("Expected schema_version 1 and a records list")
    digest = fingerprint(manifest)
    if approved_hash is not None and not __import__('secrets').compare_digest(digest, approved_hash):
        raise ValueError("Manifest does not match the approved SHA-256")
    seen = set()
    for item in manifest["records"]:
        identity = (item.get("collection"), item.get("record_id"))
        if identity[0] not in COLLECTIONS or not isinstance(identity[1], str) or not identity[1] or identity in seen:
            raise ValueError("Invalid or duplicate record mapping")
        seen.add(identity)
        if not isinstance(item.get("owner_id"), str) or not item["owner_id"]:
            raise ValueError("An existing owner_id is required")
        evidence = item.get("evidence", {})
        lookup = item.get('lookup', {'field': 'id'})
        if lookup.get('field') not in {'id', '_id'} or lookup.get('bson_type', 'string') not in {'string', 'objectid'}:
            raise ValueError('Unsupported record lookup identity')
        if evidence.get("kind") not in {"ingest_audit", "signed_backup", "verified_support_case"}:
            raise ValueError("Ownership needs independently verified evidence")
        for value in (item.get("expected_sha256"), evidence.get("sha256")):
            if not isinstance(value, str) or len(value) != 64 or any(c not in '0123456789abcdef' for c in value):
                raise ValueError("Record and evidence SHA-256 values are required")
        if not evidence.get("reference") or not evidence.get("reviewed_by"):
            raise ValueError("Evidence reference and reviewer are required")
    return digest


def record_query(item):
    lookup = item.get('lookup', {'field': 'id', 'bson_type': 'string'})
    value = item['record_id']
    if lookup.get('bson_type') == 'objectid':
        from bson import ObjectId
        value = ObjectId(value)
    return {lookup['field']: value}


def storage_descriptors(record):
    for field in ("image_descriptor", "image_thumbnail_descriptor"):
        descriptor = record.get(field)
        if isinstance(descriptor, dict) and descriptor.get("kind") in {"s3", "r2"}:
            yield descriptor


async def rekey_images(database, collection, record, item, apply):
    from storage import get_storage
    storage = get_storage()
    if not hasattr(storage, "bucket"):
        if list(storage_descriptors(record)):
            raise ValueError("Legacy objects require the configured object storage backend")
        return record
    if storage.public_base or os.environ.get("STORAGE_PRIVATE_CONFIRMED") != "true":
        raise ValueError("Private storage must be verified before rekeying")
    proofs = {(p['bucket'], p['key']): p['sha256'] for p in item.get('objects', [])}
    replacement_map, url_map = {}, {}
    for descriptor in storage_descriptors(record):
        old_key = descriptor['key']
        if old_key.startswith(f"owners/{item['owner_id']}/"):
            continue
        identity = (descriptor.get('bucket'), old_key)
        if identity[0] != storage.bucket or identity not in proofs:
            raise ValueError("Each legacy object needs a configured bucket and approved content SHA-256")
        response = await asyncio.to_thread(storage._client.get_object, Bucket=storage.bucket, Key=old_key)
        try:
            data = response['Body'].read(10 * 1024 * 1024 + 1)
        finally:
            response['Body'].close()
        if len(data) > 10 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != proofs[identity]:
            raise ValueError("Legacy object fingerprint/size mismatch")
        new_key = f"owners/{item['owner_id']}/migrated/{hashlib.sha256((identity[0]+':'+old_key+':'+item['collection']+':'+item['record_id']).encode()).hexdigest()}"
        new_descriptor = {**descriptor, 'key': new_key, 'url': storage._public_url(new_key)}
        replacement_map[identity] = new_descriptor
        if descriptor.get('url'):
            url_map[descriptor['url']] = new_descriptor['url']
        if apply:
            await asyncio.to_thread(storage._client.put_object, Bucket=storage.bucket, Key=new_key, Body=data,
                ContentType=descriptor.get('content_type', 'image/jpeg'), CacheControl='private, no-store')
            await database.ownership_migrations.update_one({'_id': item['_audit_id']}, {'$addToSet': {'legacy_sources': descriptor}})

    for field, descriptor_field in (('image_url', 'image_descriptor'), ('image_thumbnail_url', 'image_thumbnail_descriptor')):
        source = record.get(descriptor_field, {})
        replacement = replacement_map.get((source.get('bucket'), source.get('key')))
        if replacement and record.get(field):
            url_map[record[field]] = replacement['url']

    def rewrite(value):
        if isinstance(value, dict):
            identity = (value.get('bucket'), value.get('key'))
            if identity in replacement_map:
                return replacement_map[identity]
            return {k: rewrite(v) for k, v in value.items()}
        if isinstance(value, list):
            return [rewrite(v) for v in value]
        return url_map.get(value, value) if isinstance(value, str) else value
    return rewrite(copy.deepcopy(record))


def references_source(value, source):
    if isinstance(value, dict):
        if value.get('key') == source['key'] and value.get('bucket') == source['bucket']:
            return True
        return any(references_source(nested, source) for nested in value.values())
    if isinstance(value, list):
        return any(references_source(nested, source) for nested in value)
    if isinstance(value, str):
        from urllib.parse import unquote
        return source['key'] in unquote(value) or bool(source.get('url') and source['url'] == value)
    return False


async def purge_legacy_sources(database, manifest_hash):
    from storage import get_storage
    storage = get_storage()
    removed, retained = 0, 0
    async for audit in database.ownership_migrations.find({'manifest_sha256': manifest_hash, 'status': 'applied'}):
        for source in audit.get('legacy_sources', []):
            if source.get('bucket') != storage.bucket:
                raise ValueError('Unexpected legacy source bucket')
            referenced = False
            for collection in sorted(COLLECTIONS):
                async for record in database[collection].find({}):
                    if references_source(record, source):
                        referenced = True
                        break
                if referenced:
                    break
            if referenced:
                retained += 1
                continue
            await asyncio.to_thread(storage.delete_image, source)
            await database.ownership_migrations.update_one({'_id': audit['_id']}, {'$pull': {'legacy_sources': source}})
            removed += 1
    return {'unreferenced_objects_removed': removed, 'referenced_objects_retained': retained}


async def run(args):
    from db import db
    if args.inventory:
        inventory = []
        for name in sorted(COLLECTIONS):
            async for record in db[name].find({"$or": [{"owner_id": {"$exists": False}}, {"owner_id": None}]}):
                identity = record.get('id', record['_id'])
                inventory.append({"collection": name, "record_id": str(identity),
                    "lookup": {"field": 'id' if record.get('id') else '_id', "bson_type": 'objectid' if type(identity).__name__ == 'ObjectId' else 'string'}, "expected_sha256": fingerprint(record),
                    "owner_id": None, "objects": [{"bucket": d.get('bucket'), "key": d.get('key'), "sha256": None} for d in storage_descriptors(record)]})
        Path(args.inventory).write_text(json.dumps({"schema_version": 1, "records": inventory}, indent=2))
        print(json.dumps({"inventory_records": len(inventory), "status": "unassigned; verified evidence required"}))
        return
    manifest = json.loads(Path(args.manifest).read_text())
    approved = validate_manifest(manifest, args.approved_manifest_sha256 if args.apply else None)
    if args.apply and (os.environ.get('MAINTENANCE_MODE') != 'true' or not args.approved_manifest_sha256):
        raise ValueError("Applying requires MAINTENANCE_MODE=true and --approved-manifest-sha256")
    report = []
    # Preflight every mapping before the first mutation.
    pending = []
    for item in manifest['records']:
        record = await db[item['collection']].find_one(record_query(item))
        audit_id = hashlib.sha256((approved+item['collection']+item['record_id']).encode()).hexdigest()
        if record and record.get('owner_id') == item['owner_id'] and record.get('ownership_migration_id') == audit_id:
            report.append({'collection': item['collection'], 'record_id': item['record_id'], 'status': 'already_applied'})
            continue
        if not record or record.get('owner_id') is not None or fingerprint(record) != item['expected_sha256']:
            raise ValueError("Mapping targets a missing, changed or already-owned record")
        if not await db.users.find_one({'user_id': item['owner_id'], 'deletion_pending': {'$ne': True}}):
            raise ValueError("Mapped owner does not exist or is being deleted")
        pending.append((item, record, audit_id))
    for item, record, audit_id in pending:
        item = {**item, '_audit_id': audit_id}
        updated = {**record, 'owner_id': item['owner_id'], 'ownership_migration_id': audit_id, '_revision': record.get('_revision', 0) + 1}
        updated.setdefault('id', item['record_id'])
        if item['collection'] == 'documents' and not updated.get('created_at'):
            created = record.get('scannedAt') or item.get('verified_created_at')
            if isinstance(created, str):
                created = datetime.fromisoformat(created.replace('Z', '+00:00'))
            if not isinstance(created, datetime):
                raise ValueError('Legacy document needs a verified created_at timestamp')
            updated['created_at'] = created
            updated.setdefault('document_type', 'general_document')
        if args.apply:
            await db.ownership_migrations.update_one({'_id': audit_id}, {'$setOnInsert': {'collection': item['collection'], 'record_id': item['record_id'], 'owner_id': item['owner_id'], 'evidence': item['evidence'], 'manifest_sha256': approved, 'status': 'prepared', 'created_at': datetime.now(timezone.utc)}}, upsert=True)
        if args.rekey_images:
            updated = await rekey_images(db, item['collection'], updated, item, args.apply)
        if args.apply:
            result = await db[item['collection']].replace_one({'_id': record['_id'], '$expr': {'$eq': ['$$ROOT', {'$literal': record}]}}, updated)
            if not result.modified_count:
                raise ValueError("Record changed during migration; no ownership overwrite performed")
            await db.ownership_migrations.update_one({'_id': audit_id}, {'$set': {'status': 'applied', 'applied_at': datetime.now(timezone.utc)}})
        report.append({'collection': item['collection'], 'record_id': item['record_id'], 'status': 'applied' if args.apply else 'validated_dry_run'})
    cleanup = 'Not requested; use --apply --purge-legacy after reviewed rekeying'
    if args.purge_legacy:
        if not args.apply:
            raise ValueError('--purge-legacy requires --apply and the approved manifest hash')
        cleanup = await purge_legacy_sources(db, approved)
    print(json.dumps({'manifest_sha256': approved, 'results': report, 'legacy_object_cleanup': cleanup}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument('--inventory')
    choice.add_argument('--manifest')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--approved-manifest-sha256')
    parser.add_argument('--rekey-images', action='store_true')
    parser.add_argument('--purge-legacy', action='store_true')
    asyncio.run(run(parser.parse_args()))
