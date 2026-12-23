"""/me/debates: access, removal, retention, moderation, and the analysis flow."""

import asyncio
import time
import uuid

import pytest

from app.analysis.analyzer import Analysis, AnalysisError
from app.analysis.runner import AnalysisRunner
from app.analysis.schema import validate_result
from tests.conftest import auth_device, run_sql
from tests.test_analysis import SUMMARY
from tests.test_internal_matches import fact_check, post, rows, segment
from tests.test_moderation import hdr, insert_match, install_fake_lk, report

TABLES = ("transcript_segments", "fact_checks", "transcript_analyses")


class FakeAnalyzer:
    def __init__(self):
        self.calls = []
        self.gate = None  # an asyncio.Event made on the server's loop
        self.error = None

    async def analyze(self, topic, lines):
        self.calls.append((topic, lines))
        if self.gate:
            await self.gate.wait()
        if self.error:
            raise self.error
        result = validate_result({"findings": [], "summary": SUMMARY}, lines)
        return Analysis(result, "fake", {"input_tokens": 1})


@pytest.fixture
def analyzer(client):
    fake = FakeAnalyzer()
    client.app.state.analysis = AnalysisRunner(
        client.app.state.sessionmaker, fake, settle_seconds=0
    )
    return fake


class Debate:
    def __init__(self, client, migrated, topic_id, *, ended=True, speech=True):
        self.client, self.db = client, migrated
        self.pro, self.con = auth_device(client), auth_device(client)
        self.id = insert_match(migrated, topic_id, self.pro["user_id"], self.con["user_id"])
        if speech:
            batch = {"segments": [segment(1, "One."), segment(2, "Two.", "con")]}
            assert post(client, self.id, "transcript", batch).status_code == 204
        if ended:
            client.post(f"/matches/{self.id}/end", headers=hdr(self.pro))

    def call(self, method, user, path=""):
        return self.client.request(method, f"/me/debates/{self.id}{path}", headers=hdr(user))

    def sql(self, statement):
        run_sql(self.db, statement, {"m": self.id})

    def stored(self):
        return [
            rows(self.db, f"SELECT count(*) FROM {t} WHERE match_id = :m", {"m": self.id})[0][0]
            for t in TABLES
        ]

    def finished(self, user=None):
        """The analysis, once it is no longer pending."""
        for _ in range(100):
            body = self.call("GET", user or self.pro, "/analysis").json()
            if body["status"] != "pending":
                return body
            time.sleep(0.02)
        raise AssertionError("analysis never finished")


@pytest.fixture
def debate(client, migrated, topic_ids):
    return Debate(client, migrated, topic_ids[0])


def listed(client, user, **params):
    resp = client.get("/me/debates", params=params, headers=hdr(user))
    assert resp.status_code == 200, resp.text
    return resp.json()


ENDPOINTS = [("GET", ""), ("DELETE", ""), ("POST", "/analysis"), ("GET", "/analysis")]


# --------------------------------------------------------------------- access


@pytest.mark.parametrize("method,path", ENDPOINTS)
def test_participants_only(client, debate, analyzer, method, path):
    stranger = auth_device(client)
    resp = debate.call(method, stranger, path)
    assert (resp.status_code, resp.json()["detail"]) == (403, "not a participant of this match")
    url = f"/me/debates/{debate.id}{path}"
    assert client.request(method, url).status_code == 401
    missing = client.request(method, f"/me/debates/{uuid.uuid4()}{path}", headers=hdr(stranger))
    assert missing.status_code == 404
    assert listed(client, stranger)["debates"] == []
    assert client.get("/me/debates").status_code == 401
    assert analyzer.calls == []


def test_both_see_the_same_debate(client, debate):
    post(client, debate.id, "fact-checks", fact_check(requested_by=debate.pro["user_id"]))
    pro, con = (debate.call("GET", u).json() for u in (debate.pro, debate.con))
    assert (pro.pop("your_stance"), con.pop("your_stance")) == ("pro", "con")
    assert pro == con
    assert [(s["seq"], s["stance"], s["text"]) for s in pro["segments"]] == [
        (1, "pro", "One."), (2, "con", "Two."),
    ]
    assert (pro["segment_count"], pro["fact_check_count"]) == (2, 1)
    assert pro["analysis_status"] == "none"
    # Who asked, and what it cost, stay on the server.
    assert not {"requested_by", "usage", "estimated_cost_usd"} & pro["fact_checks"][0].keys()
    for user, stance in ((debate.pro, "pro"), (debate.con, "con")):
        (item,) = listed(client, user)["debates"]
        assert (item["match_id"], item["your_stance"]) == (debate.id, stance)


