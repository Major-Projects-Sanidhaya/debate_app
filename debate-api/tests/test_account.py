"""Sign-in, merging a guest into an account, sign-out, and account deletion."""

import hashlib
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import parse_qsl

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from starlette.websockets import WebSocketDisconnect

from app.config import Settings
from app.identity import IdentityService
from tests.conftest import auth_device, run_sql
from tests.test_history import Debate
from tests.test_internal_matches import fact_check, post, rows
from tests.test_moderation import hdr, insert_match

BUNDLE, SERVICES, GOOGLE = "com.test.debate", "com.test.debate.web", "g.apps.googleusercontent.com"
ISSUER = {"apple": "https://appleid.apple.com", "google": "https://accounts.google.com"}
KEYS = {name: rsa.generate_private_key(65537, 2048) for name in ("apple", "google", "other")}
APPLE_KEY = ec.generate_private_key(ec.SECP256R1())
APPLE_PEM = APPLE_KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()
NONCE = "raw-nonce"


class FakeApple:
    """Apple's token endpoints: records the forms, checks the client secret."""

    def __init__(self):
        self.calls = []
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        form = dict(parse_qsl(request.content.decode()))
        secret = jwt.decode(
            form.pop("client_secret"), APPLE_KEY.public_key(), algorithms=["ES256"],
            audience=ISSUER["apple"], issuer="TEAM",
        )
        assert secret["sub"] == form["client_id"]
        self.calls.append((request.url.path, form))
        if self.down:
            return httpx.Response(500)
        if request.url.path == "/auth/token":
            return httpx.Response(200, json={"refresh_token": f"refresh-{form['code']}"})
        return httpx.Response(200)


@pytest.fixture
def apple(client):
    fake = FakeApple()
    keys = {
        name: SimpleNamespace(
            get_signing_key_from_jwt=lambda _, key=KEYS[name]: SimpleNamespace(
                key=key.public_key()
            )
        )
        for name in ("apple", "google")
    }
    settings = client.app.state.settings.model_copy(
        update={
            "apple_client_ids": f"{BUNDLE}, {SERVICES}",
            "google_client_ids": GOOGLE,
            "apple_team_id": "TEAM",
            "apple_key_id": "KEY",
            "apple_private_key": APPLE_PEM.replace("\n", "\\n"),
        }
    )
    client.app.state.identities = IdentityService(
        settings, jwks=keys, http=httpx.AsyncClient(transport=httpx.MockTransport(fake))
    )
    return fake


def id_token(provider="apple", subject="alice", *, key=None, **claims):
    now = int(time.time())
    payload = {
        "iss": ISSUER[provider], "sub": subject, "iat": now, "exp": now + 600,
        "aud": BUNDLE if provider == "apple" else GOOGLE,
    }
    if provider == "apple":
        payload["nonce"] = hashlib.sha256(NONCE.encode()).hexdigest()
    payload |= claims
    payload = {k: v for k, v in payload.items() if v is not None}
    return jwt.encode(payload, KEYS[key or provider], algorithm="RS256")


def sign_in(client, user, subject="alice", provider="apple", *, token=None, **body):
    if provider == "apple":
        body = {"nonce": NONCE, **body}
    return client.post(
        "/auth/sign-in",
        headers=hdr(user),
        json={"provider": provider, "id_token": token or id_token(provider, subject), **body},
    )


class Phone:
    def __init__(self, client):
        self.device_id = str(uuid.uuid4())
        self.client = client
        self.auth = auth_device(client, self.device_id)

    def __getitem__(self, key):
        return self.auth[key]

    def sign_in(self, *args, **kwargs):
        resp = sign_in(self.client, self.auth, *args, **kwargs)
        assert resp.status_code == 200, resp.text
        self.auth = resp.json()
        return self

    def post(self, path):
        return self.client.post(path, json={"device_id": self.device_id})

    def history(self):
        page = self.client.get("/me/debates", headers=hdr(self.auth)).json()
        return [(d["match_id"], d["your_stance"]) for d in page["debates"]]

    def providers(self):
        return self.client.get("/me", headers=hdr(self.auth)).json()["providers"]


