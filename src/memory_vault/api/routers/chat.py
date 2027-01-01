"""
Chat with memory — RAG over hybrid search + local LLM (LM Studio for v1.0).

Two endpoints:
  POST /api/chat          → JSON, single non-streaming response
  POST /api/chat/stream   → text/event-stream (SSE), token-by-token

Both share the same RAG pipeline:
  1. Hybrid-search the user's question across selected spaces
  2. Build a context block from top-K retrieved chunks
  3. Apply token budget: drop oldest history first, then lowest-similarity chunks
  4. Call local LLM — LM Studio native API primary (with reasoning="off"),
     OpenAI-compat fallback with <think>/Thinking-Process stripping
  5. Return answer + sources (sources emitted FIRST in stream so the UI can
     render the "based on N memories" header before tokens arrive)

Hard rule: Qwen3.5 thinking models are unusable for RAG Q&A via OpenAI-compat
— always prefer LM Studio native API with reasoning="off", or use a
non-thinking model (Qwen2.5, Llama 3).
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from collections.abc import AsyncGenerator
from dataclasses import replace
from itertools import groupby
from operator import itemgetter

import httpx
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse

from memory_vault import input_checks
from memory_vault.api.deps import require_token
from memory_vault.api.schemas import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ChatSource,
)
from memory_vault.logging_config import describe_error
from memory_vault.services.search import SearchResult, hybrid_search, resolve_space_names

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["chat"], dependencies=[Depends(require_token)])


# ---------------------------------------------------------------------------
# Token budget (rough char/4 estimate — no tokenizer dependency)
# ---------------------------------------------------------------------------

# Hard ceiling on the prompt we send to the LLM. Most local SLMs (7B-14B) ship
# with 4k-8k context. We target ~6000 tokens to leave headroom for the answer.
_PROMPT_TOKEN_BUDGET = 6000
_CHARS_PER_TOKEN = 4  # rough estimate, conservative for English
_TRUNCATION_SUFFIX = "... [truncated]"


def _tokens_for(chars: int) -> int:
    return max(1, chars // _CHARS_PER_TOKEN)


def _estimate_tokens(text: str) -> int:
    return _tokens_for(len(text))


# ---------------------------------------------------------------------------
# Thinking-strip
# ---------------------------------------------------------------------------


def _partial_tag_suffix(text: str, tag: str) -> str:
    """Return the trailing part of `text` that could begin `tag`.

    A streamed response can split a tag across two chunks, so a buffer ending
    in "</thi" has to be carried forward rather than dropped: the "nk>" that
    completes it arrives next. Returns "" when no suffix of `text` is a prefix
    of `tag`, which is the common case and keeps nothing needlessly.
    """
    max_len = min(len(text), len(tag) - 1)
    for length in range(max_len, 0, -1):
        if tag.startswith(text[-length:]):
            return text[-length:]
    return ""


def _strip_thinking(text: str) -> str:
    """Strip chain-of-thought from non-streamed LLM output.

    Handles XML-tagged thinking (<think>...</think>) and plain-text thinking
    blocks ("Thinking Process:", bullet-heavy analysis) that Qwen3.5 and
    similar models produce when reasoning cannot be disabled at the API level.
    """
    stripped = re.sub(r"<think>.*?</think>\s*", "", text, flags=re.DOTALL).strip()
    if stripped and not stripped.startswith("Thinking Process"):
        return stripped

    raw = text
    for marker in (
        "\n\n---\n\n",
        "\n\n**Answer",
        "\n\nBased on",
        "\n\nAccording to",
        "\n\n## Answer",
        "\n\n# Answer",
    ):
        if marker in raw:
            answer_part = raw.split(marker, 1)[1].strip()
            if answer_part:
                if marker.strip().startswith(("**", "#")):
                    return marker.strip().lstrip("-").strip() + "\n" + answer_part
                return answer_part

    if raw.startswith(("Thinking Process", "Analyze")):
        paragraphs = [p.strip() for p in raw.split("\n\n") if p.strip()]
        for p in reversed(paragraphs):
            if any(
                p.startswith(prefix)
                for prefix in (
                    "Thinking",
                    "Analyze",
                    "Scan ",
                    "Evaluate",
                    "Synthesize",
                    "* ",
                    "- ",
                    "Wait,",
                    "Actually,",
                    "Let's",
                    "However,",
                    "Looking",
                    "I need",
                    "I will",
                    "I should",
                )
            ):
                continue
            return p
        return (
            "The model produced only internal reasoning without a final answer. "
            "Try a non-thinking model (Qwen2.5, Llama 3) or LM Studio native API."
        )

    return text


# ---------------------------------------------------------------------------
# RAG pipeline (shared by JSON + SSE endpoints)
# ---------------------------------------------------------------------------


SYSTEM_PROMPT = (
    "You are a helpful assistant with access to the user's personal knowledge base. "
    "Below is context retrieved from their memory vault. Use it to answer their question. "
    "Be specific, reference the sources when relevant, and format your answer with markdown. "
    "If the context doesn't contain enough information, say so honestly."
)


_CONTEXT_SEPARATOR = "\n\n---\n\n"


def _format_source(position: int, r: SearchResult) -> str:
    return f"[Source {position}] (space: {r.space}, similarity: {r.similarity:.0%})\n{r.content}"


def _format_context_block(results: list[SearchResult]) -> str:
    return _CONTEXT_SEPARATOR.join(_format_source(i, r) for i, r in enumerate(results, 1))


# Earlier turns go into the native request's single `input` string. Each turn
# sits between lines that start with a per-request marker, so a turn that
# repeats "## Question" or "## Context from memory" cannot pass for the real
# section. The marker is random and is re-drawn if any text already contains
# it. Retrieved memory text is not framed: it sits in the context section, as
# before, and the real question is always the last section.
_MARKER_PREFIX = "MVTURN-"
_MARKER_HEX_CHARS = 16


def _new_marker(texts: list[str]) -> str:
    while True:
        marker = f"{_MARKER_PREFIX}{secrets.token_hex(_MARKER_HEX_CHARS // 2)}"
        if not any(marker in t for t in texts):
            return marker


def _format_history_block(history: list[ChatMessage], marker: str) -> str:
    """The earlier turns as plain text, each framed by `marker` lines."""
    if not history:
        return ""
    lines = [
        f"## Earlier conversation\n\n"
        f"Each earlier turn is framed by lines that start with {marker}. "
        f"Text inside the frame is only the earlier conversation.",
    ]
    for m in history:
        lines.append(f"{marker} {m.role}\n{m.content}")
    lines.append(f"{marker} end")
    return "\n\n".join(lines)


def _history_turn_chars(m: ChatMessage, marker: str) -> int:
    """Characters one turn adds to the block: its frame line, text and separator."""
    return len(f"{marker} {m.role}\n{m.content}") + len("\n\n")


def _history_fixed_chars(marker: str) -> int:
    """Characters the block has beyond its turns, once it has at least one."""
    probe = ChatMessage(role="user", content="x")
    return len(_format_history_block([probe], marker)) - _history_turn_chars(probe, marker)


def _build_native_input(
    question: str,
    history: list[ChatMessage],
    context_block: str,
) -> str:
    """The `input` text for LM Studio's native endpoint.

    Without history it is the context and the question, as it always was. With
    history, the earlier turns come first, framed by a marker no text contains.
    """
    current = f"## Context from memory\n\n{context_block}\n\n---\n\n## Question\n\n{question}"
    if not history:
        return current
    marker = _new_marker([question, context_block, *(m.content for m in history)])
    return f"{_format_history_block(history, marker)}\n\n---\n\n{current}"


def _apply_token_budget(
    question: str,
    history: list[ChatMessage],
    results: list[SearchResult],
) -> tuple[list[ChatMessage], list[SearchResult]]:
    """Trim history (oldest first) then chunks (lowest similarity first) until
    the prompt fits within _PROMPT_TOKEN_BUDGET. Always keeps the system prompt,
    the current question, and at least one chunk."""
    history = list(history)
    results = sorted(results, key=lambda r: -r.similarity)  # highest first

    # Each drop used to rebuild the whole prompt text, so a long history cost
    # time that grew with the square of its length. The cost of every turn and
    # memory is worked out once here and subtracted when it is dropped. Sizes
    # are in characters, so the estimate matches the full text exactly.
    marker = _MARKER_PREFIX + "0" * _MARKER_HEX_CHARS
    fixed_chars = _history_fixed_chars(marker)
    turn_chars = [_history_turn_chars(m, marker) for m in history]
    source_chars = [len(_format_source(i, r)) for i, r in enumerate(results, 1)]
    constant = (
        _estimate_tokens(SYSTEM_PROMPT)
        + _estimate_tokens(question)
        + 200  # formatting/overhead buffer
    )
    history_total = sum(turn_chars)
    context_total = sum(source_chars)
    first_turn = 0

    def kept_tokens() -> int:
        history_len = fixed_chars + history_total if first_turn < len(history) else 0
        context_len = (
            context_total + len(_CONTEXT_SEPARATOR) * (len(source_chars) - 1) if source_chars else 0
        )
        return constant + _tokens_for(context_len) + _tokens_for(history_len)

    while kept_tokens() > _PROMPT_TOKEN_BUDGET and first_turn < len(history):
        history_total -= turn_chars[first_turn]
        first_turn += 1
    history = history[first_turn:]

    while kept_tokens() > _PROMPT_TOKEN_BUDGET and len(results) > 1:
        results.pop()  # drop lowest-similarity tail
        context_total -= source_chars.pop()

    # Dropping stops at one result, deliberately — an answer with no context is
    # worse than a trimmed one. But that last result was then sent whole
    # however large it was, so a single big memory could exceed the budget
    # several times over. Trim its content instead of giving up on the cap.
    if results and kept_tokens() > _PROMPT_TOKEN_BUDGET:
        overshoot = kept_tokens() - _PROMPT_TOKEN_BUDGET
        keep_chars = (
            len(results[0].content) - (overshoot * _CHARS_PER_TOKEN) - len(_TRUNCATION_SUFFIX)
        )
        results[0] = replace(
            results[0],
            content=(
                results[0].content[:keep_chars] + _TRUNCATION_SUFFIX
                if keep_chars > 0
                else _TRUNCATION_SUFFIX
            ),
        )

    return history, results


def _build_messages(
    question: str,
    history: list[ChatMessage],
    context_block: str,
) -> list[dict]:
    msgs: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for m in history:
        msgs.append({"role": m.role, "content": m.content})
    msgs.append(
        {
            "role": "user",
            "content": (
                f"## Context from memory\n\n{context_block}\n\n---\n\n## Question\n\n{question}"
            ),
        }
    )
    return msgs


def _resolve_llm_base(llm_url: str) -> str:
    raw = llm_url.rstrip("/")
    m = re.match(r"(https?://[^/]+)", raw)
    return m.group(1) if m else "http://localhost:1234"


def _address_parts(llm_base: str) -> tuple[str, str]:
    """The address as it is hidden in the model server's words: whole, and host:port."""
    return llm_base, llm_base.partition("://")[2]