def test_verdicts_are_placed_after_the_speech_they_check(client, debate):
    debate.sql("UPDATE transcript_segments SET created_at = to_timestamp(1000 + seq * 10)")
    later = {"segments": [segment(3, "Three.", "con")]}
    post(client, debate.id, "transcript", later)
    for body in (
        fact_check(claim="early", ts=1025),
        fact_check(claim="early", ts=1900000000, depth="nuance", explanation="E", key_points=[]),
        fact_check(claim="none yet", ts=1001),
        fact_check(claim="late", ts=1900000001),
    ):
        assert post(client, debate.id, "fact-checks", body).status_code == 204
    checks = debate.call("GET", debate.pro).json()["fact_checks"]
    assert [(c["claim"], c["depth"], c["after_seq"]) for c in checks] == [
        ("none yet", "quick", None),
        ("early", "quick", 2),
        ("early", "nuance", 2),
        ("late", "quick", 3),
    ]


def test_list_is_newest_first_and_paginated(client, migrated, topic_ids):
    me = auth_device(client)
    ids = []
    for i in range(5):
        other = auth_device(client)
        sides = (me, other) if i % 2 else (other, me)
        ids.append(insert_match(migrated, topic_ids[0], *(u["user_id"] for u in sides)))
        # Two share a start time, so the id has to break the tie.
        run_sql(
            migrated,
            "UPDATE matches SET started_at = to_timestamp(:t) WHERE id = :m",
            {"t": 1000 + min(i, 3), "m": ids[-1]},
        )
    ids = [*sorted(ids[3:], reverse=True), *reversed(ids[:3])]

    page, seen = listed(client, me, limit=2), []
    while True:
        seen += [d["match_id"] for d in page["debates"]]
        if page["next_before"] is None:
            break
        # Removing the cursor's debate must not break paging.
        client.delete(f"/me/debates/{page['next_before']}", headers=hdr(me))
        page = listed(client, me, limit=2, before=page["next_before"])
    assert seen == ids
    for params in ({"limit": 0}, {"limit": 101}, {"before": "x"}):
        assert client.get("/me/debates", params=params, headers=hdr(me)).status_code == 422


# ------------------------------------------------------------------- deletion


def test_delete_is_per_user_and_purges_after_both(client, debate, analyzer):
    post(client, debate.id, "fact-checks", fact_check())
    debate.call("POST", debate.pro, "/analysis")
    debate.finished()

    for _ in range(2):  # idempotent
        assert debate.call("DELETE", debate.pro).status_code == 204
    assert listed(client, debate.pro)["debates"] == []
    for method, path in ENDPOINTS:
        if method != "DELETE":
            assert debate.call(method, debate.pro, path).status_code == 404
    assert len(listed(client, debate.con)["debates"]) == 1
    assert debate.call("GET", debate.con).json()["analysis_status"] == "done"
    assert debate.stored() == [2, 1, 1]

    assert debate.call("DELETE", debate.con).status_code == 204
    assert debate.stored() == [0, 0, 0]
    assert debate.call("DELETE", debate.con).status_code == 204
    assert debate.call("GET", debate.con).status_code == 404


def test_late_agent_data_after_a_purge_is_dropped(client, debate):
    for user in (debate.pro, debate.con):
        debate.call("DELETE", user)
    late = {"segments": [segment(3)]}
    assert post(client, debate.id, "transcript", late).status_code == 204
    assert post(client, debate.id, "fact-checks", fact_check()).status_code == 204
    assert debate.stored() == [0, 0, 0]


def test_analysis_finishing_after_a_purge_is_discarded(client, debate, analyzer):
    analyzer.gate = client.portal.call(asyncio.Event)
    debate.call("POST", debate.pro, "/analysis")
    for user in (debate.pro, debate.con):
        debate.call("DELETE", user)
    client.portal.call(analyzer.gate.set)
    client.portal.call(asyncio.sleep, 0.1)
    assert debate.stored() == [0, 0, 0]


def purge(client, days=90):
    from app.retention import purge_expired

    return client.portal.call(purge_expired, client.app.state.sessionmaker, days)


def test_retention_purge(client, migrated, topic_ids):
    old, fresh, moderated, abandoned = (
        Debate(client, migrated, topic_ids[0]) for _ in range(4)
    )
    past = "now() - interval '91 days'"
    old.sql(f"UPDATE matches SET ended_at = {past} WHERE id = :m")
    fresh.sql("UPDATE matches SET ended_at = now() - interval '89 days' WHERE id = :m")
    moderated.sql(
        f"UPDATE matches SET ended_at = {past}, ended_reason = 'moderation' WHERE id = :m"
    )
    abandoned.sql(f"UPDATE matches SET ended_at = NULL, started_at = {past} WHERE id = :m")

    assert purge(client) == 3
    assert [d.stored()[0] for d in (old, fresh, moderated, abandoned)] == [0, 2, 0, 0]
    assert listed(client, old.pro)["debates"] == []
    assert old.call("GET", old.con).status_code == 404
    assert len(listed(client, fresh.pro)["debates"]) == 1
    assert purge(client) == 0


