"""OpenAI 兼容的 Chat Completions：非流式时注入 web_search + read_page，最多三轮带工具请求后再一轮无工具收尾。"""

import json
import logging
from typing import Any, AsyncIterator, Union

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from page_reader import execute_read_page
from search_proxy import execute_search_upstream
from settings import get_settings

logger = logging.getLogger(__name__)
# 保证在 uvicorn 下也能看到 agent 步骤（不依赖根 logger 级别）
if not logger.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(levelname)s [%(name)s] %(message)s"))
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)
    logger.propagate = False

router = APIRouter(prefix="/v1", tags=["chat"])

# 写入日志时，工具返回正文最多保留字符数（避免刷屏）
_TOOL_RESULT_LOG_MAX_CHARS = 4000
# Final answer 摘要长度
_FINAL_ANSWER_LOG_MAX_CHARS = 2500

# 最多几轮「附带 tools」的上游请求；之后强制再请求一轮不带 tools（即使模型仍想搜也不再提供工具）
MAX_TOOL_ROUNDS = 3

# OpenAI tools 格式，与 AI Builders Chat Completions 一致
AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "在互联网上检索实时信息。用户问题需要最新新闻、天气、数据、赛事等网页资料时使用。"
                "传入一个或多个搜索关键词或简短查询句。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "搜索关键词列表，至少一项。",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "每个关键词最多返回条数，1–20，默认 6。",
                        "default": 6,
                    },
                },
                "required": ["keywords"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_page",
            "description": (
                "Fetch a public HTTP(S) URL and return the main page text (HTML tags, scripts, and styles removed). "
                "Use after you have a specific documentation or article URL — e.g. from search results — "
                "to read changelogs, release notes, or long pages."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Full URL to fetch (http or https only).",
                    },
                },
                "required": ["url"],
            },
        },
    },
]


def _chat_url() -> str:
    base = get_settings().ai_builders_base_url.rstrip("/")
    return f"{base}/chat/completions"


def _upstream_headers() -> dict[str, str]:
    s = get_settings()
    return {
        "Authorization": f"Bearer {s.ai_builder_token}",
        "Content-Type": "application/json",
    }


def _normalize_body(body: dict[str, Any]) -> dict[str, Any]:
    """与 OpenAI Chat Completions 请求体一致；未传 model 时用环境变量默认值。"""
    out = dict(body)
    if not out.get("model"):
        out["model"] = get_settings().ai_builders_chat_model
    return out


def _shallow_copy_messages(messages: Any) -> list[Any]:
    if not isinstance(messages, list):
        return []
    out: list[Any] = []
    for m in messages:
        out.append(dict(m) if isinstance(m, dict) else m)
    return out


def _parse_tool_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _preview_for_log(text: str, max_chars: int = _TOOL_RESULT_LOG_MAX_CHARS) -> str:
    one_line = " ".join(text.split())
    if len(one_line) <= max_chars:
        return one_line
    return one_line[: max_chars - 3] + "..."


def _tool_display_name(api_name: str) -> str:
    """日志里对用户友好的工具名（与 OpenAI function name 对应）。"""
    if api_name == "web_search":
        return "search"
    if api_name == "read_page":
        return "read_page"
    return api_name or "unknown"


