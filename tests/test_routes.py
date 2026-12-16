"""Every (method, path) must be registered once: FastAPI silently uses the
first match, so a second handler for the same route is dead code."""

from collections import Counter

from main import app


def test_no_route_is_registered_twice():
    seen = Counter(
        (method, route.path)
        for route in app.routes
        for method in (getattr(route, "methods", None) or ())
    )
    duplicates = sorted(key for key, count in seen.items() if count > 1)
    assert not duplicates, f"Routes registered more than once: {duplicates}"