@pytest.fixture
def debate(client, migrated, topic_ids):
    """phone has debated `con`; the transcript is stored."""
    d = Debate(client, migrated, topic_ids[0])
    d.phone = Phone(client)
    run_sql(
        migrated, "UPDATE matches SET user_pro = :u WHERE id = :m",
        {"u": d.phone["user_id"], "m": d.id},
    )
    return d


# --------------------------------------------------------------------- sign-in


def test_first_sign_in_keeps_the_user_and_history(apple, debate):
    phone, before = debate.phone, debate.phone["user_id"]
    assert phone.providers() == []
    phone.sign_in()
    assert phone["user_id"] == before
    assert phone.providers() == ["apple"]
    assert phone.history() == [(debate.id, "pro")]
    phone.sign_in("alice-g", "google")
    assert phone.providers() == ["apple", "google"]
    phone.sign_in()  # again
    assert phone["user_id"] == before


def test_reinstall_brings_the_history_back_and_adds_the_new_one(
    apple, client, migrated, debate, topic_ids
):
    account = debate.phone.sign_in()["user_id"]
    phone = Phone(client)
    guest = dict(phone.auth)
    newer = insert_match(migrated, topic_ids[1], debate.con["user_id"], guest["user_id"])
    assert phone.sign_in()["user_id"] == account
    assert phone.history() == [(newer, "con"), (debate.id, "pro")]
    assert debate.phone.history() == phone.history()
    # The guest is gone; its device now belongs to the account.
    assert client.get("/me", headers=hdr(guest)).status_code == 401
    assert auth_device(client, phone.device_id)["user_id"] == account


def test_merge_moves_blocks_reports_and_flags(
    apple, client, migrated, debate, sync_redis_client
):
    account = Phone(client).sign_in()["user_id"]
    phone, other = debate.phone, debate.con["user_id"]
    guest = phone["user_id"]
    for who, path in ((phone.auth, "block"), (debate.con, "block"), (phone.auth, "report")):
        client.post(f"/matches/{debate.id}/{path}", headers=hdr(who), json={"reason": "spam_other"})
    run_sql(migrated, "UPDATE users SET flagged = true WHERE id = :u", {"u": guest})
    phone.sign_in()
    blocks = rows(migrated, "SELECT blocker_id::text, blocked_id::text FROM blocks", {})
    assert set(blocks) == {(account, other), (other, account)}
    assert sync_redis_client.smembers(f"blocks:{account}") == {other}
    assert account in sync_redis_client.smembers(f"blocks:{other}")
    assert not sync_redis_client.exists(f"blocks:{guest}")
    assert rows(migrated, "SELECT reporter_id::text FROM reports", {}) == [(account,)]
    assert rows(migrated, "SELECT flagged FROM users WHERE id = :u", {"u": account}) == [(True,)]


def test_merging_someone_who_debated_themselves(apple, client, migrated, topic_ids):
    a, b = Phone(client).sign_in(), Phone(client)
    match = insert_match(migrated, topic_ids[0], a["user_id"], b["user_id"])
    for me in (a, b):
        client.post(f"/matches/{match}/block", headers=hdr(me.auth))
        client.post(
            f"/matches/{match}/report", headers=hdr(me.auth), json={"reason": "spam_other"}
        )
    b.sign_in()
    assert b.history() == [(match, "pro")]
    assert rows(migrated, "SELECT count(*) FROM blocks", {}) == [(0,)]
    assert client.delete(f"/me/debates/{match}", headers=hdr(b.auth)).status_code == 204
    assert b.history() == []
    assert rows(migrated, "SELECT purged_at IS NULL FROM matches", {}) == [(False,)]


def test_verdict_that_arrives_after_a_merge_is_kept(apple, client, migrated, debate):
    account = Phone(client).sign_in()["user_id"]
    guest = debate.phone["user_id"]
    debate.phone.sign_in()
    body = fact_check(requested_by=guest)
    assert post(client, debate.id, "fact-checks", body).status_code == 204
    assert rows(migrated, "SELECT requested_by::text FROM fact_checks", {}) == [(account,)]


def test_accounts_are_never_merged(apple, client):
    a, b = Phone(client).sign_in("alice"), Phone(client).sign_in("bob")
    resp = sign_in(client, b.auth, "alice")
    assert (resp.status_code, resp.json()["detail"]) == (
        409, "that sign-in belongs to another account",
    )
    resp = sign_in(client, a.auth, "carol")  # a second Apple sign-in
    assert resp.status_code == 409
    assert a["user_id"] != b["user_id"]