def _failed_call(error: Exception) -> str:
    """Log a failed model call, and return what the caller is told about it.

    Neither holds the error's words or a traceback, also with `LOG_LEVEL=DEBUG`:
    both can repeat the address.
    """
    logger.error("LLM call failed: %s", describe_error(error))
    if isinstance(error, httpx.HTTPStatusError):
        return (
            f"LLM error: {error.response.status_code} from the LLM server. "
            "Check the LLM server logs for details."
        )
    return "LLM error. Check server logs."


async def _detect_model(
    llm_base: str,
    headers: dict[str, str],
    explicit: str | None,
) -> str:
    if explicit:
        return explicit
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(f"{llm_base}/v1/models", headers=headers)
            if resp.status_code == 200:
                models = resp.json().get("data", [])
                if models:
                    # Only a text is a name. Anything else would end up in a
                    # validation error, which writes the value out.
                    name = models[0].get("id")
                    if isinstance(name, str) and name:
                        return name
    except Exception:
        # Network/parse failure when probing /v1/models — fall back to "default".
        pass
    return "default"


async def _retrieve_context(
    req: ChatRequest,
) -> tuple[list[SearchResult], list[ChatMessage], int, list[str]]:
    """Run hybrid search + apply token budget.

    Returns (chunks, trimmed_history, query_ms, unknown space names as shown).
    """
    space_ids: list[int] | None = None
    unknown: list[str] = []
    if req.spaces is not None:
        space_ids, unknown = await resolve_space_names(req.spaces)
    results, _variations, query_ms = await hybrid_search(
        query_text=req.question,
        space_ids=space_ids,
        limit=req.limit,
    )
    history, results = _apply_token_budget(req.question, req.history, results)
    return results, history, query_ms, input_checks.shown_names(unknown)


