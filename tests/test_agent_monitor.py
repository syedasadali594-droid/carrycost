import json
import runpy
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_monitor as am
import demo


class PriceFileTest(unittest.TestCase):
    def test_prices_come_from_beside_the_script(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "agent_monitor.py"
            shutil.copyfile(am.__file__, script)
            rates = {"input": 3, "output": 5, "cache_read": 0.25, "long_prompt": 100, "long_factor": 2}
            script.with_name("prices.json").write_text(json.dumps({"example": rates}), encoding="utf-8")

            # Run from outside the copied script's directory, as a launcher would.
            loaded = runpy.run_path(str(script))
            self.assertEqual(loaded["PRICES"], {"example": rates})
            cost = loaded["cost"]
            parts = {**am.empty_parts(), "input": 90, "cache_read": 10, "output": 5}
            self.assertAlmostEqual(cost("example", parts), (90 * 3 + 10 * 0.25 + 5 * 5) / 1e6)
            parts["input"] += 1
            self.assertAlmostEqual(cost("example", parts), 2 * (91 * 3 + 10 * 0.25 + 5 * 5) / 1e6)

    def test_bad_prices_identify_the_file_at_startup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prices.json"
            for text in (
                "{", "[]",
                '{"example": {"input": 1, "output": 2}}',
                '{"example": {"input": false, "output": 2, "cache_read": 0}}',
                '{"example": {"input": 1, "output": -2, "cache_read": 0}}',
                '{"example": {"input": 1, "output": 2, "cache_read": 0, "long_prompt": 100}}',
            ):
                with self.subTest(text=text):
                    path.write_text(text, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, r"prices\.json"):
                        am.load_prices(path)


class CostTest(unittest.TestCase):
    def parts(self, **kw):
        return {**am.empty_parts(), **kw}

    def test_input_and_output(self):
        got = am.cost("claude-sonnet-5-6", self.parts(input=1_000_000, output=1_000_000))
        self.assertAlmostEqual(got, 12.0)

    def test_long_prompt_factor(self):
        got = am.cost("claude-haiku-5-5", self.parts(input=200_000))
        self.assertAlmostEqual(got, 0.1)

    def test_unknown_model(self):
        self.assertIsNone(am.cost("some-other-model", self.parts(input=10)))


class TextTest(unittest.TestCase):
    def test_model_name(self):
        self.assertEqual(am.model_name("claude-opus-5-6[1m]"), "Opus 5.6")

    def test_system_reminders_are_dropped(self):
        self.assertEqual(am.prompt_text("<system-reminder>x</system-reminder>hello"), "hello")


class ExportTest(unittest.TestCase):
    def test_summary_omits_transcript_and_custom_names(self):
        agent = {"cost": 0.5, "cost_unknown": False, "tools": {"private/path": 2, "Read": 1},
                 "carried": [{"cost": 0.125, "detail": "private code"}, {"cost": 0.25}],
                 "last_prompt": "private prompt", "label": "private name"}
        sub = dict(agent, cost_unknown=True, tools={}, carried=[])
        self.assertEqual(am.export_summary([agent, sub]), {"agents": [
            {"agent": "main", "cost_usd": 0.5, "carry_cost_usd": 0.375, "tool_calls": 3},
            {"agent": "subagent 1", "cost_usd": None, "carry_cost_usd": 0, "tool_calls": 0},
        ]})

    def test_demo_export_matches_dashboard(self):
        root = Path(demo.write_demo())
        data = am.build_session(root / "projects" / "-home-dev-acme-shop", demo.SID)
        rows = data["summary"]["agents"]
        self.assertEqual(len(rows), 1 + len(data["subagents"]))
        self.assertAlmostEqual(sum(row["carry_cost_usd"] for row in rows), data["ledger"]["total"])


class LedgerTest(unittest.TestCase):
    def ledger_for_result(self, content):
        tool = {"type": "tool_use", "name": "Read", "id": "tool1"}
        result = {"type": "tool_result", "tool_use_id": "tool1", "content": content}
        model = "claude-sonnet-5-6"
        transcript = [
            {"type": "assistant", "message": {"id": "call", "model": model, "content": [tool]}},
            {"type": "user", "message": {"content": [result]}},
            {"type": "assistant", "message": {"id": "write", "model": model}},
            {"type": "assistant", "message": {"id": "read", "model": model}},
        ]
        records = [am.slim(row, "") for row in transcript]
        self.assertNotIn("fake-image-data", repr(records))
        agent = am.build_agent(records, "")
        return am.build_ledger([("main", "sonnet", agent)], "")

    def test_image_only_result_is_carried(self):
        image = {"type": "image", "source": {"type": "base64", "data": "fake-image-data"}}
        ledger = self.ledger_for_result([image])
        self.assertEqual(ledger["results"], 1)
        self.assertEqual(ledger["tokens"], 1296)
        self.assertEqual(ledger["items"][0]["requests"], 2)
        self.assertAlmostEqual(ledger["total"], 1296 * (2.5 + 0.1) / 1_000_000)

    def test_each_image_adds_to_the_unclipped_text_estimate(self):
        text = "abcd" * 100
        self.assertEqual(self.ledger_for_result(text)["tokens"], 100)
        content = [{"type": "image"}, {"type": "text", "text": text}, {"type": "image"}]
        self.assertEqual(self.ledger_for_result(content)["tokens"], 100 + 2 * 1296)

    def test_demo_session(self):
        root = Path(demo.write_demo())
        ledger = am.build_session(root / "projects" / "-home-dev-acme-shop", demo.SID)["ledger"]
        flagged = [(i["who"], i["detail"], f) for i in ledger["items"] for f in i["flags"] if f != "large"]
        self.assertIn(("main", "src/checkout/cart.py", "read again"), flagged)
        self.assertNotIn(("main", "src/checkout/pricing.py", "read again"), flagged)  # only a subagent read it before
        self.assertIn(("main", "pytest -q", "same error again"), flagged)
        self.assertGreater(ledger["total"], ledger["flagged"])

    def test_first_request_writes_then_reads(self):
        item = {"tokens": 1_000_000, "requests": 0, "cost": 0.0}
        am.carry([item], "claude-sonnet-5-6")
        am.carry([item], "claude-sonnet-5-6")
        self.assertAlmostEqual(item["cost"], 2.5 + 0.1)


if __name__ == "__main__":
    unittest.main()
