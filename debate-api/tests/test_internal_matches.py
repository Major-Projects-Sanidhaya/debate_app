"""Internal transcript and fact-check intake: auth, idempotency, ordering."""

import asyncio
import uuid

import pytest
from sqlalchemy import text

from tests.conftest import auth_device, run_sql
from tests.test_moderation import INTERNAL_KEY, insert_match

KEY = {"X-Internal-Key": INTERNAL_KEY}


def rows(pg_url, statement, params):
    async def _run():
        from app.db import make_engine_and_sessionmaker

        engine, sessionmaker = make_engine_and_sessionmaker(pg_url)
        async with sessionmaker() as session:
            result = (await session.execute(text(statement), params)).all()
        await engine.dispose()
        return [tuple(r) for r in result]

    return asyncio.run(_run())


def segment(seq, words="hello", stance="pro"):
    return {
        "seq": seq, "stance": stance, "text": words,
        "start_ms": seq * 1000, "end_ms": seq * 1000 + 500,
    }


def fact_check(**overrides):
    return {
        "id": str(uuid.uuid4()),
        "request_id": str(uuid.uuid4()),
        "requested_by": None,
        "mode": "on_demand",
        "speaker_stance": "con",
        "claim": "A claim",
        "verdict": "false",
        "confidence": "high",
        "summary": "Checked.",
        "sources": [{"title": "T", "url": "https://example.com"}],
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "estimated_cost_usd": 0.044374,
        "ts": 1767225600,
        **overrides,
    }


@pytest.fixture
def match(client, migrated, topic_ids):
    pro, con = auth_device(client)["user_id"], auth_device(client)["user_id"]
    return {"id": insert_match(migrated, topic_ids[0], pro, con), "pro": pro, "con": con}


def post(client, match_id, path, body, headers=KEY):
    return client.post(f"/internal/matches/{match_id}/{path}", json=body, headers=headers)


@pytest.mark.parametrize("headers", [{}, {"X-Internal-Key": "wrong"}])
@pytest.mark.parametrize("path", ["transcript", "fact-checks"])
@pytest.mark.parametrize("valid_body", [True, False])
def test_bad_key_rejected(client, migrated, match, path, headers, valid_body):
    body = {"segments": [segment(1)]} if path == "transcript" else fact_check()
    resp = post(client, match["id"], path, body if valid_body else {}, headers)
    assert resp.status_code == 401
    assert resp.json()["detail"] == "invalid internal key"
    for table in ("transcript_segments", "fact_checks"):
        assert rows(migrated, f"SELECT count(*) FROM {table}", {}) == [(0,)]


def test_unknown_match_404(client):
    missing = uuid.uuid4()
    for path, body in (("transcript", {"segments": [segment(1)]}), ("fact-checks", fact_check())):
        resp = post(client, missing, path, body)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "match not found"


def test_transcript_upsert_is_idempotent_and_ordered(client, migrated, match):
    # Finals can arrive out of seq order; a retried batch must not duplicate.
    batch = {"segments": [segment(2, "two", "con"), segment(1, "one")]}
    assert post(client, match["id"], "transcript", batch).status_code == 204
    assert post(client, match["id"], "transcript", batch).status_code == 204
    overlap = {"segments": [segment(2, "two, revised", "con"), segment(3, "three")]}
    assert post(client, match["id"], "transcript", overlap).status_code == 204

    stored = rows(
        migrated,
        "SELECT seq, stance, text, start_ms, end_ms FROM transcript_segments "
        "WHERE match_id = :m ORDER BY seq",
        {"m": match["id"]},
    )
    assert stored == [
        (1, "pro", "one", 1000, 1500),
        (2, "con", "two, revised", 2000, 2500),
        (3, "pro", "three", 3000, 3500),
    ]


def test_transcript_duplicate_seq_in_one_batch(client, migrated, match):
    body = {"segments": [segment(1, "first"), segment(1, "second")]}
    assert post(client, match["id"], "transcript", body).status_code == 204
    assert rows(migrated, "SELECT text FROM transcript_segments", {}) == [("second",)]


