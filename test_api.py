import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient

import api
import store


class Contract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, DB_PATH=tmp.name + "/test.db"))
        self.client = self.enterContext(TestClient(api.app))
        self.writer = store.issue("a", "writer", quota=2)
        self.reader = store.issue("a", "reader")
        self.other = store.issue("b", "writer")

    def call(self, method="GET", key=None, path="", name=None, token="request1", version=1):
        headers = {"Authorization": "Bearer " + (key or self.writer),
                   "Idempotency-Key": token, "X-Expected-Version": str(version)}
        return self.client.request(method, "/v1/projects" + path, headers=headers,
                                   json={"name": name} if name is not None else None)

    def test_probes(self):
        for path in ("/live", "/ready", "/openapi.json"):
            self.assertEqual(self.client.get(path).status_code, 200)

    def test_isolation(self):
        path = "/" + self.call("POST", name="first").json()["id"]
        for method in ("GET", "PATCH", "DELETE"):
            self.assertEqual(self.call(method, self.other, path, "x").status_code, 404)
        self.assertEqual(self.call(key=self.other).json()["items"], [])
        self.assertEqual(self.call("POST", self.other, name="first").status_code, 201)
        self.assertEqual(self.call(path=path, key=self.reader).status_code, 200)
        self.assertEqual(self.call("DELETE", self.reader, path).status_code, 403)

    def test_race(self):
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _: self.call("POST", name="once"), range(8)))
        self.assertEqual({r.status_code for r in results}, {201})
        self.assertEqual(len({r.json()["id"] for r in results}), 1)
        self.assertEqual(self.call("POST", name="changed").status_code, 409)
        events = self.client.get("/v1/audit", headers={"Authorization": "Bearer " + self.reader})
        self.assertEqual([r["action"] for r in events.json()], ["issue.writer","issue.reader","create"])

    def test_versions(self):
        path = "/" + self.call("POST", name="first").json()["id"]
        self.assertEqual(self.call("PATCH", path=path, name="new").json()["version"], 2)
        self.assertEqual(self.call("PATCH", path=path, name="lost").status_code, 409)
        self.assertEqual(self.call("DELETE", path=path).status_code, 409)
        self.assertEqual(self.call("DELETE", path=path, version=2).status_code, 204)
        self.assertEqual(self.call(path=path).status_code, 404)

    def test_quota_and_cursor(self):
        for i in range(3):
            response = self.call("POST", name=str(i), token="resource"+str(i))
            self.assertEqual(response.status_code, 201 if i < 2 else 409)
        first = self.call(path="?limit=1").json()
        second = self.call(path="?after="+first["next_cursor"]).json()
        self.assertEqual(len(second["items"]), 1)
        self.assertNotEqual(first["items"], second["items"])
        self.assertIsNone(second["next_cursor"])

    def test_auth(self):
        self.assertEqual(self.client.get("/v1/projects").status_code, 401)
        store.revoke("a", store.digest(self.writer)[:16])
        self.assertEqual(self.call().status_code, 401)
        with store.transaction() as db:
            db.execute("UPDATE credentials SET expires=0")
        self.assertEqual(self.call(key=self.reader).status_code, 401)

    def test_limits(self):
        with patch.object(api, "RPM", 1), patch.object(api.time, "time", return_value=123456):
            self.assertEqual(self.call().status_code, 200)
            self.assertEqual(self.call(key=self.reader).status_code, 429)
            self.assertEqual(self.call(key=self.other).status_code, 200)

    def test_validation(self):
        self.assertEqual(self.call("POST", name="  ").status_code, 422)
        self.assertEqual(self.call("POST", name="test", token="tiny").status_code, 422)
        self.assertEqual(self.call(path="?limit=101").status_code, 422)
        r = self.client.post("/v1/projects", json={"tenant": "b", "name": "spoof"},
                             headers={"Authorization": "Bearer "+self.writer,
                                      "Idempotency-Key": "resource1"})
        self.assertEqual(r.status_code, 422)
        self.assertIn("x-request-id", r.headers)
