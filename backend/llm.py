# backend/llm.py
"""Ollama client with streaming and tool support, with fallback JSON-action protocol."""

import json
import logging
import os
import re
import time
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger("backend.llm")
OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
DEFAULT_MODEL = os.environ.get("DEFAULT_MODEL", "qwen2.5:7b-instruct-q4_K_M")
FALLBACK_MODEL = os.environ.get("FALLBACK_MODEL", "").strip()
NUM_CTX = int(os.environ.get("NUM_CTX", "8192"))


def strip_thinking_tags(text: str) -> str:
    """Remove inline <think>...</think> reasoning blocks if emitted inside message content."""
    if not text:
        return ""
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE)
    return cleaned.strip()


def _build_ollama_options(
    model: str,
    num_ctx: int,
    temperature: float,
    num_predict: Optional[int] = None,
) -> Dict[str, Any]:
    """Build Ollama runtime options, forcing CPU-only for inkling-2-mini on low-VRAM GPUs."""
    options: Dict[str, Any] = {
        "num_ctx": num_ctx,
        "temperature": temperature,
    }
    if num_predict is not None:
        options["num_predict"] = num_predict
    if "inkling-2-mini" in model.lower():
        options["num_gpu"] = 0
    return options


EMBEDDING_MODEL_HINTS = ("embed", "nomic-embed", "mxbai-embed", "bge-", "all-minilm")


def is_chat_model(name: str) -> bool:
    low = name.lower()
    return not any(h in low for h in EMBEDDING_MODEL_HINTS)


async def check_ollama_health() -> Tuple[bool, List[str]]:
    """Check if Ollama server is up and list available chat/coding models."""
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"{OLLAMA_BASE_URL}/api/tags")
            if resp.status_code == 200:
                data = resp.json()
                all_models = [m.get("name") for m in data.get("models", []) if m.get("name")]
                chat_models = [m for m in all_models if is_chat_model(m)]
                return True, chat_models or all_models
    except Exception as exc:
        logger.warning(f"Ollama health check failed: {exc}")
    return False, []