# ----------------------------------------------------------------- moderation


def test_moderation_ended_match_is_never_exposed(client, debate, analyzer):
    install_fake_lk(client)
    debate.call("POST", debate.pro, "/analysis")
    debate.finished()
    assert report(client, debate.id, debate.pro, "underage").status_code == 204
    for user in (debate.pro, debate.con):
        assert listed(client, user)["debates"] == []
        for method, path in ENDPOINTS:
            assert debate.call(method, user, path).status_code == 404
    assert debate.stored() == [2, 0, 1]  # hidden, and users can't delete the evidence


# ------------------------------------------------------------------- analysis


def test_analysis_runs_once_and_both_see_it(client, debate, analyzer):
    analyzer.gate = client.portal.call(asyncio.Event)
    assert debate.call("GET", debate.pro, "/analysis").json() == {"status": "none", "result": None}
    for user in (debate.pro, debate.con, debate.pro):
        resp = debate.call("POST", user, "/analysis")
        assert (resp.status_code, resp.json()["status"]) == (202, "pending")
    assert listed(client, debate.con)["debates"][0]["analysis_status"] == "pending"
    client.portal.call(analyzer.gate.set)

    pro, con = debate.finished(debate.pro), debate.finished(debate.con)
    assert pro == con == {"status": "done", "result": {"findings": [], "summary": SUMMARY}}
    again = debate.call("POST", debate.con, "/analysis")
    assert (again.status_code, again.json()) == (202, pro)
    ((topic, lines),) = analyzer.calls
    assert topic and [tuple(x) for x in lines] == [(1, "pro", "One."), (2, "con", "Two.")]


def test_failed_analysis_can_be_started_again_by_either(client, debate, analyzer):
    analyzer.error = AnalysisError("x")
    debate.call("POST", debate.pro, "/analysis")
    assert debate.finished() == {"status": "failed", "result": None}
    analyzer.error = None
    assert debate.call("POST", debate.con, "/analysis").json()["status"] == "pending"
    assert debate.finished()["status"] == "done"


def test_analysis_lost_in_a_crash_counts_as_failed(client, debate, analyzer):
    debate.sql(
        "INSERT INTO transcript_analyses (match_id, status, requested_by, requested_at) "
        "SELECT id, 'pending', user_pro, now() - interval '11 minutes' FROM matches WHERE id = :m"
    )
    assert debate.finished()["status"] == "failed"
    debate.call("POST", debate.pro, "/analysis")
    assert debate.finished()["status"] == "done"


def test_shutdown_marks_a_running_analysis_failed(client, debate, analyzer):
    analyzer.gate = client.portal.call(asyncio.Event)
    debate.call("POST", debate.pro, "/analysis")
    client.portal.call(asyncio.sleep, 0.05)
    client.portal.call(client.app.state.analysis.aclose)
    assert debate.finished()["status"] == "failed"


def test_daily_cap_per_user(client, migrated, topic_ids, analyzer, sync_redis_client):
    debates = [Debate(client, migrated, topic_ids[0]) for _ in range(6)]
    me = debates[0].pro
    for d in debates[1:]:
        run_sql(
            migrated,
            "UPDATE matches SET user_pro = :u WHERE id = :m",
            {"u": me["user_id"], "m": d.id},
        )
    for d in debates[:5]:
        assert d.call("POST", me, "/analysis").status_code == 202
        d.finished(me)
    # Looking at one that exists stays free.
    assert debates[0].call("POST", me, "/analysis").status_code == 202

    last = debates[5]
    resp = last.call("POST", me, "/analysis")
    assert resp.status_code == 429
    assert "all 5" in resp.json()["detail"]
    assert last.call("GET", me, "/analysis").json()["status"] == "none"
    assert last.call("POST", last.con, "/analysis").status_code == 202  # the cap is per user
    (key,) = sync_redis_client.keys(f"analysis_daily:{me['user_id']}:*")
    assert 0 < sync_redis_client.ttl(key) <= 86400


def test_analysis_needs_a_finished_debate_with_speech(client, migrated, topic_ids, analyzer):
    silent = Debate(client, migrated, topic_ids[0], speech=False)
    assert silent.call("POST", silent.pro, "/analysis").status_code == 409

    live = Debate(client, migrated, topic_ids[0], ended=False)
    assert live.call("POST", live.pro, "/analysis").status_code == 409
    live.sql(
        "UPDATE transcript_segments SET created_at = now() - interval '11 minutes' "
        "WHERE match_id = :m"
    )
    assert live.call("POST", live.pro, "/analysis").status_code == 202  # never ended properly
    assert live.finished()["status"] == "done"


def test_analysis_without_an_api_key_is_503(client, debate):
    client.app.state.analysis = None
    assert debate.call("POST", debate.pro, "/analysis").status_code == 503
    assert debate.call("GET", debate.pro, "/analysis").json()["status"] == "none"
