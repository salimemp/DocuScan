"""Security regression tests using fake persistence; no network or live data.

The extraction harness executes the actual production definitions, allowing
these policy tests to run with stdlib alone in restricted workspaces. CI also
runs the application integration tests with its normal dependencies.
"""
import ast
import asyncio
import hashlib
import json
from pathlib import Path
from contextvars import ContextVar
from datetime import datetime, timezone, timedelta
from html import escape
import secrets
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]


class HTTPException(Exception):
    def __init__(self, status_code, detail):
        self.status_code, self.detail = status_code, detail
        super().__init__(detail)


def definitions(path, names, namespace=None):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    selected = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in names:
            node.decorator_list = []
            selected.append(node)
    scope = {"HTTPException": HTTPException, "Depends": lambda x: None, "Header": lambda *a, **kw: None,
             "Dict": dict, "Optional": __import__('typing').Optional, "Request": object,
             "datetime": datetime, "timezone": timezone, "timedelta": timedelta,
             "secrets": secrets, "hashlib": hashlib, "escape": escape}
    scope.update(namespace or {})
    exec(compile(ast.Module(body=selected, type_ignores=[]), path, "exec"), scope)
    return scope


class FakeCollection:
    def __init__(self, record=None):
        self.record = record
        self.calls = []

    def find(self, query, *args, **kwargs):
        self.calls.append(("find", query)); return self

    async def find_one(self, query, *args, **kwargs):
        self.calls.append(("find_one", query)); return self.record

    async def insert_one(self, document, **kwargs):
        self.calls.append(("insert_one", document)); return document

    async def update_one(self, query, update, **kwargs):
        self.calls.append(("update_one", query, update)); return types.SimpleNamespace(modified_count=1)

    async def delete_one(self, query, **kwargs):
        self.calls.append(("delete_one", query)); return types.SimpleNamespace(deleted_count=1)

    async def find_one_and_update(self, query, update, **kwargs):
        self.calls.append(("claim", query, update)); return self.record

    def aggregate(self, pipeline, **kwargs):
        self.calls.append(("aggregate", pipeline)); return self


class ImmediateAsyncCase(unittest.TestCase):
    """Drive fake-I/O coroutines without opening Windows event-loop sockets."""
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        import inspect
        for name, method in list(cls.__dict__.items()):
            if name.startswith("test_") and inspect.iscoroutinefunction(method):
                def run(self, method=method):
                    coroutine = method(self)
                    try:
                        while True:
                            result = coroutine.send(None)
                            if result is not None:
                                raise AssertionError("Unexpected real I/O in fake-persistence test")
                    except StopIteration:
                        pass
                setattr(cls, name, run)


class OwnershipTests(ImmediateAsyncCase):
    def setUp(self):
        self.principal = ContextVar("test_owner", default=None)
        self.cls = definitions("ownership.py", {"OwnedCollection"}, {"principal": self.principal})["OwnedCollection"]
        self.raw = FakeCollection()
        self.collection = self.cls(self.raw)

    async def test_anonymous_read_fails_closed(self):
        with self.assertRaises(HTTPException) as error:
            await self.collection.find_one({"id": "victim"})
        self.assertEqual(error.exception.status_code, 401)
        self.assertEqual(self.raw.calls, [])

    async def test_owner_constraint_cannot_be_overridden_by_query(self):
        self.principal.set({"user_id": "alice"})
        await self.collection.find_one({"owner_id": "bob", "$or": [{}, {"id": "x"}]})
        query = self.raw.calls[-1][1]
        self.assertEqual(query["$and"][0], {"owner_id": "alice"})
        self.assertEqual(query["$and"][-1], {"crypto_state": {"$ne": "cleanup"}})

    async def test_creation_ignores_claimed_owner(self):
        self.principal.set({"user_id": "alice"})
        doc = {"owner_id": "bob", "id": "a"}
        await self.collection.insert_one(doc)
        self.assertEqual(doc["owner_id"], "alice")

    async def test_delete_is_scoped(self):
        self.principal.set({"user_id": "alice"})
        await self.collection.delete_one({"id": "bob-document"})
        self.assertEqual(self.raw.calls[-1][1]["$and"][0], {"owner_id": "alice"})

    async def test_ownership_mutation_rejected(self):
        self.principal.set({"user_id": "alice"})
        for update in ({"$set": {"owner_id": "bob"}}, {"$unset": {"owner_id": ""}}, {"$rename": {"title": "owner_id"}}):
            with self.assertRaises(HTTPException):
                await self.collection.update_one({"id": "a"}, update)

    async def test_upsert_rejected(self):
        self.principal.set({"user_id": "alice"})
        with self.assertRaises(ValueError):
            await self.collection.update_one({}, {"$set": {"title": "x"}}, upsert=True)

    async def test_aggregate_starts_with_owner_filter(self):
        self.principal.set({"user_id": "alice"})
        self.collection.aggregate([{"$group": {"_id": "$document_type"}}])
        self.assertEqual(self.raw.calls[-1][1][0]["$match"]["$and"][0], {"owner_id": "alice"})

    async def test_aggregate_cannot_read_other_collections(self):
        self.principal.set({"user_id": "alice"})
        with self.assertRaises(HTTPException):
            self.collection.aggregate([{"$lookup": {"from": "users"}}])

    async def test_task_contexts_do_not_leak(self):
        from contextvars import copy_context
        def run(owner):
            token = self.principal.set({"user_id": owner})
            try:
                return self.collection.query()["$and"][0]["owner_id"]
            finally:
                self.principal.reset(token)
        self.assertEqual([copy_context().run(run, owner) for owner in ("alice", "bob")], ["alice", "bob"])


