"""
Who a request is counted against, and what the health answer costs.

Only a valid token has a limit of its own. Everything else (no header, or a
token that is not valid) is counted against the address it came from. Behind a
relay every caller has the same address, and a valid token keeps its own count.
"""

from __future__ import annotations

import pytest

from memory_vault.api import deps
from memory_vault.api.app import create_app
from memory_vault.api.deps import create_token, hash_token, look_up_token, revoke_token
from memory_vault.config import InvalidSetting
from memory_vault.models.db import execute_query
from tests.test_request_checks import RELAY, UNKNOWN_TOKEN, make_client

LIMIT = 5


@pytest.fixture
def limited(monkeypatch):
    monkeypatch.setenv("API_RATE_LIMIT_PER_MIN", str(LIMIT))
    return create_app()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _spend_the_anonymous_limit(client, headers_for) -> None:
    for i in range(LIMIT):
        r = await client.get("/api/spaces", headers=headers_for(i))
        assert r.status_code == 401, f"request {i} answered {r.status_code}"
    r = await client.get("/api/spaces", headers=headers_for(LIMIT))
    assert r.status_code == 429, "the caller should be over the limit by now"


class TestAValidTokenIsCountedSeparately:
    @pytest.mark.parametrize(
        "kind",
        ["no_token", "one_unknown_token", "a_new_unknown_token_each_time", "a_revoked_token"],
    )
    async def test_a_valid_token_behind_the_same_address_is_still_answered(self, limited, kind):
        valid = await create_token("valid")
        revoked = await create_token("revoked-one")
        assert await revoke_token(revoked[:11])
        headers_for = {
            "no_token": lambda i: {},
            "one_unknown_token": lambda i: _bearer(UNKNOWN_TOKEN),
            "a_new_unknown_token_each_time": lambda i: _bearer("mv_" + f"{i:043d}"),
            "a_revoked_token": lambda i: _bearer(revoked),
        }[kind]

        async with make_client(limited, peer=RELAY) as client:
            await _spend_the_anonymous_limit(client, headers_for)
            again = await client.get("/api/spaces", headers=headers_for(0))
            own = await client.get("/api/spaces", headers=_bearer(valid))

        assert again.status_code == 429, "the anonymous caller keeps getting 429"
        assert own.status_code == 200, own.text

    async def test_another_address_is_not_affected(self, limited):
        valid = await create_token("valid")

        async with make_client(limited, peer=RELAY) as anonymous:
            await _spend_the_anonymous_limit(anonymous, lambda i: {})
        async with make_client(limited, peer=("203.0.113.9", 1)) as other:
            r = await other.get("/api/spaces", headers=_bearer(valid))

        assert r.status_code == 200

    async def test_a_429_carries_a_retry_after(self, limited):
        async with make_client(limited, peer=RELAY) as client:
            await _spend_the_anonymous_limit(client, lambda i: {})
            r = await client.get("/api/spaces")

        assert r.status_code == 429
        assert 1 <= int(r.headers["retry-after"]) <= 61


class TestPagesAreNotCounted:
    """The dashboard page and its files are never answered 429."""

    async def test_with_the_address_over_its_limit_pages_load_and_the_api_still_counts(
        self, limited
    ):
        valid = await create_token("valid")

        async with make_client(limited, peer=RELAY) as client:
            await _spend_the_anonymous_limit(client, lambda i: {})
            pages = [
                (await client.get(path)).status_code
                for path in ("/", "/index.html", "/assets/index.js", "/memories/some-page")
            ]
            head = (await client.head("/")).status_code
            api = await client.get("/api/spaces", headers=_bearer(valid))
            anonymous = await client.get("/api/spaces")

        assert 429 not in pages and head != 429
        assert api.status_code == 200
        assert anonymous.status_code == 429

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/api"),
            ("GET", "/api/"),
            ("GET", "/api/unknown"),
            ("GET", "/api/mcp/sse"),
            ("HEAD", "/api/spaces"),
            ("GET", "/%61pi/spaces"),
            ("POST", "/"),
            ("DELETE", "/index.html"),
        ],
    )
    async def test_no_path_to_the_api_or_the_mcp_mount_is_exempt(self, limited, method, path):
        async with make_client(limited, peer=RELAY) as client:
            await _spend_the_anonymous_limit(client, lambda i: {})
            r = await client.request(method, path)

        assert r.status_code == 429, f"{method} {path} answered {r.status_code}"


class TestAValidTokenHasALimitOfItsOwn:
    async def test_one_token_over_the_limit_gets_429(self, limited):
        token = await create_token("busy")

        async with make_client(limited, peer=RELAY) as client:
            answers = [
                (await client.get("/api/spaces", headers=_bearer(token))).status_code
                for _ in range(LIMIT + 1)
            ]

        assert answers == [200] * LIMIT + [429]

    async def test_two_tokens_do_not_share_a_limit(self, limited):
        busy = await create_token("busy")
        quiet = await create_token("quiet")

        async with make_client(limited, peer=RELAY) as client:
            for _ in range(LIMIT + 1):
                await client.get("/api/spaces", headers=_bearer(busy))
            r = await client.get("/api/spaces", headers=_bearer(quiet))

        assert r.status_code == 200

    async def test_a_valid_token_is_not_counted_against_its_address(self, limited):
        token = await create_token("valid")

        async with make_client(limited, peer=RELAY) as client:
            for _ in range(LIMIT):
                await client.get("/api/spaces", headers=_bearer(token))
            anonymous = await client.get("/api/spaces")

        assert anonymous.status_code == 401, "the address had no anonymous requests yet"


