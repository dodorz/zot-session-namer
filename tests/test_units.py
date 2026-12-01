import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("session_namer", ROOT / "session_namer.py")
sn = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sn)


class ConfigTest(unittest.TestCase):
    def test_defaults_are_valid(self):
        cfg = sn.load_config(str(ROOT))
        self.assertGreaterEqual(cfg["checkEveryTurns"], 1)
        self.assertIn("{topic}", cfg["nameFormat"])
        self.assertTrue(cfg["types"])


class TitleTest(unittest.TestCase):
    def setUp(self):
        sn.CFG = dict(sn.DEFAULTS)
        sn.STATE["entries"] = []

    def test_compose_uses_format(self):
        title = sn.compose_title(
            {"type": "fix", "topic": "zot auto naming", "progress": "done"}
        )
        self.assertEqual(title.count("｜"), 3)
        self.assertIn("｜Fix｜", title)
        self.assertTrue(title.endswith("｜zot auto naming｜done"))

    def test_compose_normalizes_fields(self):
        title = sn.compose_title(
            {"type": "nonsense", "topic": "a｜b\nc", "progress": "进行中"}
        )
        self.assertEqual(title.count("｜"), 3)
        self.assertIn("｜Feature｜", title)

    def test_manual_title_is_sanitized(self):
        title = sn.sanitize_manual("line one\nline two\x07")
        self.assertNotIn("\n", title)
        self.assertNotIn("\x07", title)
        self.assertLessEqual(len(sn.sanitize_manual("x" * 300)), 120)


class ParseTest(unittest.TestCase):
    def test_parses_plain_json(self):
        parts = sn.parse_json_object(
            '{"type":"Fix","topic":"token refresh","progress":"in progress"}'
        )
        self.assertEqual(parts["type"], "Fix")

    def test_parses_fenced_json_with_prose(self):
        parts = sn.parse_json_object(
            'Sure:\n```json\n{"type":"Design","topic":"schema","progress":"done"}\n```'
        )
        self.assertEqual(parts["type"], "Design")

    def test_shortens_verbose_fields(self):
        parts = sn.parse_json_object(
            '{"type":"Fix","topic":"a；b","progress":"进行中，下一步测试其它内容"}'
        )
        self.assertEqual(parts["topic"], "a")
        self.assertEqual(parts["progress"], "进行中")

    def test_keeps_dots_in_technical_topics(self):
        parts = sn.parse_json_object(
            '{"type":"Fix","topic":"brew.env 迁至 XDG","progress":"进行中。"}'
        )
        self.assertEqual(parts["topic"], "brew.env 迁至 XDG")
        self.assertEqual(parts["progress"], "进行中")

    def test_rejects_garbage(self):
        self.assertIsNone(sn.parse_json_object("no json here"))
        self.assertIsNone(sn.parse_json_object('{"type":"Fix"}'))


class TailTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp()
        os.close(fd)
        self.rec = json.dumps(
            {"type": "rename", "explicit": True, "title": "T", "source": "session-namer"},
            separators=(",", ":"),
        )

    def tearDown(self):
        os.unlink(self.path)

    def test_last_record_is(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('{"type":"meta","meta":{}}\n')
            f.write(self.rec + "\n")
        self.assertTrue(sn.last_record_is(self.path, "T"))
        self.assertFalse(sn.last_record_is(self.path, "other"))

    def test_repair_drops_corrupt_tail_only(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('{"type":"meta","meta":{}}\n')
            f.write(self.rec + "\n")
        with open(self.path, "a", encoding="utf-8") as f:
            f.write("GARBAGE")
        sn.repair_tail(self.path)
        lines = Path(self.path).read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[-1], self.rec)
        self.assertEqual(len(lines), 2)


class DeferTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp()
        os.close(fd)
        self.saved = (sn.CFG, dict(sn.STATE), os.environ.get("ZOT_SESSION_FILE"), sn.writer_is_open)
        sn.CFG = dict(sn.DEFAULTS)
        sn.CFG["notifyOnRename"] = False
        os.environ["ZOT_SESSION_FILE"] = self.path
        sn.writer_is_open = lambda path: True
        sn.STATE.update(
            {
                "session_id": "id1",
                "session_alias": "",
                "cwd": "/tmp",
                "user_turns": 0,
                "last_title": "",
                "pending_title": "",
            }
        )

    def tearDown(self):
        sn.CFG, state, env_path, sn.writer_is_open = self.saved
        sn.STATE.clear()
        sn.STATE.update(state)
        if env_path is None:
            os.environ.pop("ZOT_SESSION_FILE", None)
        else:
            os.environ["ZOT_SESSION_FILE"] = env_path
        os.unlink(self.path)

    def test_open_session_is_queued(self):
        ok, title = sn.apply_title("queued title")
        self.assertTrue(ok)
        self.assertEqual(title, "queued title")
        self.assertEqual(sn.STATE["pending_title"], "queued title")
        self.assertEqual(Path(self.path).read_text(encoding="utf-8"), "")

    def test_flush_writes_when_session_ends(self):
        sn.apply_title("queued title")
        self.assertTrue(sn.flush_pending("test"))
        self.assertTrue(sn.last_record_is(self.path, "queued title"))
        self.assertEqual(sn.STATE["pending_title"], "")


class HeuristicTest(unittest.TestCase):
    def setUp(self):
        sn.CFG = dict(sn.DEFAULTS)
        sn.STATE["entries"] = [{"kind": "user", "text": "帮我修复登录报错，一直失败"}]

    def test_uses_user_language(self):
        self.assertEqual(sn.session_language(), "Chinese")
        kind, topic, progress = sn.heuristic_parts(
            "OPENING USER REQUEST: 修复登录报错\nASSISTANT: ok"
        )
        self.assertEqual(kind, "Fix")
        self.assertIn("修复登录报错", topic)
        self.assertEqual(progress, "进行中")

    def test_english_session(self):
        sn.STATE["entries"] = [{"kind": "user", "text": "add a retry helper"}]
        self.assertEqual(sn.session_language(), "English")
        kind, _, progress = sn.heuristic_parts("OPENING USER REQUEST: add a retry helper")
        self.assertEqual(kind, "Feature")
        self.assertEqual(progress, "in progress")


if __name__ == "__main__":
    unittest.main()