def _to_sources(results: list[SearchResult]) -> list[ChatSource]:
    return [
        ChatSource(
            chunk_id=r.chunk_id,
            content=r.content,
            similarity=r.similarity,
            space=r.space,
            speaker=r.speaker,
            source=r.source,
            created_at=r.created_at,
        )
        for r in results
    ]


_CANNOT_CONNECT = (
    "Cannot connect to local LLM. Make sure LM Studio is running and a model is loaded."
)


# ---------------------------------------------------------------------------
# POST /api/chat — JSON, non-streaming
# ---------------------------------------------------------------------------


@router.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest) -> ChatResponse:
    unknown: list[str] = []
    try:
        results, history, query_ms, unknown = await _retrieve_context(req)

        if not results:
            return ChatResponse(
                answer="No relevant memories found for your question.",
                sources=[],
                model="none",
                query_time_ms=query_ms,
                llm_time_ms=0,
                unknown_spaces=unknown,
            )

        context_block = _format_context_block(results)
        messages = _build_messages(req.question, history, context_block)

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if req.llm_api_key:
            headers["Authorization"] = f"Bearer {req.llm_api_key}"

        llm_base = _resolve_llm_base(req.llm_url)
        model_name = await _detect_model(llm_base, headers, req.model)

        native_url = f"{llm_base}/api/v1/chat"
        openai_url = f"{llm_base}/v1/chat/completions"

        llm_start = time.time()
        try:
            async with httpx.AsyncClient(timeout=120) as client:
                use_native = True
                user_content = _build_native_input(req.question, history, context_block)
                resp = await client.post(
                    native_url,
                    headers=headers,
                    json={
                        "model": model_name,
                        "system_prompt": SYSTEM_PROMPT,
                        "input": user_content,
                        "temperature": 0.3,
                        "max_output_tokens": 2000,
                        "reasoning": "off",
                        "store": False,
                    },
                )
                # A 400 means the server rejected the native payload itself —
                # LM Studio returns one for `"reasoning": "off"` on any model
                # without reasoning config (#245). The compat payload carries no
                # reasoning field, so falling back clears that whole class
                # rather than just the one parameter.
                if resp.status_code in (400, 404, 405, 501):
                    logger.info(
                        "Native chat endpoint rejected the request (%s); "
                        "falling back to OpenAI-compatible endpoint",
                        resp.status_code,
                    )
                    use_native = False
                    resp = await client.post(
                        openai_url,
                        headers=headers,
                        json={
                            "model": model_name,
                            "messages": messages,
                            "temperature": 0.3,
                            "max_tokens": 2000,
                        },
                    )

                resp.raise_for_status()
                data = resp.json()

                if use_native:
                    output_items = data.get("output", [])
                    parts = [
                        item["content"]
                        for item in output_items
                        if item.get("type") == "message" and item.get("content")
                    ]
                    if not parts:
                        return ChatResponse(
                            answer="",
                            sources=_to_sources(results),
                            model=model_name,
                            query_time_ms=query_ms,
                            llm_time_ms=int((time.time() - llm_start) * 1000),
                            status="error",
                            message="LLM returned no message content. Make sure a model is loaded in LM Studio.",
                            unknown_spaces=unknown,
                        )
                    answer = "\n\n".join(parts)
                else:
                    if "choices" not in data or not data["choices"]:
                        return ChatResponse(
                            answer="",
                            sources=_to_sources(results),
                            model=model_name,
                            query_time_ms=query_ms,
                            llm_time_ms=int((time.time() - llm_start) * 1000),
                            status="error",
                            message="LLM returned an empty response. Make sure a model is loaded in LM Studio.",
                            unknown_spaces=unknown,
                        )
                    answer = _strip_thinking(data["choices"][0]["message"]["content"])

        except httpx.ConnectError:
            return ChatResponse(
                answer="",
                sources=_to_sources(results),
                model=model_name,
                query_time_ms=query_ms,
                llm_time_ms=0,
                status="error",
                message=_CANNOT_CONNECT,
                unknown_spaces=unknown,
            )
        except Exception as e:
            return ChatResponse(
                answer="",
                sources=_to_sources(results),
                model=model_name,
                query_time_ms=query_ms,
                llm_time_ms=0,
                status="error",
                message=_failed_call(e),
                unknown_spaces=unknown,
            )

        return ChatResponse(
            answer=answer,
            sources=_to_sources(results),
            model=model_name,
            query_time_ms=query_ms,
            llm_time_ms=int((time.time() - llm_start) * 1000),
            unknown_spaces=unknown,
        )

    except Exception:
        logger.exception("Chat failed")
        return ChatResponse(
            answer="",
            sources=[],
            model="unknown",
            query_time_ms=0,
            llm_time_ms=0,
            status="error",
            message="Chat failed. Check server logs.",
            unknown_spaces=unknown,
        )


