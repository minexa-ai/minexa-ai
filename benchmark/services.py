import hashlib
import json
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import tiktoken
from lxml import etree, html

import settings
from settings import PRICES

ITEMS_KEY = "items"
ENCODING = tiktoken.get_encoding("o200k_base")
FULL_PAGE_LABEL = "Full page HTML"
STRIPPED_PAGE_LABEL = "Stripped page HTML"
CONTAINER_LABEL = "Container HTML"
STRIPPED_CONTAINER_LABEL = "Stripped container HTML"
SCENARIO_LABELS = {
    "llm-only-full-html": FULL_PAGE_LABEL,
    "llm-only-stripped-html": STRIPPED_PAGE_LABEL,
    "llm-only-full-html-target-container": CONTAINER_LABEL,
    "llm-only-full-html-target-container-stripped-html": STRIPPED_CONTAINER_LABEL,
}


@dataclass(frozen=True)
class Case:
    id: str; variant: str; kind: str   # variant: test_1, test_2, ... (position in the site's test_urls)
    url: str; original_url: str; is_snapshot: bool
    test_type: str                   # test_urls[].type ("similar", ...)
    columns: tuple[str, ...]         # keys of expected/<site>.json: what is scored
    shapes: tuple[str, ...]          # value shape of each column ("string", "list of strings", ...), same order
    llm_keys: tuple[str, ...]        # trained keys (expected/<site>.json "trained_keys"): what every LLM is asked for
    llm_shapes: tuple[str, ...]
    container_xpath: str
    container_selector: str | None
    minexa_scraper_id: int
    expected: Any                    # list of records (list page) or one record (detail page); None = unscored
    unscored: bool
    minexa_build_s: float | None = None  # saved time to build the site's Minexa scraper (sites.json)


@dataclass
class Result:
    data: Any = None; error: str | None = None
    ms: float | None = 0.0                  # the group's start-to-finish time / its URLs (None = not measured)
    tokens_in: int | None = None; tokens_out: int | None = None; cached_tokens: int | None = None
    cost: float | None = None; cost_parts: dict | None = None; mode: str | None = None
    training_s: float | None = None; raw: Any = None
    container_depth: int | None = None; container_used: str | None = None
    replayed: bool = False
    minexa_elapsed_s: float | None = None   # Minexa meta.elapsed_time_seconds / URLs in the call
    credits: float = 0.0                    # Minexa credits for this URL: credits_per_url, not read from the response
    minexa_plan: str | None = None          # Minexa meta.plan of the account that ran the call (e.g. "business")
    ms_scored: float | None = None          # ms per URL of the scored calls (Minexa: top_500, while ms = timing call)
    ms_clean: float | None = None           # ms, only when the group had no failure and no retry
    cost_nocache: float | None = None       # LLM cost with every input token at the full price (a crawl sends a new
                                            # page each time, so the page itself is never a cache hit)
    solo_ms: float | None = None            # LLM services: this URL's own start-to-finish time, inside its group
    repaired_chunks: int = 0                # list answers whose rows came back as a JSON string (read from it)


# ---------------------------------------------------------------------------------------------------------------
# Answer store: every LLM / Minexa answer and every downloaded page is saved as one JSON file, so a rerun with
# --replay reads it back instead of calling the API again. Replayed answers keep their original time and token usage
# (cost is recomputed from usage, so price changes in settings.py apply).
# ---------------------------------------------------------------------------------------------------------------

class MissingAnswer(RuntimeError):
    pass


class AnswerStore:
    def __init__(self) -> None:
        self.mode = "live"            # live: always call and save | replay: reuse saved, call missing | offline: never call
        self.root: Path = settings.ANSWERS_DIR
        # Set by benchmark.py while one group runs: "fresh" = ignore saved answers, so its time is a real one |
        # "saved" = saved answers only, so a finished group is never partly called again | None = follow mode.
        self.group: str | None = None
        self.hits = 0
        self.saved = 0
        self._lock = threading.Lock()

    def configure(self, mode: str, root: Path | None = None) -> None:
        self.mode = mode
        if root is not None:
            self.root = root

    @staticmethod
    def _sha(*parts: Any) -> str:
        return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode("utf-8")).hexdigest()

    def path(self, case: Case, name: str, *key_parts: Any) -> Path:
        return self._path(self.root / case.id / case.variant, name, key_parts)

    def site_path(self, site_id: str, name: str, *key_parts: Any) -> Path:
        """For one call covering several URLs of a site (the Minexa batch)."""
        return self._path(self.root / site_id / "_all", name, key_parts)

    def _path(self, folder: Path, name: str, key_parts: tuple) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
        return folder / f"{safe}__{self._sha(*key_parts)[:12]}.json"

    def load(self, path: Path) -> dict | None:
        if self.group == "fresh" or self.mode == "live" or not path.exists():
            if self.mode == "offline" or self.group == "saved":
                raise MissingAnswer(f"no saved answer {path}")
            return None
        with self._lock:
            self.hits += 1
        return json.loads(path.read_text(encoding="utf-8"))

    def save(self, path: Path, record: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"saved_at": datetime.now().isoformat(timespec="seconds"), **record}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        tmp.replace(path)
        with self._lock:
            self.saved += 1


ANSWERS = AnswerStore()


# ---------------------------------------------------------------------------------------------------------------
# Token usage and cost
# ---------------------------------------------------------------------------------------------------------------

