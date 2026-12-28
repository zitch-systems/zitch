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
        self.assertEqual(kw["system"][0]["text"], "SYS")

    def test_models_without_forced_tool_use_auto_and_room_to_think(self):
        for model in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"):
            out, kw = self._run(model)
            self.assertEqual(out["name"], "check_balance")
            self.assertEqual(kw["tool_choice"], {"type": "auto"})
            self.assertNotIn("thinking", kw)
            self.assertGreaterEqual(kw["max_tokens"], 4096)
            self.assertEqual(kw["output_config"], {"effort": "low"})
            self.assertIn("exactly one of the provided tools", kw["system"][0]["text"])

    def test_older_models_send_the_same_request_as_before(self):
        for model in ("claude-haiku-4-5-20251001", "claude-sonnet-4-6"):
            _, kw = self._run(model)
            self.assertEqual(kw["tool_choice"], {"type": "any"})
            self.assertEqual(kw["max_tokens"], 512)
            self.assertNotIn("thinking", kw)
            self.assertNotIn("output_config", kw)
            self.assertEqual(kw["system"][0]["text"], "SYS")


class PromptCachingTests(SimpleTestCase):
    """The instructions and tools repeat on every call; they must be cached."""

    def _run(self, model, usage=None):
        resp = _Block(content=[_Block(type="tool_use", name="check_balance", input={})], usage=usage)
        create = mock.Mock(return_value=resp)
        client = mock.Mock()
        client.messages.create = create
        fake = types.SimpleNamespace(Anthropic=mock.Mock(return_value=client))
        with mock.patch.dict(sys.modules, {"anthropic": fake}):
            out = llm.call_tools("SYS", "hi", [{"name": "check_balance"}], _cfg(model))
        return out, create.call_args.kwargs

    def test_system_block_carries_a_cache_breakpoint_on_every_model(self):
        for model in ("claude-haiku-5-5", "claude-sonnet-5", "claude-sonnet-5-5",
                      "claude-haiku-4-5-20251001"):
            _, kw = self._run(model)
            self.assertEqual(len(kw["system"]), 1)
            self.assertEqual(kw["system"][0]["type"], "text")
            self.assertEqual(kw["system"][0]["cache_control"],
                             {"type": "ephemeral", "ttl": "1h"})
            # The customer's message stays outside the cached prefix.
            self.assertEqual(kw["messages"], [{"role": "user", "content": "hi"}])

    def _refusing(self, message, status=400):
        refusal = type("BadRequestError", (Exception,), {"status_code": status})(message)
        resp = _Block(content=[_Block(type="tool_use", name="check_balance", input={})], usage=None)
        create = mock.Mock(side_effect=[refusal, resp])
        client = mock.Mock()
        client.messages.create = create
        fake = types.SimpleNamespace(Anthropic=mock.Mock(return_value=client))
        llm._clients.clear()
        with mock.patch.dict(sys.modules, {"anthropic": fake}):
            out = llm.call_tools("SYS", "hi", [{"name": "check_balance"}], _cfg("claude-haiku-5-5"))
        return out, create.call_args_list

    def test_a_refused_cache_time_is_asked_again_without_it(self):
        out, calls = self._refusing("system.0.cache_control.ephemeral.ttl: not permitted")
        self.assertEqual(out["name"], "check_balance")
        self.assertEqual([c.kwargs["system"][0]["cache_control"] for c in calls],
                         [{"type": "ephemeral", "ttl": "1h"}, {"type": "ephemeral"}])

    def test_any_other_refusal_is_not_asked_again(self):
        for message, status in (("max_tokens is too small", 400), ("ttl", 529)):
            out, calls = self._refusing(message, status)
            self.assertIsNone(out)
            self.assertEqual(len(calls), 1)

    def test_haiku_5_5_disables_thinking_and_forces_the_tool(self):
        out, kw = self._run("claude-haiku-5-5")
        self.assertEqual(out["name"], "check_balance")
        self.assertEqual(kw["thinking"], {"type": "disabled"})
        self.assertEqual(kw["tool_choice"], {"type": "any"})
        self.assertEqual(kw["max_tokens"], 512)

    def test_usage_is_logged_as_numbers_only(self):
        usage = _Block(input_tokens=40, cache_read_input_tokens=4900,
                       cache_creation_input_tokens=0, output_tokens=60)
        with self.assertLogs("whatsapp", level="INFO") as cm:
            self._run("claude-haiku-5-5", usage=usage)
        line = next(m for m in cm.output if "llm_usage" in m)
        self.assertIn("cache_read=4900", line)
        self.assertIn("input=40", line)
        self.assertNotIn("hi", line.split("llm_usage", 1)[1].replace("claude-haiku", ""))

    def test_missing_usage_does_not_break_the_call(self):
        out, _ = self._run("claude-haiku-5-5", usage=None)
        self.assertEqual(out["name"], "check_balance")


class DefaultModelTests(SimpleTestCase):
    def test_claude_default_is_haiku_5_5(self):
        self.assertEqual(llm.PROVIDERS["anthropic"]["default_model"], "claude-haiku-5-5")