class AuthTests(ImmediateAsyncCase):
    async def check_token(self, kind):
        user = {"user_id": "alice"}
        users, subscriptions = FakeCollection(user), FakeCollection()
        db = types.SimpleNamespace(users=users, subscriptions=subscriptions)
        namespace = definitions("auth.py", {"get_current_user"}, {
            "verify_jwt_token": lambda token: {"user_id": "alice", "type": kind, "iat": 100},
            "get_db": lambda: db,
        })
        return await namespace["get_current_user"](types.SimpleNamespace(cookies={}), "Bearer test"), users

    async def test_pending_2fa_cannot_authenticate(self):
        user, collection = await self.check_token("2fa_pending")
        self.assertIsNone(user)
        self.assertEqual(collection.calls, [])

    async def test_refresh_cannot_authenticate(self):
        user, collection = await self.check_token("refresh")
        self.assertIsNone(user)
        self.assertEqual(collection.calls, [])

    async def test_access_can_authenticate(self):
        user, collection = await self.check_token("access")
        self.assertEqual(user["user_id"], "alice")
        self.assertIsNone(user["subscription_tier"])

    async def test_pending_expiry_matches_ten_minute_contract(self):
        namespace = definitions("auth.py", {"create_jwt_token"}, {
            "JWT_EXPIRY_HOURS": 1, "JWT_SECRET": "test", "JWT_ALGORITHM": "HS256",
            "uuid": __import__('uuid'), "jwt": types.SimpleNamespace(encode=lambda payload, *a, **kw: payload),
            "signing_key": lambda: ('test-key', 'x' * 48),
        })
        payload = namespace["create_jwt_token"]("alice", "a@example.com", "2fa_pending")
        self.assertAlmostEqual((payload["exp"] - payload["iat"]).total_seconds(), 600, delta=1)


class DeletionTests(ImmediateAsyncCase):
    async def test_wrong_code_is_not_consumed(self):
        collection = FakeCollection({"code_hash": hashlib.sha256(b"12345678").hexdigest()})
        namespace = definitions("privacy.py", {"now", "digest", "consume_confirmation"}, {"db": types.SimpleNamespace(deletion_challenges=collection)})
        data = types.SimpleNamespace(scope="document", document_id="x", code="87654321")
        with self.assertRaises(HTTPException):
            await namespace["consume_confirmation"](data, {"user_id": "alice"})
        self.assertEqual([c[0] for c in collection.calls], ["claim"])

    async def test_code_claim_is_owner_scope_and_target_bound(self):
        collection = FakeCollection({"code_hash": hashlib.sha256(b"12345678").hexdigest()})
        namespace = definitions("privacy.py", {"now", "digest", "consume_confirmation"}, {"db": types.SimpleNamespace(deletion_challenges=collection)})
        data = types.SimpleNamespace(scope="document", document_id="x", code="12345678")
        await namespace["consume_confirmation"](data, {"user_id": "alice"})
        query = collection.calls[0][1]
        self.assertEqual((query["_id"], query["scope"], query["document_id"]), ("alice", "document", "x"))
        self.assertEqual(query["attempts"], {"$lt": 5})
        self.assertIn("$gt", query["expires_at"])

    async def test_replayed_code_rejected(self):
        collection = FakeCollection(None)
        namespace = definitions("privacy.py", {"now", "digest", "consume_confirmation"}, {"db": types.SimpleNamespace(deletion_challenges=collection)})
        with self.assertRaises(HTTPException):
            await namespace["consume_confirmation"](types.SimpleNamespace(scope="account", document_id=None, code="12345678"), {"user_id": "alice"})


class ExportTests(unittest.TestCase):
    def test_html_export_treats_content_as_text(self):
        ns = definitions("exports.py", {"escaped_document", "generate_html"})
        output = ns["generate_html"]({"title": '<script>alert(1)</script>', "formatted_output": '<img src=x onerror="alert(2)">', "tags": ['<svg/onload=alert(3)>']}).decode()
        self.assertNotIn('<script>', output)
        self.assertNotIn('<img src=x', output)
        self.assertIn('&lt;script&gt;', output)

    def test_svg_export_escapes_markup(self):
        ns = definitions("exports.py", {"escaped_document", "generate_svg"})
        output = ns["generate_svg"]({"title": '</text><script>x</script>', "formatted_output": '<script>x</script>'}).decode()
        self.assertNotIn('<script>', output)
        self.assertIn('&lt;', output)


if __name__ == '__main__':
    unittest.main()
