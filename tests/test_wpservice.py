"""服务器上的 WorkPal 同步服务端，和工作台经隧道调它（这里不起 ssh，直接连本机端口）。运行：python -m unittest discover tests"""
import os
import socket
import tempfile
import unittest
from pathlib import Path


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Service(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ES_DATA_DIR"] = self.tmp.name
        from backend.db import DB
        from backend.wpservice import Service as Svc
        self.db = DB(Path(self.tmp.name) / "data.db")
        self.svc = Svc(self.db)
        self.svc.wp.status = lambda: {"logged_in": True}  # 不连 WorkPal

    def tearDown(self):
        os.environ.pop("ES_DATA_DIR", None)
        self.db.conn.close()
        self.tmp.cleanup()

    def test_settings_only_sync_keys_and_since_set_once(self):
        st = self.svc.save_settings({"wp_enabled": True, "wp_engineers": "Lee Ryan", "headless": False, "wp_token": "x"})
        self.assertTrue(st["settings"]["wp_enabled"])
        s = self.db.settings()
        self.assertTrue(s["wp_since"])
        self.assertTrue(s["headless"])          # 不是同步设置，没改
        self.assertNotIn("wp_token", {r["key"] for r in self.db.q("SELECT key FROM settings")})
        since = s["wp_since"]
        self.svc.save_settings({"wp_enabled": True})
        self.assertEqual(self.db.settings()["wp_since"], since)

    def test_wp_tokens_from_workbench(self):
        with self.assertRaises(ValueError):
            self.svc.set_wp_tokens({"wp_token": "a"})
        self.assertEqual(self.svc.set_wp_tokens({"wp_token": "a", "wp_refresh_token": "b", "wp_token_expires": 1.0}),
                         {"logged_in": True})
        self.assertTrue(self.svc.state()["wp_logged_in"])

    def test_workbench_calls_service_through_tunnel_port(self):
        from backend.remote import Remote
        port = free_port()
        httpd = self.svc.serve(port)
        try:
            remote = Remote(lambda: {"wp_server": "user@server"})
            remote._tunnel = lambda: port  # 隧道换成直连
            self.assertTrue(remote.configured())
            self.assertEqual(remote.call("state")["links"], [])
            with self.assertRaises(RuntimeError):
                remote.call("run_now")  # 没启用同步
            with self.assertRaises(RuntimeError):
                remote.call("_secret")
            with self.assertRaises(RuntimeError):
                remote.call("shutdown")
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
