"""Failure-path tests for rotation, migration, external images and read grants."""
import base64
import copy
import io
import json
import os
from pathlib import Path
import secrets
import types
import unittest
from unittest.mock import patch
from contextvars import ContextVar

from test_security_regressions import definitions, HTTPException, FakeCollection, ImmediateAsyncCase


class RotationTests(unittest.TestCase):
    def namespace(self, environment):
        return definitions('session_keys.py', {'load_keyring', 'verification_key', 'signing_key'}, {
            'json': json, 'os': types.SimpleNamespace(environ=environment), '_development_key': 'd' * 48})

    def test_active_key_is_used(self):
        ns = self.namespace({'JWT_KEYS_JSON': json.dumps({'next': 'n'*48}), 'JWT_ACTIVE_KID': 'next'})
        self.assertEqual(ns['signing_key'](), ('next', 'n'*48))

    def test_revoked_key_cannot_verify(self):
        ns = self.namespace({'JWT_KEYS_JSON': json.dumps({'old': 'o'*48, 'next': 'n'*48}), 'JWT_ACTIVE_KID': 'next', 'JWT_REVOKED_KIDS': 'old'})
        with self.assertRaises(ValueError):
            ns['verification_key']('old')

    def test_missing_kid_is_rejected(self):
        ns = self.namespace({'JWT_SECRET': 'n'*48})
        with self.assertRaises(ValueError):
            ns['verification_key'](None)

    def test_missing_production_key_fails(self):
        with self.assertRaises(RuntimeError):
            self.namespace({})['signing_key']()

    def test_active_revoked_key_fails_startup(self):
        with self.assertRaises(RuntimeError):
            self.namespace({'JWT_SECRET': 'n'*48, 'JWT_REVOKED_KIDS': 'primary'})['signing_key']()

    def test_short_key_fails(self):
        with self.assertRaises(RuntimeError):
            self.namespace({'JWT_SECRET': 'short'})['signing_key']()


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.ns = definitions('admin/migrate_ownership.py', {'validate_manifest', 'fingerprint'}, {
            'json': json, 'hashlib': __import__('hashlib'), 'COLLECTIONS': {'documents', 'contacts', 'signatures'}})
        self.manifest = {'schema_version': 1, 'records': [{'collection': 'documents', 'record_id': 'legacy-1',
            'owner_id': 'alice', 'expected_sha256': 'a'*64,
            'evidence': {'kind': 'ingest_audit', 'reference': 'audit-entry-1', 'reviewed_by': 'reviewer', 'sha256': 'b'*64}}]}

    def test_valid_approved_mapping(self):
        digest = self.ns['fingerprint'](self.manifest)
        self.assertEqual(self.ns['validate_manifest'](self.manifest, digest), digest)

    def test_manifest_change_after_approval_rejected(self):
        digest = self.ns['fingerprint'](self.manifest)
        self.manifest['records'][0]['owner_id'] = 'bob'
        with self.assertRaises(ValueError):
            self.ns['validate_manifest'](self.manifest, digest)

    def test_unverified_ownership_rejected(self):
        self.manifest['records'][0]['evidence']['kind'] = 'knows_document_uuid'
        with self.assertRaises(ValueError):
            self.ns['validate_manifest'](self.manifest)

    def test_duplicate_mapping_rejected(self):
        self.manifest['records'].append(copy.deepcopy(self.manifest['records'][0]))
        with self.assertRaises(ValueError):
            self.ns['validate_manifest'](self.manifest)

    def test_unknown_collection_rejected(self):
        self.manifest['records'][0]['collection'] = 'users'
        with self.assertRaises(ValueError):
            self.ns['validate_manifest'](self.manifest)

    def test_legacy_object_is_retained_when_any_record_still_references_it(self):
        ns = definitions('admin/migrate_ownership.py', {'references_source'})
        source = {'bucket': 'private', 'key': 'legacy/object-1', 'url': 'https://old.example/image'}
        self.assertTrue(ns['references_source']({'pages': [{'url': 'https://bucket/legacy%2Fobject-1?signature=expired'}]}, source))
        self.assertTrue(ns['references_source']({'descriptor': {'bucket': 'private', 'key': 'legacy/object-1'}}, source))
        self.assertFalse(ns['references_source']({'image_url': 'data:image/jpeg;base64,aA=='}, source))


class ExternalImagesTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.storage = types.SimpleNamespace(bucket='private', public_base='', _client=types.SimpleNamespace(get_object=self.get_object))
        self.document = {'id': 'doc-1', 'owner_id': 'alice', 'image_url': 'https://expired.example/old',
            'image_descriptor': {'kind': 's3', 'bucket': 'private', 'key': 'owners/alice/scans/one', 'url': 'https://expired.example/old', 'content_type': 'image/jpeg'}}
        self.ns = definitions('external_images.py', {'managed_assets', 'materialize_managed_images'}, {
            'copy': copy, 'base64': base64, 'json': json, 'MAX_OBJECT_BYTES': 1000, 'MAX_ENVELOPE_BYTES': 8000,
            'IMAGE_FIELDS': {'image_url', 'image_thumbnail_url', 'imageUri', 'url'}})

    def get_object(self, **kwargs):
        self.calls.append(kwargs)
        return {'ContentLength': 5, 'Body': io.BytesIO(b'image')}

    def materialize(self):
        with patch.dict(os.environ, {'STORAGE_PRIVATE_CONFIRMED': 'true'}):
            return self.ns['materialize_managed_images'](self.document, self.storage)

    def test_actual_image_bytes_replace_url_and_descriptor(self):
        result, sources = self.materialize()
        self.assertEqual(result['image_descriptor']['kind'], 'inline')
        self.assertEqual(base64.b64decode(result['image_url'].split(',')[1]), b'image')
        self.assertEqual(len(sources), 1)
        self.assertNotIn('owners/alice/scans/one', json.dumps(result))
        self.assertEqual(self.calls, [{'Bucket': 'private', 'Key': 'owners/alice/scans/one'}])

    def test_foreign_owner_key_is_never_read(self):
        self.document['image_descriptor']['key'] = 'owners/bob/scans/one'
        with self.assertRaises(HTTPException): self.materialize()
        self.assertEqual(self.calls, [])

    def test_foreign_bucket_is_never_read(self):
        self.document['image_descriptor']['bucket'] = 'foreign'
        with self.assertRaises(HTTPException): self.materialize()
        self.assertEqual(self.calls, [])

    def test_arbitrary_url_is_never_fetched(self):
        self.document.pop('image_descriptor')
        self.document['image_url'] = 'http://169.254.169.254/latest/meta-data/'
        with self.assertRaises(HTTPException): self.materialize()
        self.assertEqual(self.calls, [])

    def test_public_object_storage_refused(self):
        self.storage.public_base = 'https://public.example'
        with self.assertRaises(HTTPException): self.materialize()
        self.assertEqual(self.calls, [])

    def test_oversized_object_refused(self):
        self.ns['MAX_OBJECT_BYTES'] = 3
        with self.assertRaises(HTTPException) as error: self.materialize()
        self.assertEqual(error.exception.status_code, 413)

    def test_oversized_envelope_refused(self):
        self.ns['MAX_ENVELOPE_BYTES'] = 20
        with self.assertRaises(HTTPException) as error: self.materialize()
        self.assertEqual(error.exception.status_code, 413)


class SharedAccessTests(ImmediateAsyncCase):
    async def test_read_grant_does_not_authorize_delete(self):
        principal = ContextVar('sharing_test', default=None)
        principal.set({'user_id': 'bob', '_shared_document_id': 'a-document', '_shared_owner_id': 'alice'})
        ns = definitions('ownership.py', {'OwnedCollection'}, {'principal': principal})
        raw = FakeCollection()
        collection = ns['OwnedCollection'](raw)
        await collection.find_one({'id': 'a-document'})
        self.assertIn('$or', raw.calls[-1][1]['$and'][0])
        await collection.delete_one({'id': 'a-document'})
        self.assertEqual(raw.calls[-1][1]['$and'][0], {'owner_id': 'bob'})


class CleanupTests(ImmediateAsyncCase):
    def setup_namespace(self, fail=False):
        source = {'kind': 's3', 'bucket': 'private', 'key': 'owners/alice/scans/one'}
        jobs = FakeCollection({'_id': 'operation', 'owner_id': 'alice', 'document_id': 'doc', 'status': 'prepared', 'sources': [source]})
        documents = FakeCollection({'_id': 'record', 'id': 'doc', 'owner_id': 'alice', 'is_encrypted': True, 'crypto_cleanup_id': 'operation'})
        def delete(descriptor):
            if fail:
                raise RuntimeError('storage unavailable')
        storage = types.SimpleNamespace(bucket='private', delete_image=delete)
        async def immediate(function, *args):
            return function(*args)
        ns = definitions('external_images.py', {'finish_cleanup'}, {'db': types.SimpleNamespace(image_cleanup_jobs=jobs, documents=documents),
            'get_storage': lambda: storage, 'asyncio': types.SimpleNamespace(to_thread=immediate)})
        return ns, documents, jobs

    async def test_failed_plaintext_cleanup_cannot_mark_encryption_complete(self):
        ns, documents, jobs = self.setup_namespace(fail=True)
        with self.assertRaises(RuntimeError):
            await ns['finish_cleanup']('operation')
        self.assertFalse(any(c[0] == 'update_one' for c in documents.calls))
        self.assertFalse(any(c[0] == 'update_one' for c in jobs.calls))

    async def test_successful_cleanup_marks_ready_after_storage_delete(self):
        ns, documents, jobs = self.setup_namespace()
        self.assertTrue(await ns['finish_cleanup']('operation'))
        self.assertEqual(documents.calls[-1][2]['$set']['crypto_state'], 'ready')
        self.assertEqual(jobs.calls[-1][2]['$set']['status'], 'completed')


class CredentialAuditTests(ImmediateAsyncCase):
    def test_audit_reports_fingerprints_without_secret_values(self):
        ns = definitions('admin/rotate_credentials.py', {'audit_environment'}, {'hashlib': __import__('hashlib'), 'VARIABLES': ('GEMINI_API_KEY', 'JWT_SECRET')})
        result = ns['audit_environment']({'GEMINI_API_KEY': 'private-provider-value', 'JWT_SECRET': 'private-signing-value'})
        self.assertNotIn('private-provider-value', json.dumps(result))
        self.assertNotIn('private-signing-value', json.dumps(result))
        self.assertTrue(result['GEMINI_API_KEY']['configured'])

    async def test_document_grant_does_not_expose_signatures(self):
        principal = ContextVar('sharing_test', default=None)
        principal.set({'user_id': 'bob', '_shared_document_id': 'a-document', '_shared_owner_id': 'alice'})
        ns = definitions('ownership.py', {'OwnedCollection'}, {'principal': principal})
        raw = FakeCollection()
        await ns['OwnedCollection'](raw, 'signatures').find_one({})
        self.assertEqual(raw.calls[-1][1]['$and'][0], {'owner_id': 'bob'})
