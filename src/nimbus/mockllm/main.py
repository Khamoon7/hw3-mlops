"""Управляемый имитатор LLM с OpenAI-совместимым API (без платных вызовов).

Поведение задается очередью сценариев (POST /_script). Каждый вызов /v1/chat/completions
забирает следующий элемент очереди; если очередь пуста, работает простая эвристика:
на сообщение пользователя вызвать search_knowledge, на результат инструмента ответить текстом
со ссылкой на первый найденный документ.

Элементы сценария:
  {"kind": "text", "text": "...", "delay": 0.0}           обычный ответ потоком
  {"kind": "tool", "calls": [{"name": "...", "arguments": {...} | "сырой текст"}], "text": "..."}
                                                           text - необязательный текст перед вызовом
  {"kind": "http_error", "status": 429, "retry_after": 1}  ошибка до начала потока
  {"kind": "hang", "seconds": 30}                          нет ни одного фрагмента (таймаут)
  {"kind": "cut", "text": "начало ответа"}                 часть текста, затем обрыв соединения
  {"kind": "slow_text", "text": "...", "delay": 0.2}        медленный поток (для отмены и обрыва)
"""
import asyncio
import json
import re
import time
import uuid
from collections import deque

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="mock LLM")
SCRIPT: deque = deque()
REQUESTS: list[dict] = []
DOC_RE = re.compile(r'"document_id":\s*"([a-z0-9_]+)".{0,200}?"version":\s*(\d+)', re.S)


def _est_tokens(messages: list[dict]) -> int:
    return max(1, int(sum(len(json.dumps(m, ensure_ascii=False)) for m in messages) / 3.2))


def _chunk(cid: str, model: str, delta: dict, finish: str | None = None, usage: dict | None = None) -> str:
    body = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
            "provider": "mock", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}] if usage is None else []}
    if usage is not None:
        body["usage"] = usage
    return f"data: {json.dumps(body, ensure_ascii=False)}\n\n"


def _default(messages: list[dict]) -> dict:
    last = messages[-1]
    if last["role"] == "user":
        return {"kind": "tool", "calls": [{"name": "search_knowledge", "arguments": {"query": str(last["content"])[:200]}}]}
    if last["role"] == "tool":
        m = DOC_RE.search(str(last["content"]))
        cite = f" [{m.group(1)} v{m.group(2)}]" if m else ""
        return {"kind": "text", "text": f"Ответ имитатора по найденным данным{cite}."}
    return {"kind": "text", "text": "Ответ имитатора."}


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": "mock/agent-model", "object": "model"}]}


@app.post("/_script")
async def set_script(request: Request):
    body = await request.json()
    SCRIPT.clear()
    SCRIPT.extend(body.get("steps", []))
    REQUESTS.clear()
    return {"queued": len(SCRIPT)}


@app.get("/_requests")
async def get_requests():
    return {"requests": REQUESTS, "pending_script": len(SCRIPT)}


@app.post("/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()
    messages = body.get("messages", [])
    REQUESTS.append({"messages": messages, "tools": [t["function"]["name"] for t in body.get("tools") or []],
                     "max_tokens": body.get("max_tokens")})
    step = SCRIPT.popleft() if SCRIPT else _default(messages)
    model = body.get("model", "mock/agent-model")
    cid = f"mock-{uuid.uuid4().hex[:8]}"
    kind = step["kind"]

    if kind == "http_error":
        headers = {"Retry-After": str(step["retry_after"])} if step.get("retry_after") is not None else {}
        return JSONResponse({"error": {"message": f"имитация {step['status']}", "code": step["status"]}},
                            status_code=step["status"], headers=headers)

    prompt_tokens = _est_tokens(messages)

    async def gen():
        if kind == "hang":
            await asyncio.sleep(step.get("seconds", 30))
            return
        out_tokens = 0
        if kind == "tool":
            # Текст перед вызовом инструмента (промежуточный текст, который агент должен отменить)
            for w in re.findall(r"\S+\s*", step.get("text", "")):
                yield _chunk(cid, model, {"content": w})
                out_tokens += 1
            for i, c in enumerate(step["calls"]):
                args = c["arguments"] if isinstance(c["arguments"], str) else json.dumps(c["arguments"], ensure_ascii=False)
                yield _chunk(cid, model, {"role": "assistant", "tool_calls": [
                    {"index": i, "id": f"call_{uuid.uuid4().hex[:6]}", "type": "function",
                     "function": {"name": c["name"], "arguments": args}}]})
                out_tokens += 10
            yield _chunk(cid, model, {}, "tool_calls")
        else:
            text = step.get("text", "")
            words = re.findall(r"\S+\s*", text) or [text]
            if kind == "cut":
                for w in words:
                    yield _chunk(cid, model, {"content": w})
                    await asyncio.sleep(0.01)
                # Обрыв соединения посреди потока
                raise ConnectionResetError("mock cut")
            delay = step.get("delay", 0.2 if kind == "slow_text" else 0.0)
            for w in words:
                if delay:
                    await asyncio.sleep(delay)
                yield _chunk(cid, model, {"content": w})
                out_tokens += 1
            yield _chunk(cid, model, {}, "stop")
        usage = {"prompt_tokens": prompt_tokens, "completion_tokens": out_tokens,
                 "total_tokens": prompt_tokens + out_tokens}
        if step.get("cost") is not None:
            usage["cost"] = step["cost"]
        yield _chunk(cid, model, {}, usage=usage)
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")