def _message_content_for_log(content: Any, max_chars: int = _FINAL_ANSWER_LOG_MAX_CHARS) -> str:
    """从 Chat message.content 取出可打印的摘要。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return _preview_for_log(content, max_chars)
    if isinstance(content, list):
        parts: list[str] = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "text" and p.get("text"):
                parts.append(str(p["text"]))
        return _preview_for_log("".join(parts), max_chars) if parts else "(multimodal, no text)"
    return _preview_for_log(str(content), max_chars)


def _final_answer_from_response_json(data: dict[str, Any]) -> str:
    choice0 = (data.get("choices") or [{}])[0]
    msg = choice0.get("message") or {}
    return _message_content_for_log(msg.get("content"))


async def _append_assistant_and_tool_results(
    messages: list[Any],
    msg: dict[str, Any],
    *,
    round_num: int,
) -> None:
    """把 assistant（含 tool_calls）及各条 tool 结果追加到 messages（就地修改）。"""
    assistant_msg: dict[str, Any] = {"role": "assistant", "content": msg.get("content")}
    if msg.get("tool_calls") is not None:
        assistant_msg["tool_calls"] = msg["tool_calls"]
    messages.append(assistant_msg)

    tcs = msg.get("tool_calls") or []

    for tc in tcs:
        if not isinstance(tc, dict):
            continue
        tc_id = tc.get("id") or ""
        fn = tc.get("function") or {}
        name = (fn.get("name") or "").strip()
        raw_args = fn.get("arguments")
        args = _parse_tool_arguments(raw_args)
        display = _tool_display_name(name)

        logger.info(
            "- [Agent] R%d/%d Decided to call tool: %r | call_id=%s | arguments=%r",
            round_num,
            MAX_TOOL_ROUNDS,
            display,
            tc_id,
            raw_args if raw_args is not None else args,
        )

        if name == "web_search":
            kws = args.get("keywords")
            if isinstance(kws, str):
                kws = [kws]
            elif not isinstance(kws, list):
                kws = []

            if not kws:
                err_body = json.dumps({"error": "missing_keywords"}, ensure_ascii=False)
                messages.append(
                    {"role": "tool", "tool_call_id": tc_id, "content": err_body}
                )
                logger.info(
                    "- [System] R%d/%d Tool output (%r): %r",
                    round_num,
                    MAX_TOOL_ROUNDS,
                    display,
                    err_body,
                )
                continue

            mr = args.get("max_results", 6)
            try:
                mr_int = int(mr)
            except (TypeError, ValueError):
                mr_int = 6
            mr_int = max(1, min(20, mr_int))

            status, body_bytes = await execute_search_upstream(kws, max_results=mr_int)
            text = body_bytes.decode("utf-8", errors="replace")
            if status >= 400:
                text = json.dumps(
                    {"error": "search_http_error", "status": status, "body": text[:8000]},
                    ensure_ascii=False,
                )
            messages.append({"role": "tool", "tool_call_id": tc_id, "content": text})

            logger.info(
                "- [System] R%d/%d Tool output (%r) | http_status=%s: %r",
                round_num,
                MAX_TOOL_ROUNDS,
                display,
                status,
                _preview_for_log(text),
            )
            continue

        if name == "read_page":
            page_url = args.get("url")
            if not isinstance(page_url, str) or not page_url.strip():
                err_body = json.dumps({"error": "missing_or_invalid_url"}, ensure_ascii=False)
                messages.append(
                    {"role": "tool", "tool_call_id": tc_id, "content": err_body}
                )
                logger.info(
                    "- [System] R%d/%d Tool output (%r): %r",
                    round_num,
                    MAX_TOOL_ROUNDS,
                    display,
                    err_body,
                )
                continue

            out = await execute_read_page(page_url.strip())
            messages.append({"role": "tool", "tool_call_id": tc_id, "content": out})
            logger.info(
                "- [System] R%d/%d Tool output (%r): %r",
                round_num,
                MAX_TOOL_ROUNDS,
                display,
                _preview_for_log(out),
            )
            continue

        err = json.dumps({"error": "unsupported_tool", "name": name}, ensure_ascii=False)
        messages.append({"role": "tool", "tool_call_id": tc_id, "content": err})
        logger.info("- [System] R%d/%d Tool output (%r): %r", round_num, MAX_TOOL_ROUNDS, display, err)


def _response_from_upstream(r: httpx.Response) -> Response:
    media = r.headers.get("content-type", "application/json")
    return Response(content=r.content, status_code=r.status_code, media_type=media)


async def _chat_non_stream_with_tool_loops(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
) -> Response:
    """
    最多 MAX_TOOL_ROUNDS 轮「请求里带 web_search / read_page」；任一轮若未调用工具则直接返回该轮响应。
    若连续三轮都调用了工具，第三轮执行完工具后，再请求一轮不带 tools，强制产出最终文本。
    """
    base: dict[str, Any] = {
        k: v
        for k, v in payload.items()
        if k not in ("tools", "tool_choice", "stream", "messages")
    }
    messages = _shallow_copy_messages(payload.get("messages"))
    model = base.get("model")

    for round_idx in range(MAX_TOOL_ROUNDS):
        round_num = round_idx + 1
        logger.info(
            "- [Agent] R%d/%d LLM request (with tools) | model=%r | messages=%d",
            round_num,
            MAX_TOOL_ROUNDS,
            model or "(unknown)",
            len(messages),
        )
        req_body = {**base, "stream": False, "messages": messages, "tools": AGENT_TOOLS}
        r = await client.post(url, json=req_body, headers=headers)
        if r.status_code != 200:
            logger.warning(
                "- [Upstream] R%d/%d HTTP %s | body preview: %r",
                round_num,
                MAX_TOOL_ROUNDS,
                r.status_code,
                _preview_for_log(r.text, 1500),
            )
            return _response_from_upstream(r)

        try:
            data = r.json()
        except json.JSONDecodeError:
            logger.warning(
                "- [Upstream] R%d/%d response is not JSON | preview: %r",
                round_num,
                MAX_TOOL_ROUNDS,
                _preview_for_log(r.text, 1500),
            )
            return _response_from_upstream(r)

        choice0 = (data.get("choices") or [{}])[0]
        msg = choice0.get("message") or {}
        tool_calls = msg.get("tool_calls")
        finish = choice0.get("finish_reason")

        if not tool_calls:
            preview = _final_answer_from_response_json(data)
            logger.info(
                "- [Agent] R%d/%d Final answer (no tool_calls, finish_reason=%r): %r",
                round_num,
                MAX_TOOL_ROUNDS,
                finish,
                preview,
            )
            return _response_from_upstream(r)

        logger.info(
            "- [Agent] R%d/%d LLM returned tool_calls (finish_reason=%r), executing…",
            round_num,
            MAX_TOOL_ROUNDS,
            finish,
        )
        await _append_assistant_and_tool_results(messages, msg, round_num=round_num)

    # 已用完三轮带工具的对话，仍追加过 tool 结果：最后一轮禁止再提供工具
    logger.info(
        "- [Agent] R-final LLM request (no tools, after %d tool rounds) | model=%r | messages=%d",
        MAX_TOOL_ROUNDS,
        model or "(unknown)",
        len(messages),
    )
    final_body = {**base, "stream": False, "messages": messages}
    r_final = await client.post(url, json=final_body, headers=headers)
    if r_final.status_code != 200:
        logger.warning(
            "- [Upstream] R-final HTTP %s | body preview: %r",
            r_final.status_code,
            _preview_for_log(r_final.text, 1500),
        )
    else:
        try:
            final_data = r_final.json()
            ans = _final_answer_from_response_json(final_data)
            finish = (final_data.get("choices") or [{}])[0].get("finish_reason")
            logger.info(
                "- [Agent] R-final Final answer (finish_reason=%r): %r",
                finish,
                ans,
            )
        except (json.JSONDecodeError, IndexError, TypeError):
            logger.info("- [Agent] R-final Final answer: (could not parse JSON for preview)")
    return _response_from_upstream(r_final)


@router.post(
    "/chat/completions",
    response_model=None,
    summary="Chat Completions（OpenAI 兼容）",
    response_description="非流式：最多三轮内置工具（web_search、read_page）后再一轮无工具；流式：原样透传上游 SSE。",
    openapi_extra={
        "requestBody": {
            "content": {
                "application/json": {
                    "examples": {
                        "minimal": {
                            "summary": "单轮对话",
                            "value": {
                                "model": "gpt-5",
                                "messages": [
                                    {"role": "user", "content": "用一句话介绍 FastAPI。"}
                                ],
                            },
                        }
                    }
                }
            }
        }
    },
)
async def chat_completions(request: Request) -> Union[Response, StreamingResponse]:
    """
    代理到 AI Builders 的 `POST /v1/chat/completions`。

    - **非流式**（`stream` 为 false 或未传）：服务端注入 **`web_search`** 与 **`read_page`**，最多 **3 轮**带工具的
      上游请求。任一轮若不再调用工具，直接返回该轮 JSON。
      若 **连续 3 轮都调用了工具**，再请求 **第 4 次**上游且**不带工具**，返回该次 JSON。
    - **流式**（`stream: true`）：不做本地 agent，直接透传上游 SSE（与原先一致）。
    - **`agent_loop`: false**（非流式）：**不**注入工具，单次请求直连上游（供网页生成标题等轻量补全）。

    客户端传入的 `tools` / `tool_choice` 在非流式且未设置 `agent_loop: false` 时会被忽略，以避免与内置工具冲突。
    """
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")

    payload = _normalize_body(body)
    url = _chat_url()
    headers = _upstream_headers()

    if payload.get("stream"):
        return await _proxy_stream(url, headers, payload)

    if payload.get("agent_loop") is False:
        upstream_payload = {k: v for k, v in payload.items() if k != "agent_loop"}
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
            r = await client.post(url, json=upstream_payload, headers=headers)
        media = r.headers.get("content-type", "application/json")
        return Response(content=r.content, status_code=r.status_code, media_type=media)

    async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
        return await _chat_non_stream_with_tool_loops(client, url, headers, payload)


async def _proxy_stream(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
) -> Union[StreamingResponse, Response]:
    client = httpx.AsyncClient(timeout=httpx.Timeout(300.0))
    try:
        req = client.build_request("POST", url, json=payload, headers=headers)
        resp = await client.send(req, stream=True)
    except httpx.RequestError as e:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"Upstream request failed: {e!s}") from e

    if resp.status_code >= 400:
        error_body = await resp.aread()
        await resp.aclose()
        await client.aclose()
        media = resp.headers.get("content-type", "application/json")
        return Response(content=error_body, status_code=resp.status_code, media_type=media)

    media = resp.headers.get("content-type", "text/event-stream")

    async def gen() -> AsyncIterator[bytes]:
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(gen(), status_code=resp.status_code, media_type=media)
