"""Polar OAuth broker — Cloud Function with 4 routes.

Handles the server-side OAuth token exchange so the Polar client secret
never touches the mobile device.
"""

import hashlib
import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import functions_framework
import requests as http_requests

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)
from flask import Request, jsonify, make_response, redirect
from google.cloud import firestore, secretmanager

import crypto

# ---------------------------------------------------------------------------
# Lazy-loaded singletons
# ---------------------------------------------------------------------------
_firestore_client = None
_secrets = {}


def _get_firestore() -> firestore.Client:
    global _firestore_client
    if _firestore_client is None:
        _firestore_client = firestore.Client()
    return _firestore_client


def _get_secret(secret_id: str) -> str:
    """Fetch a secret from Secret Manager (cached per cold start)."""
    if secret_id not in _secrets:
        client = secretmanager.SecretManagerServiceClient()
        project = os.environ["GCP_PROJECT"]
        name = f"projects/{project}/secrets/{secret_id}/versions/latest"
        response = client.access_secret_version(request={"name": name})
        _secrets[secret_id] = response.payload.data.decode("utf-8")
    return _secrets[secret_id]


# ---------------------------------------------------------------------------
# Route helpers
# ---------------------------------------------------------------------------

POLAR_TOKEN_URL = "https://auth.polar.com/oauth/token"
REDIRECT_SCHEME = "wellnesswingman"
REFRESH_CACHE_COLLECTION = "oauth_refresh_cache"
REFRESH_CACHE_TTL = timedelta(hours=24)
REFRESH_CACHE_TIMEOUT_SECONDS = 3.0


def _is_expired(expires_at, now: datetime | None = None) -> bool:
    """Return True if a Firestore timestamp is earlier than now (UTC-safe)."""
    if expires_at is None:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    current = now if now is not None else datetime.now(timezone.utc)
    return expires_at < current


def _read_refresh_cache(doc_ref, now: datetime | None = None) -> dict | None:
    """Read and decrypt a cached refresh response if present and unexpired."""
    try:
        snapshot = doc_ref.get(retry=None, timeout=REFRESH_CACHE_TIMEOUT_SECONDS)
        if not snapshot.exists:
            return None
        data = snapshot.to_dict() or {}
        current = now if now is not None else datetime.now(timezone.utc)
        if _is_expired(data.get("expires_at"), current):
            return None
        session_key = bytes.fromhex(_get_secret("polar-oauth-session-key").strip())
        plaintext = crypto.decrypt(
            data["ciphertext"], data["nonce"], data["tag"], session_key
        )
        tokens = json.loads(plaintext)
        issued_at = data.get("issued_at")
        if (
            isinstance(tokens, dict)
            and isinstance(tokens.get("expires_in"), (int, float))
            and not isinstance(tokens.get("expires_in"), bool)
            and issued_at is not None
        ):
            if issued_at.tzinfo is None:
                issued_at = issued_at.replace(tzinfo=timezone.utc)
            elapsed = max(0.0, (current - issued_at).total_seconds())
            remaining = max(0, int(tokens["expires_in"] - elapsed))
            tokens = dict(tokens)
            tokens["expires_in"] = remaining
        return tokens
    except Exception as e:
        log.warning("Failed to read refresh cache (%s)", type(e).__name__)
        return None


def _write_refresh_cache(doc_ref, tokens: dict, issued_at: datetime | None = None) -> None:
    """Encrypt and store a refresh response in Firestore for idempotent replay."""
    try:
        now = issued_at if issued_at is not None else datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        session_key = bytes.fromhex(_get_secret("polar-oauth-session-key").strip())
        encrypted = crypto.encrypt(json.dumps(tokens).encode("utf-8"), session_key)
        doc_ref.set(
            {
                "ciphertext": encrypted["ciphertext"],
                "nonce": encrypted["nonce"],
                "tag": encrypted["tag"],
                "issued_at": now,
                "expires_at": now + REFRESH_CACHE_TTL,
            },
            retry=None,
            timeout=REFRESH_CACHE_TIMEOUT_SECONDS,
        )
    except Exception as e:
        log.warning("Failed to write refresh cache (%s)", type(e).__name__)


