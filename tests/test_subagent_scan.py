import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_monitor as am


class DisappearingSubagentTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.proj = self.root / "projects" / "synthetic"
        self.sid = "00000000-0000-4000-8000-000000000001"
        sub = self.proj / self.sid / "subagents"
        sub.mkdir(parents=True)
        self.main = self.proj / (self.sid + ".jsonl")
        self.main.write_text("", encoding="utf-8")
        self.stable = sub / "agent-stable.meta.json"
        self.stable.write_text('{"agentType": "worker"}', encoding="utf-8")
        (sub / "agent-stable.jsonl").write_text("", encoding="utf-8")
        self.vanished = sub / "agent-vanished.meta.json"
        self.vanished.write_text("{}", encoding="utf-8")
        os.utime(self.main, (1000, 1000))
        os.utime(self.stable, (2000, 2000))
        os.utime(sub / "agent-stable.jsonl", (2000, 2000))
        os.utime(self.vanished, (3000, 3000))
        caches = patch.multiple(
            am, CLAUDE_DIR=self.root, _list_cache={"t": 0.0, "data": []},
            _tails={}, _meta_cache={}, _title_cache={},
        )
        caches.start()
        self.addCleanup(caches.stop)

    def disappearing_stat(self):
        original = Path.stat
        vanished = self.vanished

        def stat(path, *args, **kwargs):
            if path == vanished:
                raise FileNotFoundError("synthetic file disappeared")
            return original(path, *args, **kwargs)

        return patch.object(Path, "stat", stat)

    def test_list_sessions_skips_vanished_subagent(self):
        with self.disappearing_stat():
            sessions = am.list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["subagents"], 1)
        self.assertEqual(sessions[0]["updated"], 2000)

    def test_build_session_skips_vanished_subagent(self):
        with self.disappearing_stat():
            data = am.build_session(self.proj, self.sid)
        self.assertEqual(data["session"]["updated"], 2000)
        self.assertEqual(len(data["subagents"]), 1)


if __name__ == "__main__":
    unittest.main()
