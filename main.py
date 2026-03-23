from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from chat_proxy import router as chat_router
from search_proxy import router as search_router

WEB_ROOT = Path(__file__).resolve().parent / "web"

app = FastAPI(
    title="Hello API",
    version="0.1.0",
    description="""
## 这个 API 做什么？

- **Hello**：根据查询参数 **名字** 返回问候语 `hello，<名字>`。
- **Chat**：**`POST /v1/chat/completions`** 与 OpenAI 格式一致。**非流式**时注入 **`web_search`** 与 **`read_page`**，最多 **3 轮**带工具；第 4 次请求**不带工具**收尾。**`stream: true`** 时透传上游，不做本地 agent。
- **Search**：**`POST /v1/search`** 接收关键词列表，服务端用 **`AI_BUILDER_TOKEN`** 调用 AI Builders 的 **`POST /v1/search/`**（Tavily），并将结果原样返回。
- **网页聊天**：浏览器访问 **`/`** 打开对话界面（同源调用 **`POST /v1/chat/completions`**，Markdown 安全渲染）。

## Hello：在 Swagger 里怎么试？

1. 在下方找到 **hello** 分组，点开 **`GET /hello`**。
2. 点 **Try it out**，填写 **`name`**，点 **Execute**。

## Chat：用 OpenAI 官方 Python SDK 调用本服务

将 `base_url` 指向本服务的 **`/v1`**（注意端口），`api_key` 可任意非空字符串（真正访问 AI Builders 的密钥在服务器 `.env` 的 **`AI_BUILDER_TOKEN`**）：

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",
    api_key="local-placeholder",
)
r = client.chat.completions.create(
    model="gpt-5",
    messages=[{"role": "user", "content": "你好"}],
)
print(r.choices[0].message.content)
```

## 配置

在项目目录创建 **`.env`**（勿提交到 Git），至少包含 **`AI_BUILDER_TOKEN`**。可参考同目录下的 **`.env.example`**。
""",
    openapi_tags=[
        {
            "name": "hello",
            "description": "按名字问好：向 `GET /hello` 传入查询参数 `name` 即可。",
        },
        {
            "name": "chat",
            "description": (
                "OpenAI 兼容对话：`POST /v1/chat/completions`。"
                "非流式时最多三轮内置 `web_search` / `read_page` 后再一轮无工具；流式时直接透传上游。"
                "密钥见 `.env` 的 `AI_BUILDER_TOKEN`。"
            ),
        },
        {
            "name": "search",
            "description": (
                "网页搜索：`POST /v1/search`，代理到 "
                "[AI Builders OpenAPI](https://space.ai-builders.com/backend/openapi.json) 的 `POST /v1/search/`。"
            ),
        },
    ],
)

app.include_router(chat_router)
app.include_router(search_router)

app.mount("/assets", StaticFiles(directory=WEB_ROOT), name="assets")


@app.get("/", include_in_schema=False)
def chat_ui() -> FileResponse:
    """提供聊天网页（静态资源在 `/assets/*`）。"""
    return FileResponse(WEB_ROOT / "index.html")


class HelloResponse(BaseModel):
    """成功时的响应体。"""

    message: str = Field(
        ...,
        description="完整问候语，格式为「hello，」后接你传入的 `name`（原样拼接，不修改大小写）。",
        examples=["hello，Alice", "hello，张三"],
    )

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {"message": "hello，Alice"},
                {"message": "hello，张三"},
            ]
        }
    )


@app.get(
    "/hello",
    response_model=HelloResponse,
    summary="按名字返回问候语",
    response_description="包含 `message` 字段的 JSON。",
    tags=["hello"],
)
def hello(
    name: str = Query(
        ...,
        min_length=1,
        max_length=200,
        description=(
            "你的名字或任意称呼，**必填**。会出现在返回的 `message` 里。"
            "支持中文、英文或其它 Unicode 字符；前后空格请自行处理（接口不会自动 trim）。"
        ),
        openapi_examples={
            "english": {
                "summary": "英文名",
                "description": "拉丁字母名字示例。",
                "value": "Alice",
            },
            "chinese": {
                "summary": "中文名",
                "description": "中文名字示例。",
                "value": "张三",
            },
        },
    ),
) -> HelloResponse:
    """
    使用查询参数 `name` 问好。

    - **name**：必填，至少 1 个字符，最长 200（防止误传过长字符串）。
    """
    return HelloResponse(message=f"hello，{name}")