def test_transcript_accepted_after_match_end(client, migrated, topic_ids):
    pro, con = auth_device(client), auth_device(client)
    match_id = insert_match(migrated, topic_ids[0], pro["user_id"], con["user_id"])
    ended = client.post(
        f"/matches/{match_id}/end", headers={"Authorization": f"Bearer {pro['token']}"}
    )
    assert ended.status_code == 204
    assert post(client, match_id, "transcript", {"segments": [segment(1)]}).status_code == 204


@pytest.mark.parametrize(
    "bad", [{"stance": "judge"}, {"text": ""}, {"seq": -1}, {"end_ms": 2**31}]
)
def test_invalid_segment_422(client, match, bad):
    body = {"segments": [{**segment(1), **bad}]}
    assert post(client, match["id"], "transcript", body).status_code == 422


def test_fact_check_stored_once(client, migrated, match):
    body = fact_check(requested_by=match["pro"])
    assert post(client, match["id"], "fact-checks", body).status_code == 204
    assert post(client, match["id"], "fact-checks", body).status_code == 204
    # Same request, second claim: a separate row.
    second = fact_check(request_id=body["request_id"], claim="Another claim")
    assert post(client, match["id"], "fact-checks", second).status_code == 204

    stored = rows(
        migrated,
        "SELECT claim, requested_by::text, mode, usage->>'input_tokens', "
        "estimated_cost_usd::float, extract(epoch from created_at)::int "
        "FROM fact_checks ORDER BY claim",
        {},
    )
    assert stored == [
        ("A claim", match["pro"], "on_demand", "10", 0.044374, 1767225600),
        ("Another claim", None, "on_demand", "10", 0.044374, 1767225600),
    ]


def test_fact_check_nullable_fields(client, migrated, match):
    body = fact_check(mode="auto", usage=None, estimated_cost_usd=None)
    assert post(client, match["id"], "fact-checks", body).status_code == 204
    stored = rows(
        migrated,
        "SELECT requested_by IS NULL, usage IS NULL, estimated_cost_usd IS NULL FROM fact_checks",
        {},
    )
    assert stored == [(True, True, True)]


def test_fact_check_nuance_fields(client, migrated, match):
    nuance = fact_check(
        claim="Deep", depth="nuance", explanation="Because.", key_points=["Right", "Missing"]
    )
    for body in (fact_check(claim="Plain"), nuance):  # the first has no depth, like an old agent
        assert post(client, match["id"], "fact-checks", body).status_code == 204
    stored = rows(
        migrated,
        "SELECT claim, depth, explanation, key_points FROM fact_checks ORDER BY claim",
        {},
    )
    assert stored == [
        ("Deep", "nuance", "Because.", ["Right", "Missing"]),
        ("Plain", "quick", None, None),
    ]


def test_fact_check_unknown_depth_422(client, match):
    assert post(client, match["id"], "fact-checks", fact_check(depth="deep")).status_code == 422


def test_fact_check_from_non_participant_422(client, match):
    body = fact_check(requested_by=str(uuid.uuid4()))
    assert post(client, match["id"], "fact-checks", body).status_code == 422


def test_migration_downgrades_and_upgrades(migrated):
    from alembic.config import Config

    from alembic import command
    from tests.conftest import REPO_ROOT

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    command.downgrade(cfg, "0005")
    command.downgrade(cfg, "0004")
    command.downgrade(cfg, "0003")
    command.downgrade(cfg, "0002")
    command.upgrade(cfg, "head")
    assert rows(migrated, "SELECT count(*) FROM transcript_segments", {}) == [(0,)]


def test_accounts_migration_keeps_devices(migrated):
    from alembic.config import Config

    from alembic import command
    from tests.conftest import REPO_ROOT

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    run_sql(migrated, "TRUNCATE users CASCADE")
    command.downgrade(cfg, "0005")
    run_sql(migrated, "INSERT INTO users (id, device_id) VALUES (gen_random_uuid(), 'd1')")
    command.upgrade(cfg, "head")
    joined = "SELECT device_id FROM user_devices d JOIN users u ON u.id = d.user_id"
    assert rows(migrated, joined, {}) == [("d1",)]
    command.downgrade(cfg, "0005")
    assert rows(migrated, "SELECT device_id FROM users", {}) == [("d1",)]
    command.upgrade(cfg, "head")