class TestEmptyBucketsAreRemoved:
    async def test_a_bucket_with_no_hits_in_the_window_is_dropped(self, limited):
        buckets = _find_the_buckets(limited)

        async with make_client(limited, peer=RELAY) as client:
            await client.get("/api/spaces")
        assert any(RELAY[0] in key for key in buckets), "precondition: the address has a bucket"

        # Make every recorded hit two minutes old, then let another caller in.
        for hits in buckets.values():
            aged = [t - 120.0 for t in hits]
            hits.clear()
            hits.extend(aged)
        async with make_client(limited, peer=("203.0.113.50", 9)) as other:
            await other.get("/api/spaces")

        assert not any(RELAY[0] in key for key in buckets), list(buckets)


def _find_the_buckets(app):
    """The dict of hit queues of whatever layer limits requests."""
    if app.middleware_stack is None:
        app.middleware_stack = app.build_middleware_stack()
    layer = app.middleware_stack
    seen = 0
    while layer is not None and seen < 20:
        for holder in (layer, getattr(layer, "limiter", None)):
            hits = getattr(holder, "_hits", None)
            if hits is not None:
                return hits
        layer = getattr(layer, "app", None)
        seen += 1
    raise AssertionError("no rate limiter found in the middleware stack")


class TestTheTokenLookupIsOneIndexedQuery:
    async def test_the_lookup_asks_for_one_hash(self, monkeypatch):
        for i in range(5):
            await create_token(f"other-{i}")
        token = await create_token("wanted")
        seen: list[tuple] = []
        real = deps.fetch_all

        async def spy(sql, params=None, *a, **kw):
            seen.append((sql, params))
            return await real(sql, params, *a, **kw)

        monkeypatch.setattr(deps, "fetch_all", spy)

        result = await look_up_token(token)

        assert result.is_valid
        assert len(seen) == 1
        assert seen[0][1] and hash_token(token) in seen[0][1], "the query should carry the hash"


class TestHealthIsAnsweredFromACache:
    @pytest.fixture
    def counted(self, monkeypatch):
        from memory_vault.api.routers import health

        calls = {"n": 0, "healthy": True}

        async def fake_check():
            calls["n"] += 1
            return {"status": "healthy" if calls["healthy"] else "unhealthy"}

        monkeypatch.setattr(health, "health_check", fake_check)
        reset = getattr(health, "_reset_cache", lambda: None)
        reset()
        yield calls
        reset()

    async def test_many_calls_use_few_database_checks(self, app, counted):
        async with make_client(app) as client:
            answers = [(await client.get("/api/health")).status_code for _ in range(300)]

        assert set(answers) == {200}
        assert counted["n"] <= 3, f"{counted['n']} database checks for 300 calls"

    async def test_calls_at_the_same_moment_share_one_check(self, app, counted):
        import asyncio

        async with make_client(app) as client:
            answers = await asyncio.gather(*(client.get("/api/health") for _ in range(50)))

        assert {r.status_code for r in answers} == {200}
        assert counted["n"] <= 3, f"{counted['n']} database checks for 50 simultaneous calls"

    async def test_it_turns_degraded_within_the_cache_time_after_the_database_stops(
        self, app, counted, monkeypatch
    ):
        import asyncio

        from memory_vault.api.routers import health

        monkeypatch.setattr(health, "HEALTH_CACHE_SECONDS", 0.2, raising=False)

        async with make_client(app) as client:
            assert (await client.get("/api/health")).status_code == 200
            counted["healthy"] = False
            await asyncio.sleep(0.3)
            r = await client.get("/api/health")

        assert r.status_code == 503
        assert r.json()["status"] == "degraded"

    async def test_health_is_not_counted_against_the_limit(self, limited, counted):
        async with make_client(limited, peer=RELAY) as client:
            answers = [(await client.get("/api/health")).status_code for _ in range(LIMIT * 3)]

        assert set(answers) == {200}


class TestTheLimitSetting:
    @pytest.mark.parametrize("value", ["0", "-1", "-120"])
    def test_a_limit_of_zero_or_below_stops_the_start_with_a_clear_message(
        self, monkeypatch, value
    ):
        monkeypatch.setenv("API_RATE_LIMIT_PER_MIN", value)

        with pytest.raises(InvalidSetting) as raised:
            create_app()

        message = str(raised.value)
        assert "API_RATE_LIMIT_PER_MIN" in message
        assert value in message
        assert "1" in message

    def test_a_limit_of_one_starts(self, monkeypatch):
        monkeypatch.setenv("API_RATE_LIMIT_PER_MIN", "1")

        create_app()


async def test_expired_tokens_are_anonymous_for_the_limit(limited):
    token = await create_token("lapsed")
    await execute_query(
        "UPDATE api_tokens SET expires_at = now() - interval '1 minute' WHERE token_prefix = %s",
        (token[:11],),
    )
    valid = await create_token("valid")

    async with make_client(limited, peer=RELAY) as client:
        for _ in range(LIMIT):
            r = await client.get("/api/spaces", headers=_bearer(token))
            assert r.status_code == 401
        over = await client.get("/api/spaces", headers=_bearer(token))
        own = await client.get("/api/spaces", headers=_bearer(valid))

    assert over.status_code == 429
    assert own.status_code == 200
