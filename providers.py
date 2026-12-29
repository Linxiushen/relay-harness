"""Text chat adapters for the local Harness."""

import json
import os
from dataclasses import dataclass, field
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class ProviderError(Exception):
    """An error with a message suitable for the person operating Relay."""

    def __init__(self, message, *, partial_reply=None):
        super().__init__(message)
        self.partial_reply = partial_reply


@dataclass(frozen=True)
class Model:
    provider: str
    name: str
    endpoint: str = ""
    key_env: str = ""
    options: dict = field(default_factory=dict)

    @property
    def available(self):
        return not self.key_env or bool(os.getenv(self.key_env, "").strip())


MODELS = {
    "demo": Model("本地演示", "演示助手"),
    "deepseek": Model("DeepSeek", "deepseek-v4-flash", "https://api.deepseek.com/chat/completions",
                      "DEEPSEEK_API_KEY", {"thinking": {"type": "disabled"}}),
    "kimi": Model("Kimi", "kimi-k3.1-pro", "https://api.moonshot.cn/v1/chat/completions", "MOONSHOT_API_KEY"),
    "minimax": Model("MiniMax", "MiniMax-M4", "https://api.minimax.io/v1/chat/completions", "MINIMAX_API_KEY"),
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def call(model_id, messages, attempt, *, simulate_interruption=False):
    model = MODELS[model_id]
    if model_id == "demo":
        if simulate_interruption and attempt == 1:
            raise ProviderError("演示请求已中断。你的问题已保存，可以重试。")
        prompt = messages[-1]["content"]
        if len(prompt) > 300:
            prompt = prompt[:300] + "…"
        context = (len(messages) - 1) // 2
        return f"演示已收到你的问题：{prompt}\n\n本次请求带上了 {context} 轮历史。此回复由本地演示生成。"

    secret = os.getenv(model.key_env, "").strip()
    if not secret:
        raise ProviderError(f"请在服务器环境中配置 {model.key_env}。")
    body = {"model": model.name, "messages": messages, "stream": False, **model.options}
    request = Request(model.endpoint, data=json.dumps(body).encode("utf-8"), headers={
        "Authorization": f"Bearer {secret}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }, method="POST")
    try:
        with build_opener(NoRedirect()).open(request, timeout=45) as response:
            raw = response.read(2_000_001)
    except HTTPError as exc:
        exc.close()
        raise ProviderError(f"{model.provider} 返回 HTTP {exc.code}。可以稍后重试。") from None
    except (URLError, OSError):
        raise ProviderError(f"未收到 {model.provider} 的完整回复。重试可能产生额外费用。") from None

    if len(raw) > 2_000_000:
        raise ProviderError(f"{model.provider} 的回复超过本地处理上限。")
    try:
        choice = json.loads(raw)["choices"][0]
        reply = choice["message"]["content"]
    except (UnicodeError, ValueError, KeyError, IndexError, TypeError):
        raise ProviderError(f"{model.provider} 未返回可读取的文本回复。") from None
    if not isinstance(reply, str) or not reply.strip():
        raise ProviderError(f"{model.provider} 未返回正文。")
    if choice.get("finish_reason") == "length":
        raise ProviderError(f"{model.provider} 的回复已达到长度上限。可以重试或跳过这条请求。", partial_reply=reply)
    if choice.get("finish_reason") != "stop":
        raise ProviderError(f"{model.provider} 未完成文本回复。可以重试或跳过这条请求。")
    return reply.strip()
