import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import jobs_auth, sync

TOKEN = "s3cret-token-value"
OK_RESULT = {"status": "success", "inserted_count": 0}


class JobsAuthTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(sync.jobs_router)
        self.client = TestClient(app)
        # Never pick up a developer's real .env during tests.
        p = mock.patch.object(jobs_auth, "_ENV_FILE", Path("/nonexistent/.env"))
        p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(sync, "run_sync", return_value=OK_RESULT)
        self.run_sync = p.start(); self.addCleanup(p.stop)

    def post(self, env, headers=None):
        with mock.patch.dict(os.environ, env, clear=True):
            return self.client.post("/jobs/simplefin-sync", headers=headers or {})

    def test_unset_token_fails_closed_503(self):
        r = self.post({}, {"X-Jobs-Token": TOKEN})
        self.assertEqual(r.status_code, 503)
        self.assertIn("JOBS_TOKEN is not configured", r.json()["detail"])
        self.run_sync.assert_not_called()

    def test_blank_token_treated_as_unset(self):
        r = self.post({"JOBS_TOKEN": "   "}, {"X-Jobs-Token": "   "})
        self.assertEqual(r.status_code, 503)
        self.run_sync.assert_not_called()

    def test_missing_header_401(self):
        r = self.post({"JOBS_TOKEN": TOKEN})
        self.assertEqual(r.status_code, 401)
        self.assertIn("X-Jobs-Token", r.json()["detail"])
        self.assertNotIn(TOKEN, r.text)
        self.run_sync.assert_not_called()

    def test_wrong_header_401(self):
        # Non-ASCII sent as raw bytes, as a real client could.
        for bad in ("wrong", TOKEN + "x", TOKEN[:-1], TOKEN.upper(), "", "tøken".encode("latin-1")):
            with self.subTest(bad=bad):
                r = self.post({"JOBS_TOKEN": TOKEN}, {"X-Jobs-Token": bad})
                self.assertEqual(r.status_code, 401)
        self.run_sync.assert_not_called()

    def test_correct_header_runs_job(self):
        r = self.post({"JOBS_TOKEN": TOKEN}, {"X-Jobs-Token": TOKEN})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), OK_RESULT)
        self.run_sync.assert_called_once()

    def test_token_read_from_env_file(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env_file = Path(tmp.name) / ".env"
        env_file.write_text(f"JOBS_TOKEN={TOKEN}\n")
        with mock.patch.object(jobs_auth, "_ENV_FILE", env_file):
            r = self.post({}, {"X-Jobs-Token": TOKEN})
        self.assertEqual(r.status_code, 200)

    def test_every_jobs_route_has_the_dependency(self):
        routes = [r for r in sync.jobs_router.routes if r.path.startswith("/jobs")]
        self.assertTrue(routes)
        for route in routes:
            deps = [d.call for d in route.dependant.dependencies]
            self.assertIn(jobs_auth.require_jobs_token, deps, route.path)

    def test_non_job_routes_unaffected(self):
        paths = {r.path for r in sync.router.routes}
        self.assertFalse(any(p.startswith("/jobs") for p in paths))


if __name__ == "__main__":
    unittest.main()
