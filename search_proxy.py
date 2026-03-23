"""代理到 AI Builders Space 的 Tavily 搜索 API（POST /v1/search/）。"""

from typing import Any

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from settings import get_settings

router = APIRouter(prefix="/v1", tags=["search"])


def _search_url() -> str:
    base = get_settings().ai_builders_base_url.rstrip("/")
    return f"{base}/search/"


async def execute_search_upstream(
    keywords: list[str],
    *,
    max_results: int = 6,
) -> tuple[int, bytes]:
    """
    直接请求 AI Builders `POST /v1/search/`（供 Chat agent 等内部调用）。
    返回 (HTTP 状态码, 响应体 bytes)。
    """
    body: dict[str, Any] = {"keywords": keywords, "max_results": max_results}
    url = _search_url()
    headers = _upstream_headers()
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        r = await client.post(url, json=body, headers=headers)
    return r.status_code, r.content


def _upstream_headers() -> dict[str, str]:
    s = get_settings()
    return {
        "Authorization": f"Bearer {s.ai_builder_token}",
        "Content-Type": "application/json",
    }


class SearchProxyRequest(BaseModel):
    """与上游 [SearchRequest](https://space.ai-builders.com/backend/openapi.json) 对齐。"""

    model_config = ConfigDict(
        json_schema_extra={
            # 覆盖 OpenAPI 对 list[str] 的默认示例 ["string"]，避免被当成要搜的字面词
            "example": {
                "keywords": ["纽约今天天气怎么样"],
                "max_results": 6,
            }
        }
    )

    keywords: list[str] = Field(
        ...,
        min_length=1,
        description="至少一个搜索关键词；多个关键词会分别查询后合并返回。",
    )
    max_results: int = Field(
        default=6,
        ge=1,
        le=20,
        description="每个关键词最多返回的条数（上游默认 6，最大 20）。",
    )


@router.post(
    "/search",
    response_model=None,
    summary="网页搜索（代理 AI Builders Tavily）",
    response_description="上游返回的 JSON（queries、combined_answer、errors 等），状态码与上游一致。",
)
async def search(payload: SearchProxyRequest) -> Response:
    """
    将请求转发到 AI Builders 的 `POST /v1/search/`，使用服务端 `.env` 中的 `AI_BUILDER_TOKEN`。
    """
    body: dict[str, Any] = {
        "keywords": payload.keywords,
        "max_results": payload.max_results,
    }
    url = _search_url()
    headers = _upstream_headers()

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
            r = await client.post(url, json=body, headers=headers)
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Upstream search failed: {e!s}") from e

    media = r.headers.get("content-type", "application/json")
    return Response(content=r.content, status_code=r.status_code, media_type=media)
