"""Edge caching: only the public MBA reference routes, never anything per-student."""
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from api.main import EDGE_CACHEABLE, app

PUBLIC = {
    "/api/v1/mba/exams", "/api/v1/mba/exams/{exam_id}", "/api/v1/mba/papers",
    "/api/v1/mba/colleges", "/api/v1/mba/programs", "/api/v1/mba/programs/{slug}",
}


def sample(path: str) -> str:
    return path.replace("{exam_id}", "cat").replace("{slug}", "iim-ahmedabad")


def test_rule_matches_exactly_the_public_reference_routes():
    get_routes = {r.path for r in app.routes if isinstance(r, APIRoute) and "GET" in r.methods}
    assert PUBLIC <= get_routes
    for path in get_routes:
        concrete = "/".join("x1" if part.startswith("{") else part for part in path.split("/"))
        concrete = sample(path) if path in PUBLIC else concrete
        assert bool(EDGE_CACHEABLE.match(concrete)) == (path in PUBLIC), path


def test_personal_and_nested_paths_are_never_cacheable():
    for path in ("/api/v1/mba/me/dashboard", "/api/v1/mba/me/live-interviews", "/api/v1/mba/exams/cat/attempts",
                 "/api/v1/mba/papers/p1", "/api/v1/mba/exams/../me/profile", "/api/v1/auth/me"):
        assert not EDGE_CACHEABLE.match(path), path


def test_header_only_on_successful_public_gets():
    client = TestClient(app)
    ok = client.get("/api/health")
    assert "s-maxage" not in ok.headers.get("cache-control", "")
    personal = client.get("/api/v1/mba/me/dashboard")  # 401 (or 503 without a database here): never cached
    assert personal.status_code != 200 and "s-maxage" not in personal.headers.get("cache-control", "")


def test_middleware_sets_the_header_only_for_public_200s():
    # The same middleware function on a stub app, so a 200 needs no database.
    from fastapi import FastAPI
    from api.main import EDGE_CACHE_CONTROL, edge_cache_public_mba

    stub = FastAPI()
    stub.middleware("http")(edge_cache_public_mba)

    @stub.get("/api/v1/mba/exams/{exam_id}")
    def exam(exam_id: str) -> dict:
        return {"id": exam_id}

    @stub.get("/api/v1/mba/me/dashboard")
    def mine() -> dict:
        return {"private": True}

    @stub.post("/api/v1/mba/exams/{exam_id}")
    def post_exam(exam_id: str) -> dict:
        return {"id": exam_id}

    c = TestClient(stub)
    assert c.get("/api/v1/mba/exams/cat").headers.get("cache-control") == EDGE_CACHE_CONTROL
    assert "s-maxage" not in c.get("/api/v1/mba/me/dashboard").headers.get("cache-control", "")
    assert "s-maxage" not in c.post("/api/v1/mba/exams/cat").headers.get("cache-control", "")


def test_cors_header_is_sent_even_without_an_origin():
    # The edge caches without varying on Origin, so a copy made for a request
    # without Origin must still carry the header browsers need.
    client = TestClient(app)
    plain = client.get("/api/health")
    assert plain.headers.get("access-control-allow-origin") == "*"
    browser = client.get("/api/health", headers={"Origin": "https://procounsel.co.in"})
    assert browser.headers.get("access-control-allow-origin") == "*"
    assert "access-control-allow-credentials" not in browser.headers
    error = client.get("/api/v1/mba/me/dashboard")
    assert error.status_code != 200 and error.headers.get("access-control-allow-origin") == "*"
