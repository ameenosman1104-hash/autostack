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
from typing import List, Literal

from pydantic import BaseModel, Field, PrivateAttr, ValidationError
from pydantic_core import from_json

from . import config

# Tests replace this with a factory returning an OpenAI client on a mocked transport.
client_factory = None


class Point(BaseModel):
    kind: Literal["fact", "estimate", "recommendation"] = Field(description="fact: recorded; estimate: calculated "
                                                                "or likely; recommendation: what to do")
    text: str = Field(description="One or two short sentences")


class Section(BaseModel):
    heading: str
    points: List[Point]


class Answer(BaseModel):
    _cut_short: bool = PrivateAttr(default=False)
    answer: str = Field(description="Opening paragraph: the direct answer to the question")
    sections: List[Section] = Field(description="The structure the owner asked for; empty for a simple question")
    missing_information: List[str] = Field(description="At most 2 limits that change this advice, usually empty")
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

    def add_dict(self, usage):
        self.calls += 1
        self.input_tokens += int(usage.get("input_tokens") or 0)
        self.cached_tokens += int((usage.get("input_tokens_details") or {}).get("cached_tokens") or 0)
        self.output_tokens += int(usage.get("output_tokens") or 0)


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
    raw = _client().responses.with_raw_response.parse(
        instructions=instructions, input=input_items, text_format=Answer,
        **_common(tenant_id, config.max_output_tokens()))
    body = json.loads(raw.text)
    usage.add_dict(body.get("usage") or {})       # before parsing: an answer that cannot be read was still paid for
    try:
        parsed = raw.parse().output_parsed
    except ValidationError:
        parsed = _cut_short(body)
    if parsed is None:
        raise RuntimeError("The AI returned no structured answer")
    return parsed


def _cut_short(body):
    """The complete points of an answer that reached the output limit, or None."""
    text = next((c.get("text") for item in body.get("output") or [] for c in item.get("content") or [] if c.get("text")), "")
    if body.get("status") != "incomplete" or not text:
        return None
    data = from_json(text, allow_partial=True)
    sections = data.get("sections") or []
    if not sections or not data.get("answer"):
        return None
    if "missing_information" not in data and sections[-1].get("points"):
        sections[-1]["points"].pop()              # the point being written when the limit was reached
    sections = [x for x in sections if x.get("heading") and x.get("points")]
    parsed = Answer(answer=data["answer"], sections=sections, missing_information=[], product_codes=[])
    parsed._cut_short = True
    return parsed
