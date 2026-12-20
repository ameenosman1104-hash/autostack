"""A mocked OpenAI Responses API for AutoStack AI tests. No network and no paid calls.

The real `openai` SDK is used on a mocked HTTP transport, so tests check the exact request the SDK would send
(endpoint, arguments, no forbidden fields) and parse realistic Responses API payloads.
"""
import json

import openai

try:  # openai >= 3 ships its own HTTP client module
    import httpx2 as httpx
except ImportError:  # pragma: no cover - older SDKs use httpx
    import httpx


def _usage(inp, out, cached=0):
    return {"input_tokens": inp, "input_tokens_details": {"cached_tokens": cached},
            "output_tokens": out, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": inp + out}


def _response(output, usage, model="gpt-5.4-nano"):
    return {"id": "resp_mock", "object": "response", "created_at": 1766000000, "status": "completed", "model": model,
            "output": output, "usage": usage, "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
            "temperature": None, "top_p": None, "error": None, "incomplete_details": None, "instructions": None,
            "metadata": {}, "text": {"format": {"type": "text"}}}


def function_calls(calls, inp=900, out=60):
    output = [{"type": "function_call", "id": f"fc_{i}", "call_id": f"call_{i}", "name": name,
               "arguments": json.dumps(args), "status": "completed"} for i, (name, args) in enumerate(calls)]
    return _response(output, _usage(inp, out))


def structured_answer(payload, inp=2400, out=320, cached=0):
    output = [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
               "content": [{"type": "output_text", "text": json.dumps(payload), "annotations": []}]}]
    return _response(output, _usage(inp, out, cached))


class MockOpenAI:
    """Queue of responses; records every request body. Use .factory as llm.client_factory."""

    def __init__(self, responses=None, fail=False):
        self.responses = list(responses or [])
        self.requests = []
        self.fail = fail

    def handler(self, request):
        body = json.loads(request.content or b"{}")
        self.requests.append({"url": str(request.url), "body": body, "headers": dict(request.headers)})
        if self.fail:
            return httpx.Response(500, json={"error": {"message": "mock failure", "type": "server_error"}})
        if not self.responses:
            return httpx.Response(500, json={"error": {"message": "no mock response queued", "type": "server_error"}})
        return httpx.Response(200, json=self.responses.pop(0))

    def factory(self):
        return openai.OpenAI(api_key="sk-test-not-real", base_url="http://mock-openai.invalid/v1", max_retries=0,
                             http_client=httpx.Client(transport=httpx.MockTransport(self.handler)))
