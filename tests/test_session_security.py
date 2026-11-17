"""P3 会话加固回归：会话编号由服务端签发，客户端自造编号一律拒绝。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ["FINANCE_OFFLINE_DEMO"] = "true"

from finance_platform.database import build_database
from finance_platform.enterprise_database import EnterpriseRepository
from finance_platform.ingestion import ROOT


class SessionSecurityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "session.db"
        build_database(ROOT, cls.db, rebuild=True)
        cls.repo = EnterpriseRepository(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_01_server_issued_session_id(self):
        identity = self.repo.create_session("U-EMP-001")
        self.assertTrue(identity["session_id"].startswith("sess-"))
        self.assertGreaterEqual(len(identity["session_id"]), 36)
        self.assertEqual(identity["user_id"], "U-EMP-001")

    def test_02_client_forged_session_id_rejected(self):
        with self.assertRaises(PermissionError):
            self.repo.create_session("U-EMP-001", session_id="web-forged-1")

    def test_03_cannot_claim_other_users_session(self):
        mine = self.repo.create_session("U-EMP-002")["session_id"]
        with self.assertRaises(PermissionError):
            self.repo.create_session("U-EMP-003", session_id=mine)

    def test_04_resume_own_session(self):
        identity = self.repo.create_session("U-EMP-003")
        resumed = self.repo.create_session("U-EMP-003", session_id=identity["session_id"])
        self.assertEqual(resumed["session_id"], identity["session_id"])
        self.assertEqual(resumed["user_id"], "U-EMP-003")

    def test_05_deactivated_user_rejected(self):
        with self.assertRaises(PermissionError):
            self.repo.create_session("U-LEAVER")


if __name__ == "__main__":
    unittest.main()