async def _stream_chat_once(
    model: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    num_ctx: int = NUM_CTX,
    temperature: float = 0.2,
    fallback_json: bool = False,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Stream a single chat completion attempt from Ollama without model fallback."""
    url = f"{OLLAMA_BASE_URL}/api/chat"
    options = _build_ollama_options(model, num_ctx=num_ctx, temperature=temperature, num_predict=8192)

    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": True,
        "options": options,
    }

    if tools and not fallback_json:
        payload["tools"] = tools

    full_content = ""
    collected_tool_calls: List[Dict[str, Any]] = []

    try:
        timeout_cfg = httpx.Timeout(connect=10.0, read=600.0, write=30.0, pool=10.0)
        async with httpx.AsyncClient(timeout=timeout_cfg) as client:
            async with client.stream("POST", url, json=payload) as response:
                if response.status_code != 200:
                    err_text = await response.aread()
                    logger.error(f"Ollama returned HTTP {response.status_code} for {model}: {err_text.decode('utf-8', 'ignore')}")
                    yield {"type": "error", "message": f"Ollama error ({response.status_code}): {err_text.decode('utf-8', 'ignore')}"}
                    return

                async for line in response.aiter_lines():
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except Exception:
                        continue

                    msg = chunk.get("message", {})
                    token = msg.get("content", "")
                    if token:
                        full_content += token
                        yield {"type": "token", "content": token}

                    # Check for native Ollama tool calls
                    tool_calls = msg.get("tool_calls", [])
                    if tool_calls:
                        for tc in tool_calls:
                            func = tc.get("function", {})
                            name = func.get("name")
                            args = func.get("arguments", {})
                            if isinstance(args, str):
                                try:
                                    args = json.loads(args)
                                except Exception:
                                    pass
                            call_id = tc.get("id") or f"call_{len(collected_tool_calls)}"
                            call_item = {"name": name, "arguments": args, "id": call_id}
                            collected_tool_calls.append(call_item)
                            yield {"type": "tool_call", "tool_call": call_item}

                    if chunk.get("done"):
                        break

    except Exception as exc:
        err_detail = str(exc).strip() or type(exc).__name__
        logger.error(f"Error streaming from Ollama ({model}): {err_detail}")
        yield {"type": "error", "message": f"Connection to Ollama failed ({err_detail})."}
        return

    # If no native tool calls were emitted and fallback_json is requested or possible:
    if not collected_tool_calls and tools:
        # Check if full_content contains JSON-action protocol:
        parsed_call = extract_json_action(full_content)
        if parsed_call:
            yield {"type": "tool_call", "tool_call": parsed_call}

    yield {"type": "done", "total_content": full_content}


async def stream_chat(
    model: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    num_ctx: int = NUM_CTX,
    temperature: float = 0.2,
    fallback_json: bool = False,
) -> AsyncGenerator[Dict[str, Any], None]:
    """
    Stream chat completion from Ollama, prioritizing `model` and falling back to
    `FALLBACK_MODEL` only if the primary model fails before producing output.
    """
    candidates = [model]
    if FALLBACK_MODEL and model != FALLBACK_MODEL:
        candidates.append(FALLBACK_MODEL)

    last_error: Optional[Dict[str, Any]] = None
    for idx, candidate in enumerate(candidates):
        emitted_output = False
        failed_event: Optional[Dict[str, Any]] = None
        async for event in _stream_chat_once(
            model=candidate,
            messages=messages,
            tools=tools,
            num_ctx=num_ctx,
            temperature=temperature,
            fallback_json=fallback_json,
        ):
            if event.get("type") == "error":
                failed_event = event
                break
            if event.get("type") in ("token", "tool_call"):
                emitted_output = True
            yield event

        if not failed_event:
            return

        last_error = failed_event
        if emitted_output or idx + 1 >= len(candidates):
            yield last_error
            return

        logger.warning(
            f"Primary model '{candidate}' failed ({failed_event.get('message')}); "
            f"falling back to '{candidates[idx + 1]}'."
        )


def _repair_json_escapes(raw: str) -> str:
    """Fix invalid backslash escapes and preserve JS regex \\/ escapes inside JSON tool-call strings."""
    # 1. Preserve JS regex \/ escapes (e.g. /\\+|\\-|\\*|\\/|\\./ or /[+\\-*\\/]/), while leaving <\\/tag> and http:\\/\\/ alone
    fixed = re.sub(r'(?<!https:)(?<!http:)(?<![\\<:])\\/(?=[|\]/.+*?\\^$()])', r'\\\\/', raw)
    # 2. Escape backslashes NOT followed by a valid JSON escape char (" \ / b f n r t u)
    fixed = re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', fixed)
    return fixed


def _try_parse_action_dict(candidate: str) -> Optional[Dict[str, Any]]:
    # Try repaired first if it contains JS regex \/ patterns so json.loads doesn't silently eat \/ into /
    attempts = (_repair_json_escapes(candidate), candidate)
    for attempt in attempts:
        try:
            data = json.loads(attempt)
            if isinstance(data, dict):
                action = data.get("action") or data.get("name") or data.get("tool")
                args = data.get("arguments") or data.get("args") or data.get("parameters")
                if action and isinstance(args, dict):
                    return {"name": action, "arguments": args, "id": f"fallback_{int(time.time()*1000)}"}
        except Exception:
            pass
    return None


def extract_json_action(text: str) -> Optional[Dict[str, Any]]:
    """Parse JSON tool action from text using a balanced JSON decoder (handles nested CSS/JS braces and regex escapes)."""
    if not text or "{" not in text:
        return None

    decoder = json.JSONDecoder()
    # Try fenced JSON blocks first
    for block_match in re.finditer(r"```(?:json)?\s*([\s\S]*?)```", text):
        block = block_match.group(1).strip()
        if not block.startswith("{"):
            continue
        parsed = _try_parse_action_dict(block)
        if parsed:
            return parsed

    # Fallback: scan every '{' using JSONDecoder.raw_decode (repaired first so JS regex \/ is preserved)
    for source_text in (_repair_json_escapes(text), text):
        idx = 0
        length = len(source_text)
        while idx < length:
            brace_pos = source_text.find("{", idx)
            if brace_pos == -1:
                break
            try:
                data, end_pos = decoder.raw_decode(source_text, brace_pos)
                if isinstance(data, dict):
                    action = data.get("action") or data.get("name") or data.get("tool")
                    args = data.get("arguments") or data.get("args") or data.get("parameters")
                    if action and isinstance(args, dict):
                        return {"name": action, "arguments": args, "id": f"fallback_{int(time.time()*1000)}"}
                idx = end_pos
            except Exception:
                idx = brace_pos + 1
    return None


async def generate_single(
    model: str,
    prompt: str,
    system: Optional[str] = None,
    num_ctx: int = 4096,
    json_mode: bool = False,
    timeout_seconds: float = 600.0,
    num_predict: int = 4096,
    think: Optional[bool] = None,
    keep_alive: str = "30m",
) -> str:
    """Non-streaming single prompt response from Ollama, falling back to FALLBACK_MODEL on failure."""
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    url = f"{OLLAMA_BASE_URL}/api/chat"
    candidates = [model]
    if FALLBACK_MODEL and model != FALLBACK_MODEL:
        candidates.append(FALLBACK_MODEL)

    for idx, candidate in enumerate(candidates):
        options = _build_ollama_options(candidate, num_ctx=num_ctx, temperature=0.2, num_predict=num_predict)
        payload: Dict[str, Any] = {
            "model": candidate,
            "messages": messages,
            "stream": False,
            "keep_alive": keep_alive,
            "options": options,
        }
        if json_mode and "inkling-2-mini" not in candidate.lower():
            payload["format"] = "json"
        if think is not None:
            payload["think"] = think
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                resp = await client.post(url, json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    content = strip_thinking_tags(data.get("message", {}).get("content", ""))
                    if content:
                        return content
                logger.warning(f"generate_single returned HTTP {resp.status_code} for '{candidate}': {resp.text[:300]}")
        except Exception as exc:
            logger.warning(f"generate_single failed for '{candidate}': {exc}")

        if idx + 1 < len(candidates):
            logger.warning(f"Falling back to '{candidates[idx + 1]}' for generate_single.")
    return ""
