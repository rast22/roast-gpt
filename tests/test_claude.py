import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import requests
import config
import main
from settings import Settings


def claude_settings(**overrides):
    values = {"TELEGRAM_TOKEN": "123:test", "TARGET_CHAT_ID": "-100123",
              "ROAST_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "test-key"}
    values.update(overrides)
    return Settings.from_env(values)


def response(status=200, body=None):
    return SimpleNamespace(status_code=status, ok=200 <= status < 400,
                           json=Mock(return_value=body or {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Ответ"}]}))


class ClaudeSettingsTests(unittest.TestCase):
    def test_claude_runs_without_openai_key(self):
        settings = claude_settings()
        self.assertEqual(settings.openai_token, "")
        self.assertEqual(settings.roast_model, config.CLAUDE_MODEL)
        self.assertEqual(settings.check_model, config.CLAUDE_CHECK_MODEL)
        self.assertNotIn("test-key", repr(settings))
        self.assertEqual(claude_settings(ROAST_MODEL="claude-opus-4-6", CHECK_MODEL="claude-haiku-4-5").roast_model, "claude-opus-4-6")

    def test_missing_key_and_wrong_provider_model_are_rejected(self):
        for overrides, error in [({"ANTHROPIC_API_KEY": ""}, "ANTHROPIC_API_KEY"),
                                 ({"ROAST_MODEL": "gpt-5.4"}, "ROAST_MODEL"),
                                 ({"CHECK_MODEL": "gpt-4o-mini"}, "CHECK_MODEL"),
                                 ({"ROAST_PROVIDER": "unknown"}, "ROAST_PROVIDER")]:
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, error):
                claude_settings(**overrides)


class ClaudeRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_messages_request_and_text_blocks(self):
        api_response = response(body={"stop_reason": "end_turn", "content": [{"type": "text", "text": "Привет"}, {"type": "text", "text": "!"}]})
        with patch.object(main.requests, "post", return_value=api_response) as post:
            result = await main.anthropic_request("system", "request", api_key="key", model="claude-sonnet-4-6")
        self.assertEqual(result, "Привет!")
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://api.anthropic.com/v1/messages")
        self.assertEqual(kwargs["headers"]["x-api-key"], "key")
        self.assertEqual(kwargs["headers"]["anthropic-version"], "2023-06-01")
        self.assertEqual(kwargs["json"], {"model": "claude-sonnet-4-6", "max_tokens": 1024, "system": "system", "messages": [{"role": "user", "content": "request"}]})

    async def test_haiku_55_disables_thinking_for_generation_and_scoring(self):
        for model in ("claude-haiku-5-5", "claude-haiku-5-5-20261007"):
            for max_tokens in (32, 1024):
                with self.subTest(model=model, max_tokens=max_tokens), patch.object(main.requests, "post", return_value=response()) as post:
                    result = await main.anthropic_request("system", "request", api_key="key", model=model, max_tokens=max_tokens)
                self.assertEqual(result, "Ответ")
                payload = post.call_args.kwargs["json"]
                self.assertEqual(payload["thinking"], {"type": "disabled"})
                self.assertEqual(payload["max_tokens"], max_tokens)
                self.assertNotIn("temperature", payload)

    async def test_retry_and_permanent_errors(self):
        for error in (response(429), response(529), requests.Timeout()):
            with self.subTest(error=type(error).__name__), patch.object(main.requests, "post", side_effect=[error, response()]) as post, patch.object(main.asyncio, "sleep", new=AsyncMock()) as sleep:
                self.assertEqual(await main.anthropic_request("s", "p", api_key="key", model="claude"), "Ответ")
                self.assertEqual(post.call_count, 2)
                sleep.assert_awaited_once()
        with patch.object(main.requests, "post", return_value=response(401)) as post, patch.object(main.asyncio, "sleep", new=AsyncMock()) as sleep:
            self.assertIsNone(await main.anthropic_request("s", "p", api_key="key", model="claude"))
            self.assertEqual(post.call_count, 1)
            sleep.assert_not_awaited()

    async def test_incomplete_empty_and_invalid_responses_are_not_sent(self):
        for body in ({"stop_reason": "max_tokens", "content": [{"type": "text", "text": "partial"}]},
                     {"stop_reason": "refusal", "content": [{"type": "text", "text": "refused"}]},
                     {"stop_reason": "end_turn", "content": []},
                     {"stop_reason": "end_turn", "content": None}):
            with self.subTest(body=body), patch.object(main.requests, "post", return_value=response(body=body)):
                self.assertIsNone(await main.anthropic_request("s", "p", api_key="key", model="claude"))

    async def test_generation_and_edit_use_claude(self):
        settings = claude_settings()
        prompt = config.generate_main_prompt("Alex", [], request="hello")
        with patch.object(main, "anthropic_request", new=AsyncMock(side_effect=["draft", "final"])) as request, patch.object(main, "openai_request", new=AsyncMock()) as openai_request:
            result = await main.generate_roast(prompt, settings, "Bot")
        self.assertEqual(result, "final")
        self.assertEqual(request.await_count, 2)
        self.assertEqual(request.call_args_list[0].args[0], config.SYSTEM_ROLE_MAIN)
        self.assertEqual(request.call_args_list[1].args[0], config.SYSTEM_ROLE_HUMANIZER)
        self.assertEqual(json.loads(request.call_args_list[1].args[1])["draft"], "draft")
        self.assertTrue(all(call.kwargs["model"] == config.CLAUDE_MODEL for call in request.call_args_list))
        openai_request.assert_not_awaited()

    async def test_failed_edit_preserves_draft_and_scoring_uses_claude(self):
        settings = claude_settings()
        prompt = config.generate_main_prompt("Alex", [], request="hello")
        with patch.object(main, "anthropic_request", new=AsyncMock(side_effect=["draft", None, "8"])) as request:
            self.assertEqual(await main.generate_roast(prompt, settings, "Bot"), "draft")
            self.assertEqual(await main.model_request(settings, "score", "text", model=settings.check_model, max_tokens=32), "8")
        self.assertEqual(request.call_args.kwargs["model"], config.CLAUDE_CHECK_MODEL)
        self.assertEqual(request.call_args.kwargs["max_tokens"], 32)