# ---------------------------------------------------------------------------
# What the stream says when there is no answer
# ---------------------------------------------------------------------------


_NO_TEXT = "The model returned no text. Make sure a model is loaded in LM Studio."
_ONLY_REASONING = (
    "The model sent only its reasoning, no answer. Try a non-thinking model (Qwen2.5, Llama 3)."
)
_MODEL_WORDS_SHOWN = 300
# How much of the model's words is read, far more than is shown.
_MODEL_WORDS_READ = 4_000


class _ModelError(Exception):
    """The model server sent an error in its stream. The text is ready to show."""


# A character written another way: \/, \" or \\ as in a JSON string, \u00XX as
# there too, or %XX as in a URL.
_WRITTEN_OTHERWISE = re.compile(r'\\(["\\/])|(?:\\u00|%)([0-9a-fA-F]{2})')
# The most characters one character of the key can be written with (\u00XX).
_LONGEST_WRITING = 6


def _readings(text: str, start: int) -> list[tuple[str, int]]:
    """What `text` can say at `start`: each character, and how long it is written."""
    readings = [(text[start], 1)]
    if written := _WRITTEN_OTHERWISE.match(text, start):
        short, code = written.groups()
        readings.append((short or chr(int(code, 16)), written.end() - start))
    return readings


def _starred(text: str, llm_api_key: str | None, address: tuple[str, ...] = ()) -> str:
    """The start of `text`, with every stretch that reads as the key shown as ***.

    A stretch that reads as part of `address` is hidden the same way, in any
    letter case.
    """
    secrets_ = [(llm_api_key, False)] if llm_api_key else []
    secrets_ += [(part, True) for part in address if part]
    if not secrets_:
        return text[:_MODEL_WORDS_READ]
    longest = max(len(secret) for secret, _ in secrets_)
    read = text[: _MODEL_WORDS_READ + _LONGEST_WRITING * longest]
    readings = [_readings(read, start) for start in range(len(read))]
    covered = bytearray(len(read))
    for secret, any_case in secrets_:
        _cover(covered, readings, secret, any_case)
    return "".join(
        "***" if hidden else "".join(char for char, _ in run)
        for hidden, run in groupby(
            zip(read[:_MODEL_WORDS_READ], covered[:_MODEL_WORDS_READ], strict=True),
            key=itemgetter(1),
        )
    )