def test_two_devices_first_sign_in_together(apple, client):
    phones = [Phone(client) for _ in range(4)]
    with ThreadPoolExecutor(4) as pool:
        users = {p["user_id"] for p in pool.map(lambda p: p.sign_in(), phones)}
    assert len(users) == 1


@pytest.mark.parametrize("claims", [
    {"key": "other"},
    {"aud": "com.someone.else"},
    {"iss": "https://evil.example"},
    {"exp": 1},
    {"nonce": None},
    {"nonce": "x"},
    {"nonce": NONCE},  # the client must send Apple the hash
    {"sub": None},
])
def test_bad_tokens_are_rejected(apple, client, claims):
    resp = sign_in(client, auth_device(client), token=id_token(**claims))
    assert (resp.status_code, resp.json()["detail"]) == (400, "sign-in could not be verified")


def test_apple_needs_a_nonce_and_google_checks_one_if_present(apple, client):
    user = auth_device(client)
    assert sign_in(client, user, nonce=None).status_code == 400
    assert sign_in(client, user, provider="google", nonce="unexpected").status_code == 400
    hashed = hashlib.sha256(NONCE.encode()).hexdigest()
    token = id_token("google", nonce=hashed)
    assert sign_in(client, user, provider="google", token=token).status_code == 400
    assert sign_in(client, user, provider="google", token=token, nonce=NONCE).status_code == 200


def test_token_of_one_provider_is_no_good_for_the_other(apple, client):
    resp = sign_in(client, auth_device(client), provider="google", token=id_token("apple"))
    assert resp.status_code == 400


def test_sign_in_is_off_without_client_ids(client):
    assert sign_in(client, auth_device(client)).status_code == 503


def test_sign_in_needs_a_session(client):
    assert client.post("/auth/sign-in", json={}).status_code == 401


# -------------------------------------------------------------------- sign-out


def test_sign_out_leaves_the_account_and_other_devices(apple, client, debate):
    tablet = Phone(client)
    account = debate.phone.sign_in()["user_id"]
    tablet.sign_in()
    assert debate.phone.post("/auth/sign-out").status_code == 204
    assert debate.phone.post("/auth/sign-out").status_code == 204  # idempotent
    assert auth_device(client, debate.phone.device_id)["user_id"] != account
    assert tablet.history() == [(debate.id, "pro")]


def test_a_guest_cannot_sign_out(client, debate):
    assert debate.phone.post("/auth/sign-out").status_code == 409
    assert debate.phone.history() == [(debate.id, "pro")]


# -------------------------------------------------------------------- deletion


def test_delete_removes_everything_personal(apple, client, migrated, debate):
    phone = debate.phone.sign_in(authorization_code="c1")
    tablet = Phone(client).sign_in()
    user = {"u": phone["user_id"]}
    client.post(
        f"/matches/{debate.id}/report", headers=hdr(phone.auth),
        json={"reason": "harassment", "details": "they said my name"},
    )
    client.post(f"/matches/{debate.id}/block", headers=hdr(phone.auth))
    for category in ("harassment_hate", "minor_safety"):
        run_sql(
            migrated,
            "INSERT INTO moderation_events (id, match_id, source, stance, user_id, category,"
            " severity, excerpt) VALUES (gen_random_uuid(), :m, 'transcript', 'pro', :u, :c,"
            " 'medium', 'words')",
            {"m": debate.id, "c": category, **user},
        )
    assert debate.stored()[0] == 2
    assert debate.call("GET", debate.con).status_code == 200

    assert phone.post("/auth/delete-account").status_code == 204

    assert apple.calls[-1] == (
        "/auth/revoke",
        {"client_id": BUNDLE, "token": "refresh-c1", "token_type_hint": "refresh_token"},
    )
    assert debate.stored() == [0, 0, 0]
    assert debate.call("GET", debate.con).status_code == 404  # gone for the opponent too
    for table in ("user_devices", "user_identities"):
        query = f"SELECT count(*) FROM {table} WHERE user_id = :u"
        assert rows(migrated, query, user) == [(0,)]
    assert rows(migrated, "SELECT count(*) FROM blocks", {}) == [(0,)]
    assert rows(migrated, "SELECT count(*) FROM banned_credentials", {}) == [(0,)]
    assert rows(migrated, "SELECT reason, details FROM reports", {}) == [("harassment", None)]
    assert set(rows(migrated, "SELECT category, excerpt FROM moderation_events", {})) == {
        ("harassment_hate", ""), ("minor_safety", "words"),
    }
    for device in (phone, tablet):
        assert client.get("/me", headers=hdr(device.auth)).status_code == 401
    # The same person starts over with nothing.
    fresh = Phone(client).sign_in()
    assert fresh["user_id"] != user["u"]
    assert fresh.history() == []


