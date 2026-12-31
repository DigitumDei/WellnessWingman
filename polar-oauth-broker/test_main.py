"""Offline unit tests for polar-oauth-broker/main.py."""

import base64
import hashlib
import importlib
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock


def _install_stubs():
    """Stub third-party Cloud Function deps so main.py imports offline."""
    ff_mod = types.ModuleType("functions_framework")
    ff_mod.http = lambda fn: fn
    sys.modules["functions_framework"] = ff_mod

    flask_mod = types.ModuleType("flask")
    flask_mod.Request = object
    flask_mod.jsonify = lambda payload: payload
    flask_mod.make_response = lambda value: value
    flask_mod.redirect = lambda url: ("redirect", url)
    sys.modules["flask"] = flask_mod

    requests_mod = types.ModuleType("requests")
    requests_mod.post = mock.MagicMock()
    sys.modules["requests"] = requests_mod

    google_mod = types.ModuleType("google")
    cloud_mod = types.ModuleType("google.cloud")
    firestore_mod = types.ModuleType("google.cloud.firestore")
    firestore_mod.Client = mock.MagicMock
    firestore_mod.transactional = lambda fn: fn
    secretmanager_mod = types.ModuleType("google.cloud.secretmanager")
    secretmanager_mod.SecretManagerServiceClient = mock.MagicMock
    cloud_mod.firestore = firestore_mod
    cloud_mod.secretmanager = secretmanager_mod
    google_mod.cloud = cloud_mod
    sys.modules["google"] = google_mod
    sys.modules["google.cloud"] = cloud_mod
    sys.modules["google.cloud.firestore"] = firestore_mod
    sys.modules["google.cloud.secretmanager"] = secretmanager_mod

    crypto_mod = types.ModuleType("crypto")

    def _xor_crypt(data: bytes, key: bytes) -> bytes:
        return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))

    def _stub_encrypt(plaintext: bytes, key: bytes) -> dict:
        ct = _xor_crypt(plaintext, key)
        return {
            "ciphertext": base64.b64encode(ct).decode(),
            "nonce": base64.b64encode(b"n" * 12).decode(),
            "tag": base64.b64encode(b"t" * 16).decode(),
        }

    def _stub_decrypt(ciphertext_b64: str, nonce_b64: str, tag_b64: str, key: bytes) -> bytes:
        return _xor_crypt(base64.b64decode(ciphertext_b64), key)

    crypto_mod.encrypt = _stub_encrypt
    crypto_mod.decrypt = _stub_decrypt
    sys.modules["crypto"] = crypto_mod


_install_stubs()
broker_main = importlib.import_module("main")


class _FakeSnapshot:
    def __init__(self, data):
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class _FakeDocumentRef:
    def __init__(self, store: dict, doc_id: str):
        self._store = store
        self.doc_id = doc_id
        self.fail_on_set = False
        self.last_get_kwargs = None
        self.last_set_kwargs = None

    def get(self, **kwargs):
        self.last_get_kwargs = kwargs
        return _FakeSnapshot(self._store.get(self.doc_id))

    def set(self, data: dict, **kwargs):
        self.last_set_kwargs = kwargs
        if self.fail_on_set:
            raise RuntimeError("Firestore unavailable")
        self._store[self.doc_id] = dict(data)


class _FakeCollection:
    def __init__(self, store: dict):
        self._store = store
        self.refs: dict[str, _FakeDocumentRef] = {}

    def document(self, doc_id: str) -> _FakeDocumentRef:
        if doc_id not in self.refs:
            self.refs[doc_id] = _FakeDocumentRef(self._store, doc_id)
        return self.refs[doc_id]


class _FakeFirestore:
    def __init__(self):
        self.collections: dict[str, dict] = {}
        self._collection_objs: dict[str, _FakeCollection] = {}

    def collection(self, name: str) -> _FakeCollection:
        if name not in self._collection_objs:
            self.collections.setdefault(name, {})
            self._collection_objs[name] = _FakeCollection(self.collections[name])
        return self._collection_objs[name]


class _FakeRequest:
    def __init__(self, payload):
        self._payload = payload

    def get_json(self, silent=True):
        return self._payload


class _FakeHttpResponse:
    def __init__(self, status_code: int, payload=None, text: str = ""):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload


class PolarOAuthBrokerTest(unittest.TestCase):
    def setUp(self):
        self.db = _FakeFirestore()
        self.session_key_hex = (b"\x42" * 32).hex()
        self.secrets = {
            "polar-oauth-session-key": self.session_key_hex,
            "polar-client-secret": "test-client-secret",
        }
        broker_main._firestore_client = self.db
        broker_main._secrets = dict(self.secrets)
        broker_main.http_requests.post.reset_mock()
        broker_main.http_requests.post.side_effect = None
        broker_main.http_requests.post.return_value = None
        self.env_patcher = mock.patch.dict(os.environ, {"POLAR_CLIENT_ID": "test-client-id"})
        self.env_patcher.start()

    def tearDown(self):
        self.env_patcher.stop()

    def _hash(self, token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def test_is_expired_handles_aware_and_naive_datetimes(self):
        now = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)
        self.assertFalse(broker_main._is_expired(None, now))
        self.assertTrue(broker_main._is_expired(now - timedelta(seconds=1), now))
        self.assertFalse(broker_main._is_expired(now + timedelta(seconds=1), now))
        self.assertTrue(broker_main._is_expired(datetime(2026, 12, 31, 9, 59, 59), now))
        self.assertFalse(broker_main._is_expired(datetime(2026, 12, 31, 10, 0, 1), now))

    def test_refresh_cache_miss_calls_polar_and_stores_encrypted_response(self):
        expected_tokens = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 43200}
        broker_main.http_requests.post.return_value = _FakeHttpResponse(200, expected_tokens)

        payload, status = broker_main._oauth_refresh(_FakeRequest({"refresh_token": "old-refresh"}))

        self.assertEqual(status, 200)
        self.assertEqual(payload, expected_tokens)
        broker_main.http_requests.post.assert_called_once()

        cache_store = self.db.collections["oauth_refresh_cache"]
        doc_id = self._hash("old-refresh")
        self.assertIn(doc_id, cache_store)
        self.assertNotIn("old-refresh", cache_store)
        stored = cache_store[doc_id]
        self.assertIn("ciphertext", stored)
        self.assertIn("nonce", stored)
        self.assertIn("tag", stored)
        self.assertIsNotNone(stored["issued_at"].tzinfo)
        self.assertIsNotNone(stored["expires_at"].tzinfo)
        self.assertGreater(stored["expires_at"], datetime.now(timezone.utc) + timedelta(hours=23))

    def test_refresh_cache_hit_returns_cached_tokens_without_calling_polar(self):
        cached = {"access_token": "cached-access", "refresh_token": "cached-refresh", "expires_in": 43200}
        doc_ref = self.db.collection("oauth_refresh_cache").document(self._hash("old-refresh"))
        broker_main._write_refresh_cache(doc_ref, cached)

        payload, status = broker_main._oauth_refresh(_FakeRequest({"refresh_token": "old-refresh"}))

        self.assertEqual(status, 200)
        self.assertEqual(payload["access_token"], cached["access_token"])
        self.assertEqual(payload["refresh_token"], cached["refresh_token"])
        self.assertLessEqual(payload["expires_in"], cached["expires_in"])
        self.assertGreaterEqual(payload["expires_in"], cached["expires_in"] - 2)
        broker_main.http_requests.post.assert_not_called()

    def test_refresh_expired_cache_entry_calls_polar_and_overwrites_cache(self):
        doc_id = self._hash("old-refresh")
        doc_ref = self.db.collection("oauth_refresh_cache").document(doc_id)
        broker_main._write_refresh_cache(doc_ref, {"access_token": "stale", "refresh_token": "stale-r"})
        self.db.collections["oauth_refresh_cache"][doc_id]["expires_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=5)
        )

        fresh = {"access_token": "fresh", "refresh_token": "fresh-r", "expires_in": 43200}
        broker_main.http_requests.post.return_value = _FakeHttpResponse(200, fresh)

        payload, status = broker_main._oauth_refresh(_FakeRequest({"refresh_token": "old-refresh"}))

        self.assertEqual(status, 200)
        self.assertEqual(payload, fresh)
        broker_main.http_requests.post.assert_called_once()
        replayed = broker_main._read_refresh_cache(doc_ref)
        self.assertEqual(replayed["access_token"], fresh["access_token"])
        self.assertEqual(replayed["refresh_token"], fresh["refresh_token"])
        self.assertLessEqual(replayed["expires_in"], fresh["expires_in"])
        self.assertGreaterEqual(replayed["expires_in"], fresh["expires_in"] - 2)

    def test_refresh_concurrent_rotation_race_returns_cached_tokens(self):
        winner_tokens = {"access_token": "winner-access", "refresh_token": "winner-refresh", "expires_in": 43200}
        doc_ref = self.db.collection("oauth_refresh_cache").document(self._hash("old-refresh"))

        def _polar_after_winner(*args, **kwargs):
            broker_main._write_refresh_cache(doc_ref, winner_tokens)
            return _FakeHttpResponse(400, text='{"error":"invalid_grant"}')

        broker_main.http_requests.post.side_effect = _polar_after_winner

        with mock.patch.object(broker_main.time, "sleep") as sleep_mock:
            payload, status = broker_main._oauth_refresh(_FakeRequest({"refresh_token": "old-refresh"}))

        sleep_mock.assert_called_once_with(0.25)
        self.assertEqual(status, 200)
        self.assertEqual(payload["access_token"], winner_tokens["access_token"])
        self.assertEqual(payload["refresh_token"], winner_tokens["refresh_token"])
        self.assertLessEqual(payload["expires_in"], winner_tokens["expires_in"])
        self.assertGreaterEqual(payload["expires_in"], winner_tokens["expires_in"] - 2)

    def test_refresh_genuine_invalid_grant_returns_400(self):
        broker_main.http_requests.post.return_value = _FakeHttpResponse(400, text='{"error":"invalid_grant"}')

        with mock.patch.object(broker_main.time, "sleep") as sleep_mock:
            payload, status = broker_main._oauth_refresh(_FakeRequest({"refresh_token": "revoked-refresh"}))

        sleep_mock.assert_called_once_with(0.25)
        self.assertEqual(status, 400)
        self.assertEqual(payload, {"error": "Refresh failed", "detail": '{"error":"invalid_grant"}'})

    def test_refresh_cache_write_failure_still_returns_200(self):
        expected_tokens = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 43200}
        broker_main.http_requests.post.return_value = _FakeHttpResponse(200, expected_tokens)
        doc_ref = self.db.collection("oauth_refresh_cache").document(self._hash("old-refresh"))
        doc_ref.fail_on_set = True

        payload, status = broker_main._oauth_refresh(_FakeRequest({"refresh_token": "old-refresh"}))

        self.assertEqual(status, 200)
        self.assertEqual(payload, expected_tokens)

    def test_refresh_replay_adjusts_expires_in_for_elapsed_time(self):
        issued_at = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)
        doc_ref = self.db.collection("oauth_refresh_cache").document(self._hash("old-refresh"))
        tokens = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 43200}
        broker_main._write_refresh_cache(doc_ref, tokens, issued_at=issued_at)

        replayed = broker_main._read_refresh_cache(doc_ref, now=issued_at + timedelta(hours=1))

        self.assertEqual(replayed["access_token"], "new-access")
        self.assertEqual(replayed["refresh_token"], "new-refresh")
        self.assertEqual(replayed["expires_in"], 39600)

    def test_refresh_replay_clamps_expired_access_token_to_zero(self):
        issued_at = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)
        doc_ref = self.db.collection("oauth_refresh_cache").document(self._hash("old-refresh"))
        tokens = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 43200}
        broker_main._write_refresh_cache(doc_ref, tokens, issued_at=issued_at)

        # 13h later: still inside 24h cache TTL, but past the 12h access token lifetime.
        replayed = broker_main._read_refresh_cache(doc_ref, now=issued_at + timedelta(hours=13))

        self.assertEqual(replayed["refresh_token"], "new-refresh")
        self.assertEqual(replayed["expires_in"], 0)

    def test_refresh_cache_read_and_write_are_bounded(self):
        expected_tokens = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 43200}
        broker_main.http_requests.post.return_value = _FakeHttpResponse(200, expected_tokens)
        doc_ref = self.db.collection("oauth_refresh_cache").document(self._hash("old-refresh"))

        payload, status = broker_main._oauth_refresh(_FakeRequest({"refresh_token": "old-refresh"}))

        self.assertEqual(status, 200)
        self.assertEqual(payload, expected_tokens)
        expected_kwargs = {
            "retry": None,
            "timeout": broker_main.REFRESH_CACHE_TIMEOUT_SECONDS,
        }
        self.assertEqual(doc_ref.last_get_kwargs, expected_kwargs)
        self.assertEqual(doc_ref.last_set_kwargs, expected_kwargs)


if __name__ == "__main__":
    unittest.main()