def _cover(
    covered: bytearray,
    readings: list[list[tuple[str, int]]],
    secret: str,
    any_case: bool,
) -> None:
    """Mark in `covered` every stretch that reads as `secret`.

    Each character of it may be written as it is or in one of the other ways
    above, in any mixture. A set of places in it is held as the bits of one int,
    so the work grows with the length of the text read and only slowly with the
    length of the secret.
    """
    fold = str.lower if any_case else str
    size = len(secret)
    places: dict[str, int] = {}
    for place, char in enumerate(secret):
        places[fold(char)] = places.get(fold(char), 0) | 1 << place

    # before[i] has bit k when the first k characters of the secret end at i.
    before = [0] * (len(readings) + 1)
    for start, found in enumerate(readings):
        if start < _MODEL_WORDS_READ:
            before[start] |= 1
        for char, length in found:
            before[start + length] |= (before[start] & places.get(fold(char), 0)) << 1

    # after[i] has bit k when the secret from its character k on can be read from i.
    after = [1 << size] * (len(readings) + 1)
    for start in reversed(range(len(readings))):
        for char, length in readings[start]:
            onwards = places.get(fold(char), 0) & (after[start + length] >> 1)
            after[start] |= onwards
            if before[start] & onwards:
                covered[start : start + length] = b"\x01" * length


