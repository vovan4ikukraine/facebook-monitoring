import base64
import json
import unittest
from unittest.mock import patch

from fbscan.model import _fallback_schema_instruction, _is_daily_quota_error, _openai_compatible, _retry_after_seconds


class _Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.body


class ProviderFallbackTests(unittest.TestCase):
    def test_evaluation_fallback_schema_is_explicit(self):
        instruction = _fallback_schema_instruction(1024)
        for field in (
            "worth_flip",
            "estimated_sell_price_gbp",
            "confidence",
            "estimated_distance_miles",
        ):
            self.assertIn(field, instruction)

    def test_verdict_fallback_schema_is_explicit(self):
        instruction = _fallback_schema_instruction(256)
        self.assertIn('"take": boolean', instruction)
        self.assertIn('"reason": string', instruction)

    def test_daily_quota_retry_delay_is_parsed(self):
        error = RuntimeError(
            "RESOURCE_EXHAUSTED: generate_content_free_tier_requests; please retry in 16h13m"
        )
        self.assertTrue(_is_daily_quota_error(error))
        self.assertEqual(_retry_after_seconds(error), 16 * 3600 + 13 * 60)

    def test_openai_compatible_provider_receives_image_and_returns_text(self):
        body = json.dumps({
            "choices": [{"message": {"content": '{"take": true, "reason": "ok"}'}}]
        }).encode()
        image = b"jpeg-test-bytes"
        with patch("fbscan.model.urllib.request.urlopen", return_value=_Response(body)) as urlopen:
            result = _openai_compatible(
                "Groq",
                "test-key",
                "https://example.invalid/chat/completions",
                "qwen/qwen3.8-27b",
                "evaluate this listing",
                [image],
                "Return JSON",
                256,
            )
        self.assertEqual(result, '{"take": true, "reason": "ok"}')
        request = urlopen.call_args.args[0]
        payload = json.loads(request.data.decode())
        image_url = payload["messages"][1]["content"][1]["image_url"]["url"]
        self.assertEqual(image_url, "data:image/jpeg;base64," + base64.b64encode(image).decode())


if __name__ == "__main__":
    unittest.main()
