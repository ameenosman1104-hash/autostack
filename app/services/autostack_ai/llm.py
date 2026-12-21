"""The single place AutoStack AI talks to the AI provider (OpenAI Responses API).

The request shape was checked offline against the installed SDK (openai 3.19.2) with a mocked transport:
  responses.create(model, instructions, input, tools, tool_choice, parallel_tool_calls, max_output_tokens,
                   reasoning={"effort": "none"}, store=False, prompt_cache_key, safety_identifier)
  responses.parse(... text_format=<Pydantic model> ...)  -> text.format json_schema, strict
No temperature is sent (not supported with reasoning models such as gpt-6-luna). No automatic retries: a failed call is never repeated
behind the owner's back, so it can never be charged twice.
"""
import hashlib
import json
from typing import List

from pydantic import BaseModel, Field

from . import config

# Tests replace this with a factory returning an OpenAI client on a mocked transport.
client_factory = None


class Answer(BaseModel):
    answer: str = Field(description="2 to 5 sentences answering the owner, using only figures from the data")
    key_points: List[str] = Field(description="Up to 4 short points, each with a figure copied from the data")
    actions: List[str] = Field(description="Up to 4 specific steps the owner can take in AutoStack")
    missing_information: List[str] = Field(description="Data that is missing or estimated and limits the answer")
    product_codes: List[str] = Field(description="Product codes from the data that the answer refers to")


class Usage:
    def __init__(self):
        self.calls = 0
        self.input_tokens = 0
        self.cached_tokens = 0
        self.output_tokens = 0

    def add(self, response):
        self.calls += 1
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        self.input_tokens += int(getattr(usage, "input_tokens", 0) or 0)
        details = getattr(usage, "input_tokens_details", None)
        self.cached_tokens += int(getattr(details, "cached_tokens", 0) or 0) if details else 0
        self.output_tokens += int(getattr(usage, "output_tokens", 0) or 0)


def _client():
    if client_factory is not None:
        return client_factory()
    import openai
    return openai.OpenAI(api_key=config.api_key(), timeout=config.REQUEST_TIMEOUT_SECONDS, max_retries=0)


def safety_identifier(tenant_id):
    """A stable, non-reversible shop identifier for the provider's abuse monitoring (no name or id)."""
    return "as-" + hashlib.sha256(f"autostack-shop-{tenant_id}".encode()).hexdigest()[:24]


def _common(tenant_id, max_output_tokens):
    return {"model": config.model(), "max_output_tokens": max_output_tokens, "reasoning": {"effort": config.REASONING_EFFORT},
            "store": False, "prompt_cache_key": config.PROMPT_VERSION,
            "safety_identifier": safety_identifier(tenant_id)}


def plan(tenant_id, instructions, question, tools, usage):
    """Ask the model which tools it needs. Returns [(name, arguments_dict, call_id, raw_arguments)]."""
    response = _client().responses.create(
        instructions=instructions, input=[{"role": "user", "content": question}], tools=tools,
        tool_choice="auto", parallel_tool_calls=True, **_common(tenant_id, config.plan_output_tokens()))
    usage.add(response)
    calls = []
    for item in getattr(response, "output", None) or []:
        if getattr(item, "type", "") != "function_call":
            continue
        raw = getattr(item, "arguments", "") or "{}"
        try:
            args = json.loads(raw)
        except ValueError:
            continue
        calls.append((getattr(item, "name", ""), args, getattr(item, "call_id", ""), raw))
    return calls


def answer(tenant_id, instructions, input_items, usage):
    response = _client().responses.parse(
        instructions=instructions, input=input_items, text_format=Answer,
        **_common(tenant_id, config.max_output_tokens()))
    usage.add(response)
    parsed = getattr(response, "output_parsed", None)
    if parsed is None:
        raise RuntimeError("The AI returned no structured answer")
    return parsed
