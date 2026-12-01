import importlib.util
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

    def test_rejects_garbage(self):
        self.assertIsNone(sn.parse_json_object("no json here"))
        self.assertIsNone(sn.parse_json_object('{"type":"Fix"}'))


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