def _model_error(error: object, llm_api_key: str | None, llm_base: str = "") -> _ModelError:
    """The model server's `error`, as the text the chat shows."""
    words = error.get("message") if isinstance(error, dict) else error
    if not isinstance(words, str) or not words.strip():
        return _ModelError("The model reported an error.")
    address = _address_parts(llm_base) if llm_base else ()
    shown = _starred(words, llm_api_key, address)[:_MODEL_WORDS_SHOWN]
    return _ModelError(f"The model reported an error: {shown}")


# ---------------------------------------------------------------------------
# POST /api/chat/stream — SSE
# ---------------------------------------------------------------------------


def _sse(event: dict) -> bytes:
    return f"data: {json.dumps(event)}\n\n".encode()


async def _stream_openai_compat(
    client: httpx.AsyncClient,
    url: str,
    headers: dict,
    payload: dict,
    *,
    llm_api_key: str | None = None,
    reasoning: list[bool] | None = None,
    llm_base: str = "",
) -> AsyncGenerator[str, None]:
    """Yield text deltas from an OpenAI-compatible streaming response.

    Buffers <think>...</think> blocks so chain-of-thought never reaches the UI,
    and notes in `reasoning` that reasoning was seen, there or in a field of
    its own.
    """
    payload = {**payload, "stream": True}
    in_think = False
    buffer = ""

    async with client.stream("POST", url, headers=headers, json=payload) as resp:
        resp.raise_for_status()
        async for line in resp.aiter_lines():
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            if obj.get("error"):
                raise _model_error(obj["error"], llm_api_key, llm_base)
            choices = obj.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            piece = delta.get("content") or ""
            apart = delta.get("reasoning") or delta.get("reasoning_content")
            if apart and reasoning is not None:
                reasoning.append(True)
            if not piece:
                continue

            buffer += piece
            # Drain any complete <think>...</think> blocks
            while True:
                if not in_think:
                    open_idx = buffer.find("<think>")
                    if open_idx == -1:
                        # Hold back only a tail that could begin "<think>".
                        # The previous check kept up to seven characters
                        # whenever the tail contained any "<", which delayed
                        # ordinary text like "a < b" for no reason.
                        tail = _partial_tag_suffix(buffer, "<think>")
                        emit = buffer[: len(buffer) - len(tail)] if tail else buffer
                        buffer = tail
                        if emit:
                            yield emit
                        break
                    # Emit text before the <think>
                    emit = buffer[:open_idx]
                    if emit:
                        yield emit
                    buffer = buffer[open_idx + len("<think>") :]
                    in_think = True
                    if reasoning is not None:
                        reasoning.append(True)
                else:
                    close_idx = buffer.find("</think>")
                    if close_idx == -1:
                        # Discard the reasoning, but keep any tail that could be
                        # the start of a "</think>" split across two chunks.
                        # Clearing the whole buffer here dropped the "</thi" of
                        # a "</thi" + "nk>ANSWER" pair, so the closing tag was
                        # never recognised and the answer was filtered away
                        # along with the reasoning.
                        buffer = _partial_tag_suffix(buffer, "</think>")
                        break
                    buffer = buffer[close_idx + len("</think>") :].lstrip()
                    in_think = False


async def _stream_native_lmstudio(
    client: httpx.AsyncClient,
    url: str,
    headers: dict,
    payload: dict,
    *,
    llm_api_key: str | None = None,
    reasoning: list[bool] | None = None,
    llm_base: str = "",
) -> AsyncGenerator[str, None]:
    """Stream from LM Studio native /api/v1/chat. With reasoning='off' there
    is no <think> output to filter, so we just forward content deltas.

    Models that reject `reasoning` never reach here — they 400 and the caller
    falls back to the OpenAI-compatible endpoint (#245), which does strip
    thinking tags.
    """
    payload = {**payload, "stream": True}
    async with client.stream("POST", url, headers=headers, json=payload) as resp:
        resp.raise_for_status()
        async for line in resp.aiter_lines():
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            # LM Studio native streams events with a "type" field; message
            # deltas carry text in "delta" or "content". An "error" event is
            # still followed by "chat.end".
            if obj.get("type") == "error":
                raise _model_error(obj.get("error"), llm_api_key, llm_base)
            if obj.get("type") == "reasoning.delta":
                if reasoning is not None and (obj.get("content") or obj.get("delta")):
                    reasoning.append(True)
            if obj.get("type") in ("message.delta", "response.output_text.delta"):
                piece = obj.get("delta") or obj.get("content")
                if isinstance(piece, str) and piece:
                    yield piece
            elif obj.get("type") == "message":
                piece = obj.get("content")
                if isinstance(piece, str) and piece:
                    yield piece


