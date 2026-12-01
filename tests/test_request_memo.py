"""app/core/request_memo.py: a value is built once per GET / HEAD request, never shared between requests,
not used for writes or outside requests, and cleared by access.forget()."""
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

import tests.base  # noqa: F401  (test environment first)
from app.core import request_memo
from app.services import access


def make_app(builds: list):
    app = FastAPI()
    app.add_middleware(request_memo.RequestMemoMiddleware)

    def build():
        builds.append(1)
        return len(builds)

    def dep():                                       # a sync dependency runs in its own worker thread
        return request_memo.get("k", build)

    from fastapi import Depends

    @app.get("/twice")
    def twice(first: int = Depends(dep)):
        return {"first": first, "second": request_memo.get("k", build)}

    @app.get("/forget")
    def forget():
        first = request_memo.get("k", build)
        access.forget()
        return {"first": first, "second": request_memo.get("k", build)}

    @app.post("/twice")
    def twice_post():
        return {"first": request_memo.get("k", build), "second": request_memo.get("k", build)}

    return app


class RequestMemoTests(unittest.TestCase):
    def test_once_per_get_request_and_never_shared(self):
        builds: list = []
        client = TestClient(make_app(builds))
        self.assertEqual(client.get("/twice").json(), {"first": 1, "second": 1})    # dependency + endpoint
        self.assertEqual(client.get("/twice").json(), {"first": 2, "second": 2})    # a new request: built again
        self.assertEqual(len(builds), 2)

    def test_writes_and_forget_get_fresh_values(self):
        builds: list = []
        client = TestClient(make_app(builds))
        self.assertEqual(client.post("/twice").json(), {"first": 1, "second": 2})   # no memo for writes
        self.assertEqual(client.get("/forget").json(), {"first": 3, "second": 4})   # access.forget() clears it

    def test_outside_a_request_builds_every_time(self):
        builds: list = []
        request_memo.get("k", lambda: builds.append(1))
        request_memo.get("k", lambda: builds.append(1))
        self.assertEqual(len(builds), 2)


if __name__ == "__main__":
    unittest.main()