def test_a_guest_can_delete_too_and_repeat_it(client, migrated, debate):
    assert debate.phone.post("/auth/delete-account").status_code == 204
    assert debate.phone.post("/auth/delete-account").status_code == 204
    assert debate.stored() == [0, 0, 0]


def test_late_agent_data_does_not_bring_a_deleted_debate_back(client, debate):
    debate.phone.post("/auth/delete-account")
    body = fact_check(requested_by=debate.phone["user_id"])
    assert post(client, debate.id, "fact-checks", body).status_code == 204
    assert debate.stored() == [0, 0, 0]


def test_delete_works_while_apple_is_down(apple, client, debate):
    phone = debate.phone.sign_in(authorization_code="c1")
    apple.down = True
    assert phone.post("/auth/delete-account").status_code == 204
    assert client.get("/me", headers=hdr(phone.auth)).status_code == 401


def test_sign_in_works_while_apple_is_down(apple, client):
    apple.down = True
    assert Phone(client).sign_in(authorization_code="c1").providers() == ["apple"]


def test_web_code_is_exchanged_with_its_redirect_uri_and_client(apple, client):
    Phone(client).sign_in(
        token=id_token(aud=SERVICES), authorization_code="c", redirect_uri="https://d.example/cb"
    )
    assert apple.calls == [(
        "/auth/token",
        {"client_id": SERVICES, "grant_type": "authorization_code", "code": "c",
         "redirect_uri": "https://d.example/cb"},
    )]


def test_deleting_does_not_lift_a_ban(apple, client, migrated):
    phone = Phone(client).sign_in()
    user = {"u": phone["user_id"]}
    run_sql(migrated, "UPDATE users SET banned = true WHERE id = :u", user)
    guest = auth_device(client)
    resp = sign_in(client, guest)
    # Not account_suspended: it is the other account that is, not this device.
    assert (resp.status_code, resp.json()["detail"]) == (403, "that account is suspended")
    assert phone.post("/auth/sign-out").status_code == 403

    assert phone.post("/auth/delete-account").status_code == 204  # allowed while banned
    resp = client.post("/auth/device", json={"device_id": phone.device_id, "over_18": True})
    assert (resp.status_code, resp.json()["detail"]) == (403, "account_suspended")
    assert sign_in(client, guest).status_code == 403
    stored = rows(migrated, "SELECT hash FROM banned_credentials", {})
    assert len(stored) == 2
    assert all(phone.device_id not in h and "alice" not in h for (h,) in stored)


def test_delete_takes_the_user_out_of_the_queue(client, debate, topic_ids, sync_redis_client):
    phone = debate.phone
    with client.websocket_connect(f"/ws/match?token={phone['token']}") as ws:
        ws.send_json({
            "type": "join", "topic_id": topic_ids[0], "stance": "pro",
            "fact_check_mode": "auto",
        })
        assert ws.receive_json() == {"type": "queued"}
        assert phone.post("/auth/delete-account").status_code == 204
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 4401
    assert not sync_redis_client.exists(f"inq:{phone['user_id']}")
    with client.websocket_connect(f"/ws/match?token={phone['token']}") as ws:
        assert ws.receive_json()["message"] == "invalid token"


# ---------------------------------------------------------------------- config


def test_production_needs_the_key_that_revokes_apple_sign_ins():
    def problems(**kwargs):
        return [p for p in Settings(_env_file=None, **kwargs).production_problems() if "APPLE" in p]

    assert problems() == []
    assert len(problems(apple_client_ids=BUNDLE, apple_team_id="T")) == 1
    assert problems(
        apple_client_ids=BUNDLE, apple_team_id="T", apple_key_id="K", apple_private_key="P"
    ) == []