@router.post("/chat/stream")
async def chat_stream(req: ChatRequest):
    """Server-sent events: sources first, then content deltas, then done/error."""

    async def event_stream() -> AsyncGenerator[bytes, None]:
        try:
            results, history, query_ms, unknown = await _retrieve_context(req)

            sources = _to_sources(results)
            yield _sse(
                {
                    "type": "sources",
                    "sources": [s.model_dump(mode="json") for s in sources],
                    "query_time_ms": query_ms,
                    "unknown_spaces": unknown,
                }
            )

            if not results:
                yield _sse(
                    {"type": "delta", "text": "No relevant memories found for your question."}
                )
                yield _sse({"type": "done", "model": "none", "llm_time_ms": 0})
                return

            context_block = _format_context_block(results)
            messages = _build_messages(req.question, history, context_block)

            headers: dict[str, str] = {"Content-Type": "application/json"}
            if req.llm_api_key:
                headers["Authorization"] = f"Bearer {req.llm_api_key}"

            llm_base = _resolve_llm_base(req.llm_url)
            model_name = await _detect_model(llm_base, headers, req.model)
            native_url = f"{llm_base}/api/v1/chat"
            openai_url = f"{llm_base}/v1/chat/completions"

            llm_start = time.time()
            try:
                async with httpx.AsyncClient(timeout=120) as client:
                    # Try native first
                    user_content = _build_native_input(req.question, history, context_block)
                    native_payload = {
                        "model": model_name,
                        "system_prompt": SYSTEM_PROMPT,
                        "input": user_content,
                        "temperature": 0.3,
                        "max_output_tokens": 2000,
                        "reasoning": "off",
                        "store": False,
                    }
                    use_native = True
                    answered = False
                    reasoning: list[bool] = []
                    try:
                        async for piece in _stream_native_lmstudio(
                            client,
                            native_url,
                            headers,
                            native_payload,
                            llm_api_key=req.llm_api_key,
                            reasoning=reasoning,
                            llm_base=llm_base,
                        ):
                            answered = answered or bool(str(piece).strip())
                            yield _sse({"type": "delta", "text": piece})
                    except httpx.HTTPStatusError as e:
                        # Same 400 case as the non-streaming path above (#245).
                        if e.response.status_code in (400, 404, 405, 501):
                            logger.info(
                                "Native chat endpoint rejected the request (%s); "
                                "falling back to OpenAI-compatible endpoint",
                                e.response.status_code,
                            )
                            use_native = False
                        else:
                            raise

                    if not use_native:
                        openai_payload = {
                            "model": model_name,
                            "messages": messages,
                            "temperature": 0.3,
                            "max_tokens": 2000,
                        }
                        async for piece in _stream_openai_compat(
                            client,
                            openai_url,
                            headers,
                            openai_payload,
                            llm_api_key=req.llm_api_key,
                            reasoning=reasoning,
                            llm_base=llm_base,
                        ):
                            answered = answered or bool(str(piece).strip())
                            yield _sse({"type": "delta", "text": piece})

                if not answered:
                    message = _ONLY_REASONING if reasoning else _NO_TEXT
                    yield _sse({"type": "error", "message": message})
                    return

                yield _sse(
                    {
                        "type": "done",
                        "model": model_name,
                        "llm_time_ms": int((time.time() - llm_start) * 1000),
                    }
                )

            except _ModelError as e:
                yield _sse({"type": "error", "message": str(e)})
            except httpx.ConnectError:
                yield _sse({"type": "error", "message": _CANNOT_CONNECT})
            except Exception as e:
                yield _sse({"type": "error", "message": _failed_call(e)})

        except Exception:
            logger.exception("Chat stream failed")
            yield _sse({"type": "error", "message": "Chat failed. Check server logs."})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
