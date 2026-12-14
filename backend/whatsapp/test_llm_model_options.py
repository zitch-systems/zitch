"""Claude request options follow the configured model.

Newer Claude models think by default (which eats a short max_tokens) and some
reject forced tool choice outright. The intent call must keep working whichever
model an operator picks in the console.
"""
import sys
import types
from unittest import mock

from django.test import SimpleTestCase

from whatsapp import llm


def _cfg(model):
    return {"provider": "anthropic", "label": "Claude", "wire": "anthropic",
            "model": model, "api_key": "k", "base_url": "", "timeout": 8}


class _Block:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class AnthropicModelOptionsTests(SimpleTestCase):
    def _run(self, model):
        create = mock.Mock(return_value=_Block(content=[
            _Block(type="thinking", thinking=""),
            _Block(type="tool_use", name="check_balance", input={}),
        ]))
        client = mock.Mock()
        client.messages.create = create
        fake = types.SimpleNamespace(Anthropic=mock.Mock(return_value=client))
        with mock.patch.dict(sys.modules, {"anthropic": fake}):
            out = llm.call_tools("SYS", "what is my balance", [{"name": "check_balance"}], _cfg(model))
        return out, create.call_args.kwargs

    def test_sonnet_5_disables_thinking_and_keeps_forced_tool(self):
        out, kw = self._run("claude-sonnet-5")
        self.assertEqual(out, {"name": "check_balance", "input": {}})
        self.assertEqual(kw["thinking"], {"type": "disabled"})
        self.assertEqual(kw["tool_choice"], {"type": "any"})
        self.assertEqual(kw["max_tokens"], 512)
        self.assertEqual(kw["system"], "SYS")

    def test_models_without_forced_tool_use_auto_and_room_to_think(self):
        for model in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"):
            out, kw = self._run(model)
            self.assertEqual(out["name"], "check_balance")
            self.assertEqual(kw["tool_choice"], {"type": "auto"})
            self.assertNotIn("thinking", kw)
            self.assertGreaterEqual(kw["max_tokens"], 4096)
            self.assertEqual(kw["output_config"], {"effort": "low"})
            self.assertIn("exactly one of the provided tools", kw["system"])

    def test_older_models_send_the_same_request_as_before(self):
        for model in ("claude-haiku-4-5-20251001", "claude-sonnet-4-6"):
            _, kw = self._run(model)
            self.assertEqual(kw["tool_choice"], {"type": "any"})
            self.assertEqual(kw["max_tokens"], 512)
            self.assertNotIn("thinking", kw)
            self.assertNotIn("output_config", kw)
            self.assertEqual(kw["system"], "SYS")
