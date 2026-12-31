# backend/test_phase2_security.py
"""Security and reliability tests for Phase 2 bug fixes."""

import os
import sys
import unittest

from fastapi.testclient import TestClient

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND_DIR)

import main as backend_main


class Phase2SecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(backend_main.app)

    def test_auth_token_endpoint_removed(self):
        """Bug 1: GET /auth/token must not exist or leak a session token."""
        resp = self.client.get("/auth/token")
        self.assertIn(resp.status_code, (401, 404))
        self.assertNotIn("token", resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {})

        sessions_resp = self.client.get("/sessions")
        self.assertEqual(sessions_resp.status_code, 401)

    def test_open_project_folder_allows_valid_dir_and_blocks_roots_and_escapes(self):
        """Phase 0: Allow valid local project folders, block drive roots/home, and keep all access inside."""
        import shutil
        import tempfile

        headers = {"Authorization": f"Bearer {backend_main.STARTUP_SESSION_TOKEN}"}
        drive_root = os.path.splitdrive(os.path.abspath(backend_main.DEFAULT_WORKSPACE))[0] + os.sep
        home_dir = os.path.expanduser("~")

        for blocked in (drive_root, home_dir):
            self.assertEqual(self.client.get("/files/tree", params={"workspace_path": blocked}, headers=headers).status_code, 403)
            self.assertEqual(self.client.get("/files", params={"path": "README.md", "workspace_path": blocked}, headers=headers).status_code, 403)
            self.assertEqual(self.client.post("/sessions", json={"name": "x", "workspace_path": blocked}, headers=headers).status_code, 403)
            self.assertEqual(self.client.get("/preview/info", params={"workspace_path": blocked}, headers=headers).status_code, 403)

        tmp_project = tempfile.mkdtemp(prefix="p0_proj_")
        outside_file = tempfile.NamedTemporaryFile(delete=False, suffix=".txt")
        outside_file.write(b"secret outside")
        outside_file.close()
        try:
            inside_file = os.path.join(tmp_project, "app.py")
            with open(inside_file, "w", encoding="utf-8") as f:
                f.write("print('hello')\n")

            sess_resp = self.client.post("/sessions", json={"name": "Local Project", "workspace_path": tmp_project}, headers=headers)
            self.assertEqual(sess_resp.status_code, 200)
            self.assertEqual(os.path.realpath(sess_resp.json()["workspace_path"]), os.path.realpath(tmp_project))

            read_ok = self.client.get("/files", params={"path": "app.py", "workspace_path": tmp_project}, headers=headers)
            self.assertEqual(read_ok.status_code, 200)
            self.assertIn("hello", read_ok.json()["content"])

            escape_read = self.client.get("/files", params={"path": outside_file.name, "workspace_path": tmp_project}, headers=headers)
            self.assertEqual(escape_read.status_code, 400)

            escape_write = self.client.put("/files", json={"path": "../escaped.txt", "content": "nope", "workspace_path": tmp_project}, headers=headers)
            self.assertEqual(escape_write.status_code, 400)
        finally:
            shutil.rmtree(tmp_project, ignore_errors=True)
            if os.path.exists(outside_file.name):
                os.remove(outside_file.name)

    def test_login_leaves_files_untouched_and_clear_removed(self):
        """Phase 0: Login must never delete user files, and /workspace/clear must be removed."""
        import shutil
        import tempfile
        orig_ws = backend_main.DEFAULT_WORKSPACE
        tmp_ws = tempfile.mkdtemp(prefix="p0_ws_")
        tmp_proj = tempfile.mkdtemp(prefix="p0_proj_keep_")
        try:
            backend_main.DEFAULT_WORKSPACE = os.path.realpath(tmp_ws)
            keep_file = os.path.join(tmp_ws, "keep.txt")
            proj_file = os.path.join(tmp_proj, "important.py")
            with open(keep_file, "w", encoding="utf-8") as f:
                f.write("important")
            with open(proj_file, "w", encoding="utf-8") as f:
                f.write("x = 1\n")

            login_user = os.environ.get("AUTH_USERNAME", "admin")
            login_pass = os.environ.get("AUTH_PASSWORD", "local-studio-pass")
            login_resp = self.client.post("/auth/login", json={"username": login_user, "password": login_pass})
            self.assertEqual(login_resp.status_code, 200)
            self.assertTrue(os.path.exists(keep_file))
            self.assertTrue(os.path.exists(proj_file))

            headers = {"Authorization": f"Bearer {login_resp.json()['token']}"}
            clear_resp = self.client.post("/workspace/clear", params={"confirm": "true"}, headers=headers)
            self.assertEqual(clear_resp.status_code, 404)
            self.assertTrue(os.path.exists(keep_file))
            self.assertTrue(os.path.exists(proj_file))
        finally:
            backend_main.DEFAULT_WORKSPACE = orig_ws
            shutil.rmtree(tmp_ws, ignore_errors=True)
            shutil.rmtree(tmp_proj, ignore_errors=True)

    def test_env_auth_rejects_hardcoded_passwords(self):
        """Bug 4: Hardcoded legacy passwords must be rejected; .env credentials accepted."""
        bad_resp = self.client.post("/auth/login", json={"username": "admin", "password": "admin@123"})
        self.assertEqual(bad_resp.status_code, 401)
        u = os.environ.get("AUTH_USERNAME", "admin")
        p = os.environ.get("AUTH_PASSWORD", "local-studio-pass")
        good_resp = self.client.post("/auth/login", json={"username": u, "password": p})
        self.assertEqual(good_resp.status_code, 200)
        self.assertIn("token", good_resp.json())

    def test_preview_has_csp_sandbox_header(self):
        """Bug 5: Preview responses must include a CSP sandbox without allow-same-origin."""
        resp = self.client.get("/preview/")
        self.assertEqual(resp.status_code, 200)
        csp = resp.headers.get("content-security-policy", "")
        self.assertIn("sandbox", csp)
        self.assertNotIn("allow-same-origin", csp)

    def test_cors_allows_localhost_only(self):
        """Bug 6: CORS must allow localhost/127.0.0.1 only and reject private LAN IPs."""
        client = TestClient(backend_main.app)
        ok_preflight = client.options("/health", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"})
        self.assertEqual(ok_preflight.headers.get("access-control-allow-origin"), "http://localhost:5173")

        lan_preflight = client.options("/health", headers={"Origin": "http://192.168.1.50:5173", "Access-Control-Request-Method": "GET"})
        self.assertIsNone(lan_preflight.headers.get("access-control-allow-origin"))

    def test_auto_approve_writes_defaults_to_false(self):
        """auto_approve_writes must default to False in schema, DB, and API."""
        import tempfile
        import shutil
        from store import create_session, init_db
        tmp_ws = tempfile.mkdtemp(prefix="p2_aa_")
        try:
            db_p = os.path.join(tmp_ws, "test.db")
            init_db(db_p)
            s = create_session(name="Default Approval Check", workspace_path=tmp_ws, db_path=db_p)
            self.assertFalse(s["auto_approve_writes"])

            headers = {"Authorization": f"Bearer {backend_main.STARTUP_SESSION_TOKEN}"}
            resp = self.client.post("/sessions", json={"name": "API Default Check"}, headers=headers)
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.json()["auto_approve_writes"])
        finally:
            shutil.rmtree(tmp_ws, ignore_errors=True)

    def test_backups_scoped_by_workspace(self):
        """Undo backups must be scoped by workspace_path so undo cannot restore another project's file."""
        import tempfile
        import shutil
        from store import get_last_backup, init_db, save_file_backup
        tmp_dir = tempfile.mkdtemp(prefix="p2_bkp_")
        try:
            db_p = os.path.join(tmp_dir, "bkp.db")
            ws_a = os.path.join(tmp_dir, "ws_a")
            ws_b = os.path.join(tmp_dir, "ws_b")
            os.makedirs(ws_a)
            os.makedirs(ws_b)
            init_db(db_p)
            save_file_backup("app.py", "from A", "new A", db_path=db_p, workspace_path=ws_a)
            self.assertIsNotNone(get_last_backup("app.py", db_path=db_p, workspace_path=ws_a))
            self.assertIsNone(get_last_backup("app.py", db_path=db_p, workspace_path=ws_b))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_docker_sandbox_blocks_network_and_host(self):
        """Bug 7: tool_run_command must execute inside Docker with --network none."""
        import asyncio
        import shutil
        import tempfile
        from tools import tool_run_command
        tmp_ws = tempfile.mkdtemp(prefix="p2_dkr_")
        try:
            ok, out, _ = asyncio.run(
                tool_run_command(
                    tmp_ws,
                    'python -c "import socket; socket.create_connection((\'1.1.1.1\', 80), 2)"',
                )
            )
            self.assertFalse(ok)
        finally:
            shutil.rmtree(tmp_ws, ignore_errors=True)

    def test_posix_subprocess_uses_new_session(self):
        """Bug 8: On Linux/macOS, subprocesses must start in a new session so killpg cannot kill backend."""
        import asyncio
        import shutil
        import tempfile
        from unittest.mock import patch
        import tools

        tmp_ws = tempfile.mkdtemp(prefix="p2_posix_")
        captured_kwargs = {}

        class FakeStream:
            async def readline(self):
                return b""

        class FakeProc:
            pid = 99999
            returncode = 0
            stdout = FakeStream()
            stderr = FakeStream()
            async def wait(self):
                return 0

        async def fake_exec(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return FakeProc()

        try:
            with patch.object(tools.sys, "platform", "linux"), \
                 patch.object(tools.asyncio, "create_subprocess_exec", side_effect=fake_exec):
                ok, _, _ = asyncio.run(tools.tool_run_command(tmp_ws, "python -V"))
                self.assertTrue(ok)
                self.assertTrue(captured_kwargs.get("start_new_session"))
        finally:
            shutil.rmtree(tmp_ws, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