def _coalesce(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _as_mapping(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if hasattr(value, "to_json_dict"):
        return value.to_json_dict()
    if hasattr(value, "__dict__"):
        return {k: getattr(value, k) for k in dir(value) if not k.startswith("_")}
    return {}


def _get(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _int(mapping: dict[str, Any], *keys: str) -> int:
    return int(_coalesce(_get(mapping, *keys), 0) or 0)


def _openai_usage(response: Any) -> dict[str, Any]:
    usage = _as_mapping(getattr(response, "usage", None))
    cached = int(_coalesce(_get(_as_mapping(_get(usage, "input_tokens_details")), "cached_tokens"), 0) or 0)
    thinking = int(_coalesce(_get(_as_mapping(_get(usage, "output_tokens_details")), "reasoning_tokens"), 0) or 0)
    return {"provider": "openai", "uncached_input": max(0, _int(usage, "input_tokens") - cached),
            "cached_input": cached, "cache_write_5m": 0, "cache_write_1h": 0,
            "output": _int(usage, "output_tokens"), "thinking": thinking}


def _anthropic_usage(response: Any) -> dict[str, Any]:
    usage = _as_mapping(getattr(response, "usage", None))
    creation = _as_mapping(_get(usage, "cache_creation") or {})
    write_5m, write_1h = _int(creation, "ephemeral_5m_input_tokens"), _int(creation, "ephemeral_1h_input_tokens")
    if write_5m == 0 and write_1h == 0:
        write_5m = _int(usage, "cache_creation_input_tokens")
    return {"provider": "anthropic", "uncached_input": _int(usage, "input_tokens"),
            "cached_input": _int(usage, "cache_read_input_tokens"),
            "cache_write_5m": write_5m, "cache_write_1h": write_1h, "output": _int(usage, "output_tokens"), "thinking": 0}


def _google_usage(response: Any) -> dict[str, Any]:
    usage = _as_mapping(getattr(response, "usage_metadata", None))
    prompt = _int(usage, "prompt_token_count", "promptTokenCount")
    cached = _int(usage, "cached_content_token_count", "cachedContentTokenCount")
    return {"provider": "google", "uncached_input": max(0, prompt - cached), "cached_input": cached,
            "cache_write_5m": 0, "cache_write_1h": 0,
            "output": _int(usage, "candidates_token_count", "candidatesTokenCount"),
            "thinking": _int(usage, "thoughts_token_count", "thoughtsTokenCount")}


def llm_cost(prices: dict, usage: dict) -> dict:
    """Cost of ONE request. Long-context pricing (claude-haiku-5-5 above 100k input tokens) is decided per request,
    i.e. per chunk when a page is split, and then applies to that request's input, cache and output tokens."""
    input_price, output_price = prices["input"], prices["output"]
    cached_price = _coalesce(prices.get("cached_input"), input_price)
    write_5m_price = _coalesce(prices.get("cache_write_5m"), input_price)
    write_1h_price = _coalesce(prices.get("cache_write_1h"), input_price)
    write_tokens = usage["cache_write_5m"] + usage["cache_write_1h"]
    total_input = usage["uncached_input"] + usage["cached_input"] + write_tokens
    threshold = prices.get("long_context_threshold")
    long_context = (threshold is not None and total_input > threshold
                    and prices.get("long_context_input") is not None and prices.get("long_context_output") is not None)
    if long_context:
        scale = prices["long_context_input"] / input_price
        input_price, output_price = prices["long_context_input"], prices["long_context_output"]
        cached_price, write_5m_price, write_1h_price = cached_price * scale, write_5m_price * scale, write_1h_price * scale
    input_cost = usage["uncached_input"] / 1_000_000 * input_price
    cached_input_cost = usage["cached_input"] / 1_000_000 * cached_price
    cache_write_cost = (usage["cache_write_5m"] / 1_000_000 * write_5m_price
                        + usage["cache_write_1h"] / 1_000_000 * write_1h_price)
    billable_output = usage["output"] + usage["thinking"] if usage["provider"] == "google" else usage["output"]
    output_cost = billable_output / 1_000_000 * output_price
    return {"input_tokens": usage["uncached_input"], "cached_input_tokens": usage["cached_input"],
            "cache_write_tokens": write_tokens, "output_tokens": usage["output"], "thinking_tokens": usage["thinking"],
            "long_context_requests": int(long_context),
            "input_cost": input_cost, "cached_input_cost": cached_input_cost, "cache_write_cost": cache_write_cost,
            "output_cost": output_cost, "total_cost": input_cost + cached_input_cost + cache_write_cost + output_cost}


# ---------------------------------------------------------------------------------------------------------------
# Provider requests (one generic call for the three LLM providers)
# ---------------------------------------------------------------------------------------------------------------

_CLIENTS: dict[tuple[str, str], Any] = {}
_CLIENTS_LOCK = threading.Lock()


def _client(provider: str, api_key: str) -> Any:
    key = (provider, api_key)
    with _CLIENTS_LOCK:
        if key not in _CLIENTS:
            if provider == "openai":
                from openai import OpenAI
                _CLIENTS[key] = OpenAI(api_key=api_key, timeout=settings.TIMEOUT_S, max_retries=0)
            elif provider == "anthropic":
                import anthropic
                _CLIENTS[key] = anthropic.Anthropic(api_key=api_key, timeout=settings.TIMEOUT_S, max_retries=0)
            else:
                from google import genai
                _CLIENTS[key] = genai.Client(api_key=api_key)
        return _CLIENTS[key]


_ZERO_TEMPERATURE_PREFIXES = ("gpt-4.1", "gpt-4o", "gemini-2.5", "gemini-3-flash-preview", "gemini-3.1",
                              "gemini-3.5-flash")


# Reasoning models that accept temperature 0 only with reasoning switched off (tested: any other effort rejects
# temperature). Run them that way: deterministic, no reasoning tokens, much faster.
_NO_REASONING_TEMPERATURE_ZERO = ("gpt-6-luna",)


def _temperature_kwargs(model: str) -> dict[str, Any]:
    if model in _NO_REASONING_TEMPERATURE_ZERO:
        return {"temperature": 0, "reasoning": {"effort": "none"}}
    return {"temperature": 0} if model.startswith(_ZERO_TEMPERATURE_PREFIXES) else {}


def _request(provider: str, model: str, prompt: str, tool_schema: dict, api_key: str) -> Any:
    """No per-field schema exists any more, so OpenAI and Gemini run in plain JSON mode (the prompt states the
    shape) and Anthropic gets a loose tool schema (it has no JSON mode)."""
    if provider == "openai":
        return _client(provider, api_key).responses.create(
            model=model, input=[{"role": "user", "content": prompt}], text={"format": {"type": "json_object"}},
            max_output_tokens=settings.MAX_OUTPUT_TOKENS, **_temperature_kwargs(model))
    if provider == "anthropic":
        return _client(provider, api_key).messages.create(
            model=model, max_tokens=settings.MAX_OUTPUT_TOKENS, messages=[{"role": "user", "content": prompt}],
            tools=[{"name": "extraction", "description": "Return the requested JSON", "input_schema": tool_schema}],
            tool_choice={"type": "tool", "name": "extraction"}, **_temperature_kwargs(model))
    from google.genai import types
    config = types.GenerateContentConfig(
        **_temperature_kwargs(model), response_mime_type="application/json",
        http_options=types.HttpOptions(timeout=int(settings.TIMEOUT_S * 1000)))
    return _client(provider, api_key).models.generate_content(model=model, contents=prompt, config=config)


def _response_text(response: Any, provider: str) -> str:
    if provider == "openai":
        return getattr(response, "output_text", "") or ""
    if provider == "anthropic":
        for block in getattr(response, "content", []) or []:
            if getattr(block, "type", None) == "tool_use":
                return json.dumps(getattr(block, "input", None))
        return "".join(getattr(b, "text", "") or "" for b in getattr(response, "content", []) or [])
    return getattr(response, "text", None) or ""


def _parse_json(text: str) -> tuple[Any, str | None]:
    if not text.strip():
        return None, "empty model response"
    cleaned = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text)
    try:
        return json.loads(cleaned), None
    except json.JSONDecodeError:
        return None, "output is not valid JSON"


# ---------------------------------------------------------------------------------------------------------------
# Retries: the same rule for every service (Minexa and the LLMs)
# ---------------------------------------------------------------------------------------------------------------

RETRY_STATUS = frozenset({429, 502, 503, 504, 529})  # "cannot take the call now": wait and send it again
_FATAL_STATUS = frozenset({401, 402, 403, 404})      # key, billing or model problem: not a result of the model
_FATAL_TEXT = ("insufficient_quota", "credit balance is too low", "api key not valid")


class ServiceUnavailable(RuntimeError):
    """A call was refused on every try, or can't work at all (key, billing, unknown model). The benchmark stops
    instead of scoring it; the unfinished group runs again from its start with --replay."""


class MinexaUnavailable(ServiceUnavailable):
    """The same, for a Minexa call."""


_STOP = threading.Event()  # set when the benchmark must stop: calls that are waiting or not sent yet stop too
_RETRIES = 0
_RETRIES_LOCK = threading.Lock()


def retry_count() -> int:
    """Retries so far, all services (benchmark.py runs one group at a time, so a difference belongs to one group)."""
    return _RETRIES


def _wait_to_retry(seconds: float) -> None:
    global _RETRIES
    with _RETRIES_LOCK:
        _RETRIES += 1
    _STOP.wait(seconds)


def _api_status(exc: Exception) -> int | None:
    """The HTTP status of an SDK error (OpenAI and Anthropic: status_code, Google: code)."""
    return next((v for v in (getattr(exc, "status_code", None), getattr(exc, "code", None)) if isinstance(v, int)),
                None)


def _request_with_retries(provider: str, model: str, prompt: str, tool_schema: dict, api_key: str) -> Any:
    """_request, sent again after each RETRY_WAITS wait while the API refuses it (as for Minexa)."""
    waits = settings.RETRY_WAITS
    for attempt in range(1, len(waits) + 2):
        if _STOP.is_set():
            raise ServiceUnavailable("not sent: an earlier call stopped the benchmark")
        try:
            return _request(provider, model, prompt, tool_schema, api_key)
        except Exception as exc:
            status = _api_status(exc)
            if status in _FATAL_STATUS or any(t in str(exc).lower() for t in _FATAL_TEXT):
                _STOP.set()
                raise ServiceUnavailable(f"{model}: {type(exc).__name__} (HTTP {status}): check the key, billing and "
                                         "model") from exc
            if status not in RETRY_STATUS:
                raise
            if attempt > len(waits):
                _STOP.set()
                raise ServiceUnavailable(f"{model}: HTTP {status} on all {attempt} tries") from exc
            print(f"  {model}: HTTP {status} (try {attempt}), retrying in {waits[attempt - 1]:.0f}s", flush=True)
            _wait_to_retry(waits[attempt - 1])
    raise AssertionError("unreachable")


def llm_answer(provider: str, model: str, prompt: str, tool_schema: dict, api_key: str, *,
               case: Case, service: str, run: int, chunk: int, benchmark_call: bool = False) -> dict:
    """One LLM call, read from / written to the answer store. Returns the stored record.
    benchmark_call (benchmark.py): refused calls are retried, and an API error such as a timeout is saved as this
    call's answer, so --replay can't replace a failure and --offline gives the same result. Otherwise
    (generate_expected.py) an API error is raised and nothing is saved."""
    path = ANSWERS.path(case, f"{service}__{provider}__{model}__run{run}__chunk{chunk}",
                        provider, model, service, run, prompt)
    record = ANSWERS.load(path)
    if record is not None:
        record["replayed"] = True
        return record
    start = time.perf_counter()
    if benchmark_call:
        try:
            response = _request_with_retries(provider, model, prompt, tool_schema, api_key)
        except ServiceUnavailable:
            raise
        except Exception as exc:
            record = {"type": "llm", "site": case.id, "variant": case.variant, "service": service,
                      "provider": provider, "model": model, "run": run, "chunk": chunk,
                      "seconds": time.perf_counter() - start,
                      "usage": {"provider": provider, "uncached_input": 0, "cached_input": 0, "cache_write_5m": 0,
                                "cache_write_1h": 0, "output": 0, "thinking": 0},
                      "error": f"{type(exc).__name__}: {exc}"[:500], "answer": None, "raw_text": None,
                      "prompt_tokens_estimate": None, "prompt_head": prompt[:3000]}
            ANSWERS.save(path, record)
            record["replayed"] = False
            return record
    else:
        response = _request(provider, model, prompt, tool_schema, api_key)
    seconds = time.perf_counter() - start
    text = _response_text(response, provider)
    payload, error = _parse_json(text)
    usage = {"openai": _openai_usage, "anthropic": _anthropic_usage, "google": _google_usage}[provider](response)
    record = {"type": "llm", "site": case.id, "variant": case.variant, "service": service, "provider": provider,
              "model": model, "run": run, "chunk": chunk, "seconds": seconds, "usage": usage, "error": error,
              "answer": payload, "raw_text": text if error else None,
              # not counted in the benchmark: it would add to the group's measured time
              "prompt_tokens_estimate": None if benchmark_call else count_tokens(prompt),
              "prompt_head": prompt[:3000]}
    ANSWERS.save(path, record)
    record["replayed"] = False
    return record


# ---------------------------------------------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------------------------------------------

# One set of extraction rules for every LLM call: the llm-* services and generate_expected.py. They are the rules
# Minexa itself follows, so LLM output has the same shape as Minexa's and the two compare directly.
EXTRACTION_RULES = """## RULES
- Never infer, guess, complete or interpret missing information.
- Never rewrite text. Copy values exactly as written, character for character.
- Don't duplicate information under several keys unless the meaning differs.
- If the same label means different things in different contexts, use distinct keys.
- Be exhaustive. Extract every piece of visible text and every useful attribute value (links, image sources, dates, \
ids). Never skip data because it seems minor.
- Only extract attribute values and inner texts.
- Some attribute values are shortened aliases (e.g. "crop/photo/26213ed6b/26213ed6b8"). Extract them exactly as \
written, character for character. Never edit, shorten or complete them.
- Ignore site navigation, menus, help links, buttons, "expand/collapse" controls, map prompts and generic section \
descriptions.
- Never drop data to satisfy a format rule. If data is nested, flatten it into separate top-level keys instead of \
omitting it.

## NODES
- ONE VALUE = ONE TAG. Every string you output comes from exactly one text node (the text directly inside a tag, or \
loose text between child tags). Loose text next to child tags is still data: give it its own value, never drop it.
- Only exception: one sentence whose words are split across inline tags, at any nesting depth, gives one string with \
every word kept in order. Attributes on those inline tags never replace or remove words.
- Two tags that each hold a complete value are never a sentence.
- A value never crosses a block boundary. When a paragraph or list item closes and another opens, the text before and \
after are two separate values, always. Inside one block, words split by inline tags stay one value, kept exactly as \
written: never add any character to join texts, not even a space.
- Punctuation or whitespace that only sits between nodes is a separator, not data. Never include it in values.
- One label can map to several keys. If the value area under a label holds different kinds of data in separate nodes, \
give each its own key named after what it holds.
- Sub-headings inside a value area (a short node that introduces a list, often ending with ":") become their own \
top-level keys, and the items under them become a list of strings.
- Several value nodes under one label become a list of strings, never one joined string.
- Tables: each body row becomes one flat object, keys from the header cells, values from the matching cells. Never \
join cells.
- Records whose fields sit in separate nodes (e.g. role, name, organization) become a list of flat objects, one key \
per field.

## EXAMPLES
<div>Color</div><div><span>Red</span></div>
WRONG: "colors": "Color: Red"
RIGHT: "color": "Red"

<span>Red</span>, <span>Blue</span>, <span>Green</span>
WRONG: "colors": "Red, Blue, Green"
RIGHT: "colors": ["Red", "Blue", "Green"]

<div>Delivery</div><div><span>2 to 5 days</span><span> (<span>Express</span>, <span>Standard</span>)</span></div>
WRONG: "delivery": "2 to 5 days (Express, Standard)"
RIGHT: "delivery_time": "2 to 5 days", "delivery_options": ["Express", "Standard"]

<div>Details</div><div><p>Pros:</p><ul><li>Light</li><li>Cheap</li></ul><p>Cons:</p><ul><li>Fragile</li></ul></div>
WRONG: "details": "Pros: Light; Cheap; Cons: Fragile"
RIGHT: "pros": ["Light", "Cheap"], "cons": ["Fragile"]

<li><span>Manager</span>:<span>Jane Doe</span>,<span>Acme Inc</span></li>
WRONG: "staff": ["Manager: Jane Doe, Acme Inc"]
RIGHT: "staff": [{"role": "Manager", "name": "Jane Doe", "organization": "Acme Inc"}]

<tr><th>Item</th><th>Price</th><th>Stock</th></tr><tr><td>Lamp</td><td>$20</td><td>In stock</td></tr>
WRONG: "items": ["Lamp; $20; In stock"]
RIGHT: "items": [{"item": "Lamp", "price": "$20", "stock": "In stock"}]

<p>Ships <b><i>free</i></b> to <span><a title="worldwide">all countries</a></span> today</p>
WRONG: "shipping": "Ships free to today"
RIGHT: "shipping": "Ships free to all countries today"

<div>Summary</div><div><p>First part.</p><p>Second part.</p></div>
WRONG: "summary": "First part. Second part."
RIGHT: "summary": ["First part.", "Second part."]

## KEYS
- Lowercase a-z, 0-9 and underscores only. Never empty. Short (1 to 3 words) and descriptive of the meaning, not of \
the HTML elements. Consistent across related fields. Never numbered keys like date_1.

## VALUES
- Each value is exactly one of: a string "value"; a list of strings ["val1", "val2"]; or a list of flat objects \
[{"key": "value"}] whose values are strings. No other nesting.
- All values are strings. Never output numbers or booleans. Keep dates, numbers, punctuation and units exactly as \
written. No calculations, conversions or invented values.

## OUTPUT
- Only the raw JSON object, minified on a single line, parseable as is. No code fences, comments or extra text."""


def _keys_text(keys: dict[str, str]) -> str:
    return "\n".join(f"- {k}: {shape}" for k, shape in keys.items())


def extraction_prompt(kind: str, page_url: str, label: str, content: str, keys: dict[str, str] | None = None,
                      key_mode: str = "fixed") -> str:
    """keys: {key: value shape}. key_mode: "fixed" = return exactly these keys (benchmark runs); "extend" = reuse
    them and add a key only for data none of them covers (expected generation after the first test URL); with
    keys=None the model picks every key itself (expected generation, first test URL)."""
    if kind == "list":
        shape = ('Return {"items": [{...}, {...}]}: one flat object per item of the list, in page order, every item '
                 'with the same keys. If nothing meaningful can be extracted, return {"items": []}.')
    else:
        shape = "Return one JSON object. If nothing meaningful can be extracted, return {}."
    if not keys:
        key_rule = "Choose every key yourself, following the KEYS rules."
    elif key_mode == "extend":
        key_rule = ("These keys are already used for other pages of the same site. Reuse them, with the same value "
                    "shape, for every piece of data they cover; never rename them. Add a new key only for data that "
                    "none of them covers. Keys whose data is not on this page can be left out.\n" + _keys_text(keys))
    else:
        key_rule = ('Return exactly these keys, no others, with these value shapes. Use "" (string) or [] (list) when '
                    "the page has no value for a key.\n" + _keys_text(keys))
    return (f"Extract all the data from this {kind} page section.\n{shape}\n\n{EXTRACTION_RULES}\n\n"
            f"## KEYS TO USE\n{key_rule}\n\n## INPUT\n{label} from {page_url}:\n\n{content}")


def trained_keys_prompt(kind: str, pages: list[tuple[str, str]], label: str, known: dict[str, str] | None = None
                        ) -> str:
    """All trained pages of a site in one prompt (pages = [(url, html), ...]): return every unique key with its value
    shape. known: keys already found (when the pages had to be sent in several prompts)."""
    item = "item of the list" if kind == "list" else "page"
    sections = "\n\n".join(f"### Page {i}: {label} from {url}\n\n{content}"
                             for i, (url, content) in enumerate(pages, start=1))
    known_rule = ""
    if known:
        known_rule = ("\n\nThese keys were already found on other pages of the same site: keep every one of them in "
                      "your answer, unchanged, and add the keys these pages need on top.\n" + _keys_text(known))
    return (f"These {len(pages)} {kind} page section(s) come from the same site and share one layout. List every "
            f"unique key needed to extract all the data points of a {item}, following the rules below. The same "
            "data on different pages gets the same key. A data point that only some pages have still gets its key.\n"
            'Return {"keys": [{"key": "...", "shape": "...", "example": "..."}, ...]}, in page order. shape is one of '
            '"string", "list of strings" or "list of objects with keys <k1>, <k2>, ..."; example is one value copied '
            f"from a page (for objects, one object as JSON).{known_rule}\n\n{EXTRACTION_RULES}\n\n## INPUT\n\n{sections}")


def meaningful_keys_prompt(kind: str, site: str, keys: list[tuple[str, str, str]]) -> str:
    """Keys found on the trained pages, one sample value each (keys = [(key, shape, example), ...]): which of them
    are meaningful data for this site? No HTML: names and samples are enough to tell data from page furniture."""
    item = "item of the list" if kind == "list" else "page"
    lines = "\n".join(f"- {k} ({shape}): {json.dumps(example, ensure_ascii=False)[:300]}" for k, shape, example in keys)
    return (f"A scraper found these keys on {kind} pages of {site}, each with one sample value from a page. Keep only "
            f"the keys holding MEANINGFUL data: the information someone extracting data from {site} wants about a "
            f"{item} (for a product: name, price, specs...; for a study: title, conditions, design, dates, sponsor, "
            "eligibility...). Keep every key of real data, even a small one.\n"
            "Drop the keys whose value is not data about the record: text that is the same on every page whatever the "
            "record (section intros and explanations, help and instruction texts, disclaimers), UI and navigation "
            "text (buttons, tabs, \"Click to view the map\", \"Show more\"), labels on their own, counters of the "
            "page layout (\"This study has 1 location\"), ads and links to generic site pages.\n"
            "Never rename, merge or add a key: only choose among these.\n"
            'Return a JSON object: {"keep": ["key", ...], "dropped": [{"key": "...", "reason": "..."}, ...]}.\n\n'
            f"## KEYS\n{lines}")


MEANINGFUL_KEYS_SCHEMA = {"type": "object", "properties": {
    "keep": {"type": "array", "items": {"type": "string"}},
    "dropped": {"type": "array", "items": {"type": "object", "properties": {"key": {"type": "string"},
                                                                           "reason": {"type": "string"}}}}},
    "required": ["keep"]}


TRAINED_KEYS_SCHEMA = {"type": "object", "properties": {"keys": {"type": "array", "items": {
    "type": "object", "properties": {"key": {"type": "string"}, "shape": {"type": "string"},
                                     "example": {"type": "string"}}, "required": ["key", "shape"]}}},
    "required": ["keys"]}


def extraction_tool_schema(kind: str, columns: tuple[str, ...] = ()) -> dict:
    value = {"anyOf": [{"type": "string"},
                       {"type": "array", "items": {"anyOf": [{"type": "string"}, {"type": "object"}]}}]}
    record: dict[str, Any] = {"type": "object", "additionalProperties": True}
    if columns:
        record["properties"] = {c: value for c in columns}
    if kind == "detail":
        return record
    return {"type": "object", "properties": {ITEMS_KEY: {"type": "array", "items": record}}, "required": [ITEMS_KEY]}


# ---------------------------------------------------------------------------------------------------------------
# HTML: parsing, container lookup with walk-up, stripping, chunking
# ---------------------------------------------------------------------------------------------------------------

def parse_html(text: str) -> Any:
    return html.document_fromstring(text.encode("utf-8"), parser=html.HTMLParser(encoding="utf-8"))


def xpath_steps(xpath: str) -> list[str]:
    """Split an XPath on '/' outside predicates and quotes: '/a/b[@x="/y"]' -> ['', 'a', 'b[@x="/y"]']."""
    steps, current, depth, quote = [], [], 0, None
    for ch in xpath:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            current.append(ch)
        elif ch in "[(":
            depth += 1
            current.append(ch)
        elif ch in "])":
            depth -= 1
            current.append(ch)
        elif ch == "/" and depth == 0:
            steps.append("".join(current))
            current = []
        else:
            current.append(ch)
    steps.append("".join(current))
    return steps


def parent_xpath(xpath: str) -> str | None:
    steps = xpath_steps(xpath.rstrip("/"))
    if len(steps) <= 1:
        return None
    parent = "/".join(steps[:-1])
    return parent if parent.strip("/") else None


def _single_element(context: Any, expression: str) -> Any:
    try:
        matches = context.xpath(expression)
    except (etree.XPathError, ValueError, TypeError):
        return None
    elements = [m for m in matches if isinstance(m, etree._Element)] if isinstance(matches, list) else []
    return elements[0] if len(elements) == 1 and len(matches) == 1 else None


def find_container(tree: Any, xpath: str, selector: str | None = None) -> tuple[Any, str, int]:
    """Return (element, XPath actually used, depth). Tries the XPath, then the CSS selector, then walks the XPath up
    one step at a time (/a/b/c -> /a/b -> /a) until exactly one element matches. depth = steps walked up (0 = as is).
    Falls back to the document root."""
    candidate, depth = xpath, 0
    while candidate:
        element = _single_element(tree, candidate)
        if element is not None:
            return element, candidate, depth
        if depth == 0 and selector:
            try:
                css = tree.cssselect(selector)
            except Exception:
                css = []
            if len(css) == 1:
                return css[0], css[0].getroottree().getpath(css[0]), 0
        candidate = parent_xpath(candidate)
        depth += 1
    return tree, "/html", depth


def element_html(element: Any) -> str:
    return etree.tostring(element, encoding="unicode", method="html", with_tail=False)


# --- stripping: https://gist.github.com/minexa-ai/3533cf28fe1d2a1308360a48e7c87dc4 (unchanged) -----------------

_WS = re.compile(r"\s+")
_CODE_MARK = re.compile(r"[{}=]|\w\(|\|\||&&")
_OPENERS = re.compile(r"[{\[]")
_URL = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//|[/.?#])\S*$", re.I)
_DECODER = json.JSONDecoder()
_BLOB = re.compile(r"[A-Za-z0-9+/_-]{120,}={0,2}")
_SAFE_UNQUOTED = re.compile(r"^[^\s\"'=<>`]+$")
_AMP = re.compile(r"&(?=[#A-Za-z0-9])")
_DROP_TAGS = {"script", "style", "canvas", "param", "track", "noscript"}
_MIN_DUP = 200
_VOID: dict[str, bool] = {}


def _is_code(s):
    return len(s) > 40 and len(_CODE_MARK.findall(s)) / len(s) > 0.03


def _json_values(s):
    found, covered, pos = [], 0, 0
    while (m := _OPENERS.search(s, pos)):
        try:
            obj, end = _DECODER.raw_decode(s, m.start())
        except ValueError:
            pos = m.start() + 1
            continue
        if isinstance(obj, (dict, list)) and end - m.start() > 2:
            found.append(obj)
            covered += end - m.start()
        pos = end
    return found if found and covered >= 0.5 * len(s) else None


def _minified(vals):
    obj = vals[0] if len(vals) == 1 else vals
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")


def _strip_blobs(s):
    def rep(m):
        t = m.group(0)
        n = len(t)
        if sum(c.isupper() for c in t) / n > 0.15 and sum(c.isdigit() for c in t) / n > 0.04:
            return t[:16] + "..."
        return t
    return _BLOB.sub(rep, s)


def _clean_text(s):
    if s is None:
        return None
    if not s.strip():
        return None if "\n" in s else " "
    s = _strip_blobs(s)
    vals = _json_values(s.strip()) if _OPENERS.search(s) else None
    if vals:
        return _minified(vals)
    if _is_code(s):
        return None
    return _WS.sub(" ", s)


def _clean_attr(v):
    v = _WS.sub(" ", v).strip()
    if v[:5].lower() == "data:":
        return v.split(",", 1)[0].split(";", 1)[0]
    if _URL.match(v):
        return v
    v = _strip_blobs(v)
    vals = _json_values(v) if _OPENERS.search(v) else None
    if vals:
        return _minified(vals)
    if _is_code(v):
        return None
    return v


def _remove_keep_tail(node):
    parent = node.getparent()
    if node.tail:
        prev = node.getprevious()
        if prev is not None:
            prev.tail = (prev.tail or "") + node.tail
        else:
            parent.text = (parent.text or "") + node.tail
    parent.remove(node)


def _dedupe(root):
    elements = list(root.iter(etree.Element))
    sig, size, has_text = {}, {}, {}
    for el in reversed(elements):
        has_text[el] = (bool((el.text or "").strip())
                        or any(has_text[c] or (c.tail or "").strip() for c in el))
        kids = tuple((sig[c], c.tail or "") for c in el)
        attrs = tuple(el.attrib.items())
        sig[el] = hash((el.tag, attrs, el.text or "", kids))
        size[el] = (len(el.tag) + sum(len(k) + len(v) for k, v in attrs) + len(el.text or "")
                    + sum(size[c] + len(c.tail or "") for c in el))
    seen_trees, seen_text, seen_attr = set(), set(), set()

    def first(s, seen):
        if s is None or len(s) < _MIN_DUP:
            return True
        if s in seen:
            return False
        seen.add(s)
        return True

    stack = [root]
    while stack:
        el = stack.pop()
        p = el.getparent()
        if p is not None and size[el] >= _MIN_DUP and not has_text[el]:
            if sig[el] in seen_trees:
                if sum(c.tag == el.tag for c in p) > 1:
                    el.attrib.clear()
                    el.text = None
                    for c in list(el):
                        el.remove(c)
                else:
                    _remove_keep_tail(el)
                continue
            seen_trees.add(sig[el])
        if not first(el.text, seen_text):
            el.text = None
        if not first(el.tail, seen_text):
            el.tail = None
        for k, v in list(el.attrib.items()):
            if not first(v, seen_attr):
                del el.attrib[k]
        stack.extend(reversed(list(el)))


def _is_void(tag):
    if tag not in _VOID:
        try:
            el = html.fragment_fromstring(f"<{tag}>x</{tag}>", create_parent="div")[0]
            _VOID[tag] = el.text is None and len(el) == 0
        except Exception:
            _VOID[tag] = False
    return _VOID[tag]


def _serialize(el, out):
    out.append("<" + el.tag)
    for k, v in el.attrib.items():
        v = _AMP.sub("&amp;", v)
        if v == "" or v.lower() == k.lower():
            out.append(" " + k)
        elif _SAFE_UNQUOTED.match(v):
            out.append(f" {k}={v}")
        else:
            out.append(f' {k}="{v.replace(chr(34), "&quot;")}"')
    out.append(">")
    if el.text is None and len(el) == 0 and _is_void(el.tag):
        return
    if el.text:
        out.append(_AMP.sub("&amp;", el.text).replace("<", "&lt;"))
    for c in el:
        _serialize(c, out)
        if c.tail:
            out.append(_AMP.sub("&amp;", c.tail).replace("<", "&lt;"))
    out.append(f"</{el.tag}>")


def strip_html(raw: str) -> str:
    """compact_html() from the gist: generic, conservative HTML compaction for LLM input."""
    if not raw or not raw.strip():
        return ""
    try:
        root = html.document_fromstring(raw)
    except etree.ParserError:
        return ""
    for node in root.xpath("//comment() | //processing-instruction()"):
        if node.getparent() is not None:
            _remove_keep_tail(node)
    for el in list(root.iter(etree.Element)):
        tag = el.tag.split("}")[-1].lower()
        if tag in _DROP_TAGS and el.getparent() is not None:
            _remove_keep_tail(el)
    for el in root.iter(etree.Element):
        el.text = _clean_text(el.text)
        el.tail = _clean_text(el.tail)
        for k, v in list(el.attrib.items()):
            nv = _clean_attr(v)
            if nv is None:
                del el.attrib[k]
            else:
                el.set(k, nv)
    _dedupe(root)
    for el in reversed(list(root.iter(etree.Element))):
        p = el.getparent()
        if (p is not None and not el.attrib and len(el) == 0
                and not (el.text or "").strip() and not _is_void(el.tag)
                and sum(c.tag == el.tag for c in p) == 1):
            _remove_keep_tail(el)
    if len(root) == 0 and not (root.text or "").strip():
        return ""
    out: list[str] = []
    _serialize(root, out)
    return "".join(out)


# --- chunking ----------------------------------------------------------------------------------------------------

def count_tokens(text: str) -> int:
    return len(ENCODING.encode(text, disallowed_special=()))


def max_html_tokens(provider: str, model: str) -> int:
    return min(int(PRICES[provider][model]["max_input_tokens"] * settings.HTML_TOKEN_MARGIN[provider]),
               settings.MAX_CHUNK_TOKENS)


def _decodable_prefix(data: bytes) -> tuple[str, int] | None:
    for size in range(len(data), max(len(data) - 3, 0) - 1, -1):
        try:
            return data[:size].decode("utf-8"), size
        except UnicodeDecodeError:
            continue
    return None


def _token_slices(text: str, max_tokens: int) -> list[str]:
    ids = ENCODING.encode(text, disallowed_special=())
    slices, pending = [], b""
    start = 0
    while start < len(ids):
        emitted = False
        for take in range(min(max_tokens, len(ids) - start), 0, -1):
            data = pending + ENCODING.decode_bytes(ids[start:start + take])
            found = _decodable_prefix(data)
            if found is None:
                continue
            decoded, cut = found
            if decoded and count_tokens(decoded) <= max_tokens:
                slices.append(decoded)
                pending = data[cut:]
                start += take
                emitted = True
                break
        if not emitted:
            pending += ENCODING.decode_bytes(ids[start:start + 1])
            start += 1
    if pending:
        tail = pending.decode("utf-8", errors="replace")
        slices.extend(_token_slices(tail, max_tokens) if count_tokens(tail) > max_tokens else [tail])
    return slices


def split_html(html_text: str, max_tokens: int) -> list[str]:
    ids = ENCODING.encode(html_text, disallowed_special=())
    if len(ids) <= max_tokens:
        return [html_text]
    root = html.fromstring(html_text.encode("utf-8"), parser=html.HTMLParser(encoding="utf-8"))
    node = root.find("body") if root.tag == "html" else root
    if node is None:
        node = root
    leading_parts, levels = [], []
    while len([child for child in node if isinstance(child.tag, str)]) == 1:
        element_child = next(child for child in node if isinstance(child.tag, str))
        leading_parts.append(node.text or "")
        after_tails, before_element = [], True
        for child in node.iterchildren():
            if child is element_child:
                before_element = False
            elif not isinstance(child.tag, str) and child.tail and child.tail.strip():
                (leading_parts if before_element else after_tails).append(child.tail)
        levels.append((node.tail or "", after_tails))
        node = element_child
    leading_parts.append(node.text or "")
    levels.append((node.tail or "", []))
    trailing_bits: list[str] = []
    for index in range(len(levels) - 1, -1, -1):
        trailing_bits.append(levels[index][0])
        if index:
            trailing_bits.extend(levels[index - 1][1])
    leading, trailing = "".join(leading_parts), "".join(trailing_bits)
    chunks: list[str] = []
    current: list[str] = []
    current_tokens = 0

    def flush() -> None:
        nonlocal current, current_tokens
        if current:
            chunks.append("\n".join(current))
        current, current_tokens = [], 0

    parts: list[str] = []
    for child in node.iterchildren():
        if isinstance(child.tag, str):
            parts.append(etree.tostring(child, encoding="unicode", method="html", with_tail=True))
        elif child.tail and child.tail.strip():
            parts.append(child.tail)
    if parts:
        if leading.strip():
            parts[0] = leading + parts[0]
        if trailing.strip():
            parts[-1] = parts[-1] + trailing
    for element_html_part in parts:
        tokens = count_tokens(element_html_part) + 1
        if tokens > max_tokens:
            flush()
            chunks.extend(_token_slices(element_html_part, max_tokens))
            continue
        if current_tokens + tokens > max_tokens:
            flush()
        current.append(element_html_part)
        current_tokens += tokens
    flush()
    if not chunks and html_text.strip():
        return _token_slices(html_text, max_tokens)
    return chunks


# ---------------------------------------------------------------------------------------------------------------
# LLM extraction
# ---------------------------------------------------------------------------------------------------------------

def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _rows_from_string(text: str) -> list | None:
    """Rows a model returned as a JSON string instead of a list (Claude's non-strict tool call sometimes does, often
    with stray closing brackets after it): the JSON list at the start of the string, the rest ignored."""
    try:
        value, _ = json.JSONDecoder().raw_decode(text.strip())
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, list) else None


def _merge_chunks(case: Case, payloads: list[Any]) -> tuple[Any, int]:
    """Merged answer of the page's chunks, and how many chunks needed their rows read from a JSON string."""
    repaired = 0
    if case.kind == "list":
        items: list[Any] = []
        for payload in payloads:
            rows = payload.get(ITEMS_KEY) if isinstance(payload, dict) else payload
            if isinstance(rows, str):
                rows = _rows_from_string(rows)
                repaired += rows is not None
            items.extend(rows if isinstance(rows, list) else [])
        return {ITEMS_KEY: items}, repaired
    merged: dict[str, Any] = {}
    for payload in payloads:
        if isinstance(payload, dict) and isinstance(payload.get(ITEMS_KEY), list) and payload[ITEMS_KEY]:
            payload = payload[ITEMS_KEY][0]
        for key, value in (payload.items() if isinstance(payload, dict) else []):
            if key not in merged or (_empty(merged[key]) and not _empty(value)):
                merged[key] = value
    return merged, repaired


def _result_from_records(records: list[dict], provider: str, model: str, mode: str, data: Any,
                         error: str | None) -> Result:
    parts = [llm_cost(PRICES[provider][model], r["usage"]) for r in records]
    cost_parts = {key: sum(p[key] for p in parts) for key in parts[0]} if parts else None
    nocache = sum(llm_cost(PRICES[provider][model], {**r["usage"], "cached_input": 0,
                                                     "uncached_input": r["usage"]["uncached_input"]
                                                     + r["usage"]["cached_input"]})["total_cost"] for r in records)
    return Result(data=None if error else data, error=error, mode=mode,
                  ms=sum(r["seconds"] for r in records) * 1000,
                  tokens_in=sum(r["usage"]["uncached_input"] + r["usage"]["cached_input"]
                                + r["usage"]["cache_write_5m"] + r["usage"]["cache_write_1h"] for r in records),
                  tokens_out=sum(r["usage"]["output"] + r["usage"]["thinking"] for r in records),
                  cached_tokens=sum(r["usage"]["cached_input"] for r in records),
                  cost=cost_parts["total_cost"] if cost_parts else 0.0, cost_parts=cost_parts, cost_nocache=nocache,
                  replayed=bool(records) and all(r.get("replayed") for r in records))


def extract_with_llm(provider: str, model: str, case: Case, content: str, api_key: str, mode: str, run: int, *,
                     label: str) -> Result:
    """LLM extraction. Result.ms (the sum of the call times) is replaced by benchmark.py with the group's real time."""
    if not content:
        return Result(error="missing input", mode=mode, cost=0.0)
    budget = max_html_tokens(provider, model)
    chunks = split_html(content, budget)
    keys = dict(zip(case.llm_keys, case.llm_shapes))
    records, payloads, error = [], [], None

    def call(index: int, chunk: str) -> dict:
        return llm_answer(provider, model, extraction_prompt(case.kind, case.original_url, label, chunk, keys),
                          extraction_tool_schema(case.kind, case.llm_keys), api_key, case=case, service=mode,
                          run=run, chunk=index, benchmark_call=True)

    # chunks run CHUNK_WORKERS at a time; answers are merged in page order, stopping at the first failed chunk
    with ThreadPoolExecutor(max_workers=min(settings.CHUNK_WORKERS, len(chunks))) as pool:
        futures = [pool.submit(call, index, chunk) for index, chunk in enumerate(chunks)]
        for future in futures:
            try:
                record = future.result()
            except ServiceUnavailable:
                raise
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                break
            records.append(record)
            if record["error"]:
                error = record["error"]
                break
            payloads.append(record["answer"])
    data, repaired = _merge_chunks(case, payloads)
    result = _result_from_records(records, provider, model, mode, data, error)
    result.repaired_chunks = repaired
    return result


# ---------------------------------------------------------------------------------------------------------------
# Minexa and page download (both go through the answer store too)
# ---------------------------------------------------------------------------------------------------------------

_HTTP: httpx.Client | None = None


def _http() -> httpx.Client:
    global _HTTP
    if _HTTP is None:
        _HTTP = httpx.Client(timeout=settings.TIMEOUT_S, follow_redirects=True)
    return _HTTP


def download(case: Case) -> tuple[str, float, bool]:
    """Returns (html, ms, replayed)."""
    path = ANSWERS.path(case, "page", case.url)
    record = ANSWERS.load(path)
    if record is not None:
        return record["html"], record["ms"], True
    start = time.perf_counter()
    response = _http().get(case.url)
    response.raise_for_status()
    ms = (time.perf_counter() - start) * 1000
    ANSWERS.save(path, {"type": "page", "url": case.url, "ms": ms, "html": response.text})
    return response.text, ms, False


def fetch_page(case: Case, tag: str) -> tuple[str, float, bool]:
    """A fresh, timed download of the snapshot for ONE run of ONE service (tag = service + run), the same way every
    Minexa call fetches the page itself. Returns (html, ms, replayed). Only the time is stored per run; on replay
    the html comes from the shared saved page and the stored time of that run is reused."""
    path = ANSWERS.path(case, f"download__{tag}", case.url, tag)
    record = ANSWERS.load(path)
    if record is not None:
        if record.get("error"):
            raise RuntimeError(record["error"])
        page, _, _ = download(case)
        return page, record["ms"], True
    start = time.perf_counter()
    try:
        response = _http().get(case.url)
        response.raise_for_status()
    except httpx.HTTPError as exc:  # saved, so --replay and --offline give the same failure
        error = f"page download failed: {type(exc).__name__}"
        ANSWERS.save(path, {"type": "download", "url": case.url, "tag": tag,
                            "ms": (time.perf_counter() - start) * 1000, "error": error})
        raise RuntimeError(error) from exc
    ms = (time.perf_counter() - start) * 1000
    ANSWERS.save(path, {"type": "download", "url": case.url, "tag": tag, "ms": ms, "bytes": len(response.content)})
    return response.text, ms, False


def minexa_body(cases: list[Case], columns: list[str] | None = None) -> dict:
    """One batch with every test URL of a site; Minexa runs them PARALLEL_RUNS at a time ("threads"). columns: the
    columns to return (default "top_500": all of them)."""
    batch: dict[str, Any] = {"scraper_id": int(cases[0].minexa_scraper_id), "columns": columns or ["top_500"],
                             "urls": [c.original_url for c in cases]}
    if any(c.is_snapshot for c in cases):
        batch["file_urls"] = [c.url for c in cases]
    return {"batches": [batch], "threads": settings.PARALLEL_RUNS}


def _save_error_page(status: int, text: str) -> Path:
    folder = settings.ANSWERS_DIR / "_minexa_errors"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{datetime.now():%Y%m%d_%H%M%S_%f}_http{status}.html"
    path.write_text(text, encoding="utf-8")
    return path


def _page_text(text: str) -> str:
    """The readable text of an error page (no style/script/tags), for the console."""
    text = re.sub(r"<(style|script)\b[\s\S]*?</\1>", " ", text, flags=re.I)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()


def _minexa_post_once(cfg: dict, headers: dict, payload: dict, label: str) -> httpx.Response:
    """One POST /data/, sent again after each RETRY_WAITS wait while Minexa refuses it. Returns the response."""
    waits = settings.RETRY_WAITS
    for attempt in range(1, len(waits) + 2):
        if _STOP.is_set():
            raise MinexaUnavailable("not sent: an earlier call stopped the benchmark")
        start = time.perf_counter()
        response = _http().post(cfg["api_url"], headers=headers, json=payload)
        seconds = time.perf_counter() - start
        if response.status_code in _FATAL_STATUS:
            _STOP.set()
            raise MinexaUnavailable(f"{label}: HTTP {response.status_code}: check the key, plan and scraper access")
        if response.status_code not in RETRY_STATUS:
            if attempt > 1:
                print(f"  minexa {label}: answered on try {attempt} (HTTP {response.status_code})", flush=True)
            return response
        page = _save_error_page(response.status_code, response.text)
        if attempt > len(waits):
            _STOP.set()
            raise MinexaUnavailable(f"{label}: HTTP {response.status_code} on all {attempt} tries; "
                                    f"last error page: {page} ({_page_text(response.text)[:200]})")
        wait = waits[attempt - 1]
        print(f"  minexa {label}: HTTP {response.status_code} after {seconds:.2f}s (try {attempt}), "
              f"retrying in {wait:.0f}s; error page: {page.name}", flush=True)
        _wait_to_retry(wait)
    raise AssertionError("unreachable")


def _body_site(body: dict) -> str:
    urls = [u for b in body.get("batches") or [] for u in b.get("urls") or []]
    return f"scraper {(body.get('batches') or [{}])[0].get('scraper_id')}, {len(urls)} URLs"


def _minexa_post(body: dict, api_key: str) -> tuple[float, str | None, Any]:
    """POST /data/ and follow meta.next: Minexa pages its response (with "threads": 4, 4 URLs a page), so while the
    meta has a "next" token the same body is sent again with "next" added. Returns (seconds from start to finish,
    with the refused tries and the waits between them, error, payload with every page's "response" entries and
    meta.elapsed_time_seconds summed over the pages). A network error or timeout is returned as an error."""
    cfg = settings.PROVIDERS["minexa"]
    headers = {"api-key": api_key, "Content-Type": "application/json"}
    entries, elapsed, merged, token = [], 0.0, None, None
    start = time.perf_counter()
    while True:
        label = f"{_body_site(body)}" + (" (next page)" if token else "")
        try:
            response = _minexa_post_once(cfg, headers, {**body, "next": token} if token else body, label)
        except httpx.HTTPError as exc:
            return time.perf_counter() - start, f"{type(exc).__name__}: {exc}", None
        try:
            payload = response.json()
        except ValueError:
            payload = None
        seconds = time.perf_counter() - start
        if response.status_code >= 400:
            detail = ""
            if isinstance(payload, dict):
                detail = payload.get("message") or payload.get("error") or payload.get("detail") or ""
            return seconds, str(detail or f"HTTP {response.status_code}: {_page_text(response.text)[:200]}"), payload
        if not isinstance(payload, dict):
            return seconds, f"invalid JSON response: {response.text[:200]}", payload
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        entries += [b for b in payload.get("response") or [] if isinstance(b, dict)]
        if isinstance(meta.get("elapsed_time_seconds"), (int, float)):
            elapsed += meta["elapsed_time_seconds"]
        merged = {**payload, "response": entries, "meta": {**meta, "elapsed_time_seconds": round(elapsed, 3)}}
        token = meta.get("next")
        if not token:
            merged["meta"].pop("next", None)
            return seconds, None, merged


def _filled(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_filled(v) for v in value.values())
    if isinstance(value, list):
        return any(_filled(v) for v in value)
    return value is not None and str(value).strip() != ""


def minexa_rows(rows: list[dict]) -> list[dict]:
    """Minexa's rows as data. A row's "error" field is not data: "NO_COLUMNS_EXTRACTED" only says every column of
    that row is empty (e.g. an empty ad slot in the list). Such empty rows are dropped, not scored as bad rows, and the
    "error" field is removed from the others so it can never be paired with an expected column."""
    out = []
    for row in rows:
        data = {k: v for k, v in row.items() if k != "error"}
        if any(_filled(v) for v in data.values()):
            out.append(data)
    return out


def extract_with_minexa(cases: list[Case], api_key: str, run: int) -> list[Result]:
    """ONE POST /data/ for all test URLs of a site. Minexa returns all its columns ('top_500'); the column that best
    matches each expected key is chosen at scoring time (report.column_map). Returns one Result per case, in
    order: data = {"items": that URL's Minexa rows}, ms = call time / URL count, credits = credits_per_url
    (the maximum, not read from the response; priced per Minexa plan in the report; cost = LLM tokens only, so 0 here)."""
    cfg = settings.PROVIDERS["minexa"]
    body = minexa_body(cases)
    path = ANSWERS.site_path(cases[0].id, f"minexa-only__run{run}", body, run)
    record = ANSWERS.load(path)
    replayed = record is not None
    if record is None:
        seconds, error, payload = _minexa_post(body, api_key)
        record = {"type": "minexa", "site": cases[0].id, "variants": [c.variant for c in cases], "run": run,
                  "request": body, "seconds": seconds, "error": error, "answer": payload}
        ANSWERS.save(path, record)
    n = len(cases)
    ms = record["seconds"] * 1000 / n
    if record["error"]:
        return [Result(error=record["error"], cost=0.0, ms=ms, replayed=replayed) for _ in cases]
    payload = record["answer"] if isinstance(record["answer"], dict) else {}
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    elapsed = meta.get("elapsed_time_seconds")
    plan = meta.get("plan") if isinstance(meta.get("plan"), str) else None
    elapsed = float(elapsed) / n if isinstance(elapsed, (int, float)) else None
    entries = [b for b in payload.get("response") or [] if isinstance(b, dict)]
    by_url = {b.get("url"): b for b in entries}
    results = []
    for index, case in enumerate(cases):
        # Entries come back in request order; prefer that, since several test pages can share one original_url
        # (a by-URL lookup would hand them all the same entry). Fall back to the URL, then to the order alone.
        in_order = entries[index] if len(entries) == n else None
        if isinstance(in_order, dict) and in_order.get("url") == case.original_url:
            entry = in_order
        else:
            entry = by_url.get(case.original_url) or in_order
        rows = entry.get("results") if isinstance(entry, dict) else None
        if not isinstance(rows, list):
            results.append(Result(error="no results for this URL in the response", cost=0.0, ms=ms,
                                  replayed=replayed))
            continue
        raw_rows = [r for r in rows if isinstance(r, dict)]
        results.append(Result(data={ITEMS_KEY: minexa_rows(raw_rows)}, raw=raw_rows, cost=0.0, credits=cfg["credits_per_url"],
                              ms=ms, solo_ms=None, replayed=replayed, minexa_elapsed_s=elapsed, minexa_plan=plan))
    return results


def time_minexa_columns(cases: list[Case], api_key: str, run: int, columns: list[str]
                        ) -> tuple[float, float | None, str | None, bool, int]:
    """The timing call of minexa-only: the same POST /data/ as the run's top_500 call, but asking only for `columns`
    (the columns a client would actually request, i.e. the ones column matching paired with the expected keys).
    Fired 2-3 s (random) after the previous call. Its time is what ms per URL reports; the scored data stays the
    top_500 call's. The data this call returns is not saved or checked. Returns (call seconds, Minexa elapsed seconds, error, replayed, retries)."""
    cfg = settings.PROVIDERS["minexa"]
    body = minexa_body(cases, columns)
    path = ANSWERS.site_path(cases[0].id, f"minexa-only-timing__run{run}", body, run)
    record = ANSWERS.load(path)
    replayed = record is not None
    if record is None:
        time.sleep(random.uniform(2.0, 3.0))
        retries = retry_count()
        seconds, error, payload = _minexa_post(body, api_key)
        meta = payload.get("meta") if isinstance(payload, dict) and isinstance(payload.get("meta"), dict) else {}
        record = {"type": "minexa-timing", "site": cases[0].id, "variants": [c.variant for c in cases], "run": run,
                  "request": body, "seconds": seconds, "error": error, "retries": retry_count() - retries,
                  "elapsed_time_seconds": meta.get("elapsed_time_seconds")}
        ANSWERS.save(path, record)
    elapsed = record.get("elapsed_time_seconds")
    return (record["seconds"], float(elapsed) if isinstance(elapsed, (int, float)) else None, record["error"],
            replayed, record.get("retries", 0))