def _oauth_callback(request: Request):
    """Handle Polar's OAuth redirect: exchange code for tokens, store encrypted in Firestore."""
    code = request.args.get("code")
    state = request.args.get("state")
    error = request.args.get("error")

    if error:
        return redirect(
            f"{REDIRECT_SCHEME}://oauth/result?error={error}&state={state or ''}"
        )

    if not code or not state:
        return jsonify({"error": "Missing code or state parameter"}), 400

    # Exchange authorization code for tokens (Polar v4 uses Basic auth)
    client_id = os.environ["POLAR_CLIENT_ID"]
    client_secret = _get_secret("polar-client-secret")
    # Cloud Functions sit behind a TLS-terminating load balancer,
    # so request.url_root reports http:// — force https://
    callback_url = request.url_root.rstrip("/").replace("http://", "https://") + "/oauth/callback"

    log.info("Exchanging code for tokens (callback_url=%s)", callback_url)

    token_response = http_requests.post(
        POLAR_TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": callback_url,
        },
        auth=(client_id, client_secret),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        timeout=15,
    )

    if not token_response.ok:
        log.error(
            "Token exchange failed: status=%s body=%s",
            token_response.status_code,
            token_response.text,
        )
        return redirect(
            f"{REDIRECT_SCHEME}://oauth/result?error=token_exchange_failed&state={state}"
        )

    tokens = token_response.json()
    log.info("Token exchange successful")

    # Encrypt token JSON with session key
    session_key = bytes.fromhex(_get_secret("polar-oauth-session-key").strip())
    encrypted = crypto.encrypt(json.dumps(tokens).encode("utf-8"), session_key)

    # Store in Firestore with TTL
    session_id = uuid.uuid4().hex
    db = _get_firestore()
    db.collection("oauth_sessions").document(session_id).set(
        {
            "ciphertext": encrypted["ciphertext"],
            "nonce": encrypted["nonce"],
            "tag": encrypted["tag"],
            "state": state,
            "expires_at": datetime.now(timezone.utc) + timedelta(minutes=10),
            "redeemed": False,
        }
    )

    return redirect(
        f"{REDIRECT_SCHEME}://oauth/result?session={session_id}&state={state}"
    )


def _oauth_redeem(request: Request):
    """One-time token pickup: decrypt and return tokens, mark session redeemed."""
    body = request.get_json(silent=True)
    if not body or "session_id" not in body:
        return jsonify({"error": "Missing session_id"}), 400

    session_id = body["session_id"]
    db = _get_firestore()
    doc_ref = db.collection("oauth_sessions").document(session_id)

    # Transactional read-and-mark to prevent replay
    @firestore.transactional
    def redeem_in_transaction(transaction):
        snapshot = doc_ref.get(transaction=transaction)
        if not snapshot.exists:
            return None, 404
        data = snapshot.to_dict()
        if data.get("redeemed"):
            return None, 410
        if _is_expired(data.get("expires_at")):
            return None, 410
        transaction.update(doc_ref, {"redeemed": True})
        return data, 200

    transaction = db.transaction()
    data, status = redeem_in_transaction(transaction)

    if status == 404:
        return jsonify({"error": "Session not found"}), 404
    if status == 410:
        return jsonify({"error": "Session already redeemed"}), 410

    # Decrypt tokens
    session_key = bytes.fromhex(_get_secret("polar-oauth-session-key").strip())
    try:
        plaintext = crypto.decrypt(
            data["ciphertext"], data["nonce"], data["tag"], session_key
        )
        tokens = json.loads(plaintext)
    except Exception:
        return jsonify({"error": "Decryption failed"}), 500

    return jsonify({"tokens": tokens, "state": data.get("state", "")}), 200


def _oauth_refresh(request: Request):
    """Idempotent proxy: forward refresh_token to Polar, cache rotated tokens briefly."""
    body = request.get_json(silent=True)
    refresh_token = body.get("refresh_token") if isinstance(body, dict) else None
    if not isinstance(refresh_token, str) or not refresh_token:
        return jsonify({"error": "Missing refresh_token"}), 400

    token_hash = hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()
    cache_ref = _get_firestore().collection(REFRESH_CACHE_COLLECTION).document(token_hash)

    cached_tokens = _read_refresh_cache(cache_ref)
    if cached_tokens is not None:
        log.info("Returning cached refresh response")
        return jsonify(cached_tokens), 200

    client_id = os.environ["POLAR_CLIENT_ID"]
    client_secret = _get_secret("polar-client-secret")

    token_response = http_requests.post(
        POLAR_TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        auth=(client_id, client_secret),
        headers={"Accept": "application/json"},
        timeout=15,
    )

    if not token_response.ok:
        if token_response.status_code in (400, 401):
            time.sleep(0.25)
            cached_tokens = _read_refresh_cache(cache_ref)
            if cached_tokens is not None:
                log.info("Returning cached refresh response after concurrent rotation")
                return jsonify(cached_tokens), 200
        return (
            jsonify({"error": "Refresh failed", "detail": token_response.text}),
            token_response.status_code,
        )

    tokens = token_response.json()
    _write_refresh_cache(cache_ref, tokens)
    return jsonify(tokens), 200


def _asset_links(request: Request):
    """Placeholder for Digital Asset Links (returns empty array for now)."""
    return jsonify([]), 200


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

_ROUTES = {
    "/oauth/callback": ("GET", _oauth_callback),
    "/oauth/redeem": ("POST", _oauth_redeem),
    "/oauth/refresh": ("POST", _oauth_refresh),
    "/.well-known/assetlinks.json": ("GET", _asset_links),
}


@functions_framework.http
def handler(request: Request):
    """Single Cloud Function entry point that dispatches by path."""
    path = request.path.rstrip("/") or "/"

    # Handle preflight CORS for POST routes
    if request.method == "OPTIONS":
        headers = {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Max-Age": "3600",
        }
        return ("", 204, headers)

    route = _ROUTES.get(path)
    if route is None:
        return jsonify({"error": "Not found"}), 404

    expected_method, handler_fn = route
    if request.method != expected_method:
        return jsonify({"error": "Method not allowed"}), 405

    response = make_response(handler_fn(request))
    response.headers["Access-Control-Allow-Origin"] = "*"
    return response
