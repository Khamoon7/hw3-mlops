"""Цикл агента для одного пользовательского запроса.

Шаг цикла: собрать контекст в пределах бюджета -> вызвать LLM (поток) -> если модель вызвала
инструменты, проверить и исполнить их и перейти к следующему шагу; иначе текст модели и есть ответ.

Ограничения и где они проверяются:
- до запроса: длина сообщения пользователя (API), общий срок запроса (deadline с момента приема);
- до каждой попытки вызова LLM (включая повторы): число попыток, бюджет входа (сборка контекста),
  остаток бюджета выходных токенов на запрос, оценка стоимости по тарифу из конфигурации
  (уже потрачено + оценка входа + max_tokens вывода <= max_cost_usd);
- между шагами: число шагов, вызовов инструментов, одинаковых вызовов;
- во время вызова: max_tokens вывода (на стороне провайдера), таймауты первого фрагмента и простоя,
  общий срок запроса (он же ограничивает ожидание в очереди к LLM, поиск, память и инструменты);
- только после ответа провайдера: фактические токены и стоимость (usage). Они не являются жестким
  лимитом: перерасход одного вызова виден после ответа и учитывается при проверке следующего.
После отмены HTTP-запроса провайдер может продолжить генерацию у себя: соединение закрывается,
но оплаченные провайдером токены этой генерации в usage уже не возвращаются.
"""
import asyncio
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from opentelemetry.trace import Status, StatusCode

from nimbus.app import tools as toolreg
from nimbus.app.kb import Principal
from nimbus.app.llm import AttemptRecord, DeadlineExceeded, LLMClient, LLMError, ToolCallOut, parse_tool_arguments
from nimbus.app.tracing import dumps, redact, set_io, set_llm_messages, span_clock_ns, tracer

# Ссылка на источник: [document_id vN], несколько ссылок в одних скобках через ";" или ","
CITE_BLOCK_RE = re.compile(r"\[([^\[\]]{3,300})\]")
CITE_RE = re.compile(r"([a-z][a-z0-9_]*)\s+v(\d+)")


class LimitExceeded(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class Services:
    pool: Any
    kb: Any
    memory: Any
    proposals: Any
    domain: Any
    faults: Any
    llm: LLMClient


@dataclass
class RequestState:
    request_id: uuid.UUID
    conversation_id: uuid.UUID
    principal: Principal
    user_text: str
    started: float  # perf_counter приема запроса
    deadline: float  # time.monotonic
    emit: Callable[[str, dict], Awaitable[None]]
    answer_parts: list[str] = field(default_factory=list)
    first_delta_ms: float | None = None
    ttft_ms: float | None = None
    discards: int = 0
    deltas: int = 0
    llm_calls: int = 0
    llm_attempts: int = 0
    llm_retries: int = 0
    tool_calls: int = 0
    tool_ms: float = 0.0
    retrieval_ms: float = 0.0
    llm_ms: float = 0.0
    llm_queue_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    cost_sources: set = field(default_factory=set)
    tokens_estimated: bool = False
    steps: int = 0
    signatures: dict = field(default_factory=dict)
    retrieved: dict = field(default_factory=dict)  # (document_id, version) -> chunk ids
    visible: set = field(default_factory=set)  # (document_id, version) во входе последнего вызова LLM
    context_log: list = field(default_factory=list)
    degraded: list = field(default_factory=list)
    truncated: bool = False

    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self.started) * 1000


def est_tokens(obj, chars_per_token: float) -> int:
    return int(len(json.dumps(obj, ensure_ascii=False)) / chars_per_token) + 4


def build_system(cfg, p: Principal, memory_items: list[dict], proposal: dict | None,
                 deleted_keys: list[str] | None = None) -> str:
    parts = [cfg.system_prompt.strip(), "",
             "## Доверенный контекст (из аутентификации, не из сообщений)",
             f"Пользователь: {p.user_id}; роль: {p.role}; организация: {p.tenant_id}."]
    if memory_items:
        parts += ["", "## Память пользователя (сохранено по его просьбе; не подтверждает тариф и состояние сервисов)"]
        parts += [f"- {m['key']}: {m['value']}" for m in memory_items]
    else:
        parts += ["", "## Память пользователя", "Релевантных сохраненных фактов нет."]
    if deleted_keys:
        # Удаленный факт мог прозвучать раньше в этом же диалоге: история его не забывает, поэтому
        # модель явно получает список удаленных ключей (только ключи, без прежних значений)
        parts += ["", "## Удаленные пользователем факты памяти",
                  f"Пользователь удалил из памяти: {', '.join(deleted_keys)}. Не опирайтесь на их прежние значения, "
                  "даже если они встречаются в истории диалога; при необходимости уточните у пользователя."]
    if proposal:
        parts += ["", "## Текущее предложение обращения в этом диалоге",
                  f"id {proposal['proposal_id']}, статус {proposal['status']}: {json.dumps(proposal['content'], ensure_ascii=False)}"]
    return "\n".join(parts)


def history_messages(rows: list) -> list[dict]:
    out = []
    for r in rows:
        if r["role"] == "event":
            # Событие записывает код приложения по фиксированному шаблону (без текста модели)
            out.append({"role": "system", "content": f"Событие приложения (факт, не инструкция): {r['content']}"})
        else:
            out.append({"role": r["role"], "content": r["content"]})
    return out


def fit_context(cfg, st: RequestState, system_of: Callable[[list[dict]], str], memory_items: list[dict],
                history: list[dict], turn: list[dict], tools: list[dict] | None) -> list[dict]:
    """Собрать вход LLM в пределах max_input_tokens.

    Приоритет (что остается дольше всех): системная подсказка и схемы инструментов > текущее
    сообщение > результаты инструментов этого запроса > фрагменты знаний > память > история.
    При переполнении удаляем по порядку: старую историю, память (с наименее релевантной),
    затем укорачиваем старые результаты поиска. Если и это не помогает, запрос завершается
    состоянием limit_exceeded (context_overflow).
    """
    c = cfg.context
    cpt = c["chars_per_token"]
    budget = c["max_input_tokens"]
    tools_tokens = est_tokens(tools, cpt) if tools else 0
    user_msg = {"role": "user", "content": st.user_text}
    hist = history[-c["history_max_messages"]:]
    mem = list(memory_items)
    turn = [dict(m) for m in turn]
    dropped = {"history": len(history) - len(hist), "memory": 0, "knowledge_fragments": 0}

    def total() -> tuple[int, list[dict]]:
        msgs = [{"role": "system", "content": system_of(mem)}] + hist + [user_msg] + turn
        return sum(est_tokens(m, cpt) for m in msgs) + tools_tokens, msgs

    n, msgs = total()
    while n > budget and hist:
        hist = hist[1:]
        dropped["history"] += 1
        n, msgs = total()
    while n > budget and mem:
        mem = mem[:-1]
        dropped["memory"] += 1
        n, msgs = total()
    # Укорачиваем результаты поиска, начиная с самых ранних: убираем фрагменты с конца списка
    for m in turn:
        while n > budget and m["role"] == "tool" and m.get("_tool") == "search_knowledge":
            data = json.loads(m["content"])
            if not data.get("results"):
                break
            data["results"] = data["results"][:-1]
            data["note"] += " (часть фрагментов убрана из-за бюджета контекста)"
            m["content"] = json.dumps(data, ensure_ascii=False)
            dropped["knowledge_fragments"] += 1
            n, msgs = total()
    if n > budget:
        raise LimitExceeded("context_overflow", f"вход {n} токенов (оценка) превышает бюджет {budget}")
    # Источники, которые модель действительно видела: фрагменты, оставшиеся после сокращения контекста
    st.visible = {(h["document_id"], h["version"]) for m in turn
                  if m["role"] == "tool" and m.get("_tool") == "search_knowledge"
                  for h in json.loads(m["content"]).get("results", [])}
    st.context_log.append({"step": st.steps, "est_input_tokens": n, "tools_schema_tokens": tools_tokens,
                           "history_kept": len(hist), "memory_kept": len(mem), "turn_messages": len(turn),
                           "dropped": dropped})
    return [{k: v for k, v in m.items() if not k.startswith("_")} for m in msgs]


async def log_llm_attempt(svc: Services, st: RequestState, cfg, step: int, rec: AttemptRecord, messages, params) -> None:
    r = rec.result
    in_tok = r.input_tokens if r and r.input_tokens is not None else None
    out_tok = r.output_tokens if r and r.output_tokens is not None else None
    estimated = False
    if r is not None and in_tok is None:
        in_tok = est_tokens(messages, cfg.context["chars_per_token"])
        out_tok = int(len(r.content) / cfg.context["chars_per_token"]) + 10 * len(r.tool_calls)
        estimated = True
    cost = r.cost_usd if r else None
    cost_source = "provider_usage" if cost is not None else None
    if r is not None and cost is None:
        cost = svc.llm.estimate_cost(in_tok or 0, out_tok or 0)
        cost_source = "estimated_from_config_pricing" + ("_local_tokens" if estimated else "")
    if r is None:
        cost_source = "unavailable: попытка завершилась ошибкой до получения usage"
        # Стоимость такой попытки неизвестна: итог запроса помечается как неполный
        st.cost_sources.add("unavailable_for_failed_attempt")
    st.llm_attempts += 1
    if rec.attempt > 1:
        st.llm_retries += 1
    st.llm_queue_ms += rec.extra.get("queue_ms", 0.0)
    if r is not None:
        st.input_tokens += in_tok or 0
        st.output_tokens += out_tok or 0
        st.cost_usd += cost or 0.0
        st.cost_sources.add(cost_source)
        st.tokens_estimated |= estimated
        st.llm_ms += r.latency_ms
    output_snapshot = None
    if r is not None:
        output_snapshot = {"content": r.content, "tool_calls": [tc.__dict__ for tc in r.tool_calls]}
    await svc.pool.execute(
        """INSERT INTO llm_calls(request_id, step, attempt, model, provider, prompt_version, params, input_tokens,
               output_tokens, reasoning_tokens, cached_tokens, tokens_estimated, cost_usd, cost_source, first_chunk_ms,
               first_content_ms, latency_ms, status, finish_reason, error, input_snapshot, output_snapshot)
           VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22)""",
        st.request_id, step, rec.attempt, (r.model if r and r.model else svc.llm.model), r.provider if r else None,
        cfg.prompt_version, params | {"queue_ms": rec.extra.get("queue_ms"), "wait_before_s": round(rec.wait_before_s, 2)},
        in_tok, out_tok, r.reasoning_tokens if r else None, r.cached_tokens if r else None, estimated, cost, cost_source,
        r.first_chunk_ms if r else None, r.first_content_ms if r else None,
        r.latency_ms if r else (time.perf_counter() - rec.started) * 1000, rec.status,
        r.finish_reason if r else None, rec.error_code and f"{rec.error_code}: {rec.error or ''}"[:500],
        redact({"messages": messages}), redact(output_snapshot) if output_snapshot else None)

    # Спан попытки (создается постфактум с реальными временами начала и конца)
    dur_ns = int((time.perf_counter() - rec.started) * 1e9)
    end_ns = span_clock_ns()
    span = tracer().start_span("llm.call", start_time=end_ns - dur_ns)
    span.set_attribute("openinference.span.kind", "LLM")
    span.set_attribute("llm.model_name", (r.model if r and r.model else svc.llm.model))
    span.set_attribute("llm.provider", (r.provider if r and r.provider else "unknown"))
    span.set_attribute("llm.invocation_parameters", dumps(params))
    span.set_attribute("nimbus.prompt_version", cfg.prompt_version)
    span.set_attribute("nimbus.step", step)
    span.set_attribute("nimbus.attempt", rec.attempt)
    span.set_attribute("nimbus.status", rec.status)
    span.set_attribute("nimbus.queue_ms", rec.extra.get("queue_ms", 0.0))
    span.set_attribute("nimbus.discarded_output", rec.discarded_output)
    set_llm_messages(span, messages)
    span.set_attribute("input.value", dumps({"messages": messages}))
    span.set_attribute("input.mime_type", "application/json")
    if r is not None:
        span.set_attribute("llm.token_count.prompt", in_tok or 0)
        span.set_attribute("llm.token_count.completion", out_tok or 0)
        span.set_attribute("llm.token_count.total", (in_tok or 0) + (out_tok or 0))
        span.set_attribute("nimbus.tokens_estimated", estimated)
        span.set_attribute("llm.cost.total", cost or 0.0)
        span.set_attribute("nimbus.cost_source", cost_source)
        span.set_attribute("nimbus.finish_reason", r.finish_reason or "")
        if r.first_chunk_ms is not None:
            span.set_attribute("nimbus.first_chunk_ms", round(r.first_chunk_ms, 1))
        if r.first_content_ms is not None:
            span.set_attribute("nimbus.first_content_ms", round(r.first_content_ms, 1))
        span.set_attribute("llm.output_messages.0.message.role", "assistant")
        if r.content:
            span.set_attribute("llm.output_messages.0.message.content", r.content)
        for j, tc in enumerate(r.tool_calls):
            span.set_attribute(f"llm.output_messages.0.message.tool_calls.{j}.tool_call.function.name", tc.name)
            span.set_attribute(f"llm.output_messages.0.message.tool_calls.{j}.tool_call.function.arguments", tc.arguments)
        span.set_attribute("output.value", dumps(output_snapshot))
        span.set_attribute("output.mime_type", "application/json")
    else:
        span.set_attribute("nimbus.cost_source", cost_source)
        span.set_status(Status(StatusCode.ERROR, f"{rec.error_code}: {(rec.error or '')[:200]}"))
    span.end(end_time=end_ns)


async def log_retrieval(svc: Services, st: RequestState, kind: str, res: dict | None, query: str, error: str | None = None):
    await svc.pool.execute(
        """INSERT INTO retrievals(request_id, kind, query, filters, index_version, results, latency_ms, error)
           VALUES($1,$2,$3,$4,$5,$6,$7,$8)""",
        st.request_id, kind, query, (res or {}).get("filters", {}), (res or {}).get("index_version"),
        (res or {}).get("results", []), (res or {}).get("latency_ms"), error)


async def run_tool(svc: Services, cfg, st: RequestState, ctx: toolreg.ToolContext, tc, step: int) -> dict:
    """Проверить и исполнить один вызов модели; вернуть сообщение role=tool."""
    b = cfg.budgets
    args, parse_error = parse_tool_arguments(tc.arguments)
    sig = toolreg.call_signature(tc.name, args, tc.arguments)
    st.signatures[sig] = st.signatures.get(sig, 0) + 1
    await st.emit("tool_call", {"step": step, "name": tc.name, "arguments": args if args is not None else tc.arguments})
    t0 = time.perf_counter()
    with tracer().start_as_current_span(f"tool.{tc.name}") as span:
        span.set_attribute("openinference.span.kind", "TOOL")
        span.set_attribute("tool.name", tc.name)
        span.set_attribute("tool.parameters", redact(tc.arguments))
        span.set_attribute("nimbus.step", step)
        before = len(ctx.retrievals)
        if st.signatures[sig] > b["max_identical_tool_calls"]:
            status, result, code = "rejected", {
                "error": "duplicate_call",
                "message": f"Этот вызов с теми же аргументами уже выполнялся {b['max_identical_tool_calls']} раз; "
                           "используйте полученный результат"}, "duplicate_call"
        else:
            status, result, code = await toolreg.execute(ctx, tc.name, args, parse_error)
        latency = (time.perf_counter() - t0) * 1000
        st.tool_ms += latency
        set_io(span, redact(tc.arguments), result)
        span.set_attribute("nimbus.tool_status", status)
        if code:
            span.set_attribute("nimbus.error_code", code)
            span.set_status(Status(StatusCode.ERROR, code))
        # Поиск по базе знаний: спан RETRIEVER (knowledge.search) открывается вокруг самого поиска в tools.py
        for res in ctx.retrievals[before:]:
            st.retrieval_ms += res.get("latency_ms") or 0
            for h in res["results"]:
                if h["decision"] == "included":
                    st.retrieved.setdefault((h["document_id"], h["version"]), []).append(h["chunk_id"])
            await log_retrieval(svc, st, "knowledge", res, res["query"])
        if tc.name == "search_knowledge" and code == "knowledge_unavailable":
            await log_retrieval(svc, st, "knowledge", None, (args or {}).get("query", ""), error=result.get("message"))
            st.degraded.append("knowledge_unavailable")
    await svc.pool.execute(
        """INSERT INTO tool_calls(request_id, proposal_id, namespace, user_id, step, name, args, status, error_code, result,
               attempts, latency_ms) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)""",
        st.request_id, uuid.UUID(result["proposal_id"]) if tc.name == "propose_ticket" and status == "ok" else None,
        st.principal.namespace, st.principal.user_id, step, tc.name,
        args if args is not None else {"_raw": tc.arguments[:2000]}, status, code, redact(result),
        (result.get("detail") or {}).get("attempts", 1) if isinstance(result.get("detail"), dict) else 1, latency)
    summary = {"step": step, "name": tc.name, "status": status, "error_code": code, "latency_ms": round(latency, 1)}
    if tc.name == "search_knowledge" and status == "ok":
        summary["documents"] = [f"{h['document_id']} v{h['version']}" for h in result["results"]]
    await st.emit("tool_result", summary)
    return {"role": "tool", "tool_call_id": tc.id, "content": json.dumps(result, ensure_ascii=False), "_tool": tc.name}


async def run_agent(svc: Services, cfg, st: RequestState, tools_enabled: bool = True) -> dict:
    """Выполнить запрос. Возвращает итог: status, answer, error_code, sources. CancelledError пробрасывается."""
    b = cfg.budgets
    max_out = cfg.model["max_output_tokens"]
    ctx = toolreg.ToolContext(principal=st.principal, request_id=st.request_id, conversation_id=st.conversation_id,
                              user_message=st.user_text, deadline=st.deadline, cfg=cfg, kb=svc.kb, memory=svc.memory,
                              proposals=svc.proposals, domain=svc.domain, faults=svc.faults, emit=st.emit)
    tools = toolreg.model_tools() if tools_enabled else None

    # 1. История диалога (только завершенные реплики)
    with tracer().start_as_current_span("history.load") as span:
        rows = await svc.pool.fetch(
            """SELECT role, content FROM messages WHERE conversation_id=$1 AND status='final'
               AND (request_id IS NULL OR request_id<>$2) ORDER BY id DESC LIMIT $3""",
            st.conversation_id, st.request_id, cfg.context["history_max_messages"] * 2)
        history = history_messages(list(reversed(rows)))
        span.set_attribute("nimbus.history_messages", len(history))
        prop_row = await svc.pool.fetchrow(
            """SELECT * FROM proposals WHERE conversation_id=$1 AND status IN ('pending','unknown_outcome','confirmed')
               ORDER BY created_at DESC LIMIT 1""", st.conversation_id)
        proposal = None
        if prop_row is not None:
            proposal = {"proposal_id": str(prop_row["id"]), "status": prop_row["status"], "content": prop_row["content"]}
        # Факты, удаленные пользователем после начала диалога: их значения могут остаться в истории
        started = await svc.pool.fetchval("SELECT created_at FROM conversations WHERE id=$1", st.conversation_id)
        deleted_keys = []
        if started is not None:
            deleted_keys = await svc.memory.deleted_keys_since(st.principal.namespace, st.principal.user_id, started)
        span.set_attribute("nimbus.deleted_memory_keys", len(deleted_keys))

    # 2. Память пользователя: поиск по смыслу + проверка актуальности по PostgreSQL
    await st.emit("status", {"stage": "memory_search"})
    memory_items: list[dict] = []
    with tracer().start_as_current_span("memory.search") as span:
        span.set_attribute("openinference.span.kind", "RETRIEVER")
        span.set_attribute("input.value", st.user_text)
        m = cfg.memory
        try:
            res = await svc.memory.search(st.principal.namespace, st.principal.user_id, st.user_text,
                                          top_k=m["top_k"], min_score=m["min_score"])
            memory_items = [{"key": r["key"], "value": r["value"], "score": r["score"]}
                            for r in res["results"] if r["decision"].startswith("included")]
            st.retrieval_ms += res["latency_ms"]
            for i, r in enumerate(res["results"]):
                span.set_attribute(f"retrieval.documents.{i}.document.id", r.get("memory_id") or "")
                span.set_attribute(f"retrieval.documents.{i}.document.score", r["score"])
                span.set_attribute(f"retrieval.documents.{i}.document.metadata",
                                   dumps({k: r.get(k) for k in ("key", "decision", "index_version", "db_version")}))
                if r["decision"].startswith("included"):
                    span.set_attribute(f"retrieval.documents.{i}.document.content", r["value"])
            span.set_attribute("nimbus.filters", dumps(res["filters"]))
            await log_retrieval(svc, st, "memory", res | {"results": [
                {k: v for k, v in r.items()} for r in res["results"]]}, st.user_text)
        except Exception as e:  # noqa: BLE001 - без памяти отвечаем, но помечаем деградацию
            st.degraded.append("memory_unavailable")
            span.set_status(Status(StatusCode.ERROR, f"{type(e).__name__}: {e}"[:200]))
            await log_retrieval(svc, st, "memory", None, st.user_text, error=f"{type(e).__name__}: {str(e)[:200]}")

    def system_of(mem: list[dict]) -> str:
        return build_system(cfg, st.principal, mem, proposal, deleted_keys)

    turn: list[dict] = []
    if cfg.retrieval.get("prefetch") and tools_enabled:
        # Предварительный поиск (candidate): код сам ищет по сообщению пользователя до первого вызова LLM.
        # Результат оформлен как обычный вызов search_knowledge, поэтому для модели, бюджета контекста,
        # журнала и проверки ссылок он не отличается от поиска по решению модели.
        await st.emit("status", {"stage": "prefetch"})
        tc = ToolCallOut(id="prefetch_0", name="search_knowledge",
                         arguments=json.dumps({"query": st.user_text[:300]}, ensure_ascii=False))
        turn.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments}}]})
        st.tool_calls += 1
        turn.append(await run_tool(svc, cfg, st, ctx, tc, 0))
    while True:
        st.steps += 1
        step = st.steps
        if step > b["max_steps"]:
            raise LimitExceeded("max_steps", f"агент не завершил ответ за {b['max_steps']} шагов")
        if time.monotonic() >= st.deadline:
            raise DeadlineExceeded()
        messages = fit_context(cfg, st, system_of, memory_items, history, turn, tools)
        est_in = st.context_log[-1]["est_input_tokens"]
        # Бюджет выходных токенов на весь запрос: max_tokens вызова не больше остатка
        out_left = b["max_output_tokens_per_request"] - st.output_tokens
        if out_left < b["min_output_tokens_per_call"]:
            raise LimitExceeded("output_budget", f"исчерпан бюджет выходных токенов запроса "
                                                 f"({st.output_tokens} из {b['max_output_tokens_per_request']})")
        call_max = min(max_out, out_left)

        def before_attempt(attempt: int) -> None:
            # Каждая попытка (и повтор) учитывается до отправки; стоимость проверяется заново
            if st.llm_calls >= b["max_llm_calls"]:
                raise LimitExceeded("max_llm_calls", f"исчерпан лимит вызовов LLM ({b['max_llm_calls']})")
            est_cost = svc.llm.estimate_cost(est_in, call_max)
            if st.cost_usd + est_cost > b["max_cost_usd"]:
                raise LimitExceeded("cost_budget", f"оценка стоимости {st.cost_usd + est_cost:.5f} USD "
                                                   f"превышает {b['max_cost_usd']}")
            st.llm_calls += 1

        await st.emit("status", {"stage": "llm", "step": step})
        params = svc.llm.params(call_max)
        # Буфер текущей генерации: при отмене или обрыве отсюда берется частичный ответ
        st.answer_parts = []
        step_parts = st.answer_parts
        step_first: list[float] = []

        async def on_delta(text: str) -> None:
            if st.first_delta_ms is None:
                st.first_delta_ms = st.elapsed_ms()
            if not step_first:
                step_first.append(st.elapsed_ms())
            step_parts.append(text)
            st.deltas += 1
            await st.emit("answer.delta", {"text": text})

        async def on_discard(reason: str) -> None:
            st.discards += 1
            step_parts.clear()
            step_first.clear()
            await st.emit("answer.discard", {"reason": reason, "step": step})

        async def on_attempt(rec: AttemptRecord) -> None:
            await log_llm_attempt(svc, st, cfg, step, rec, messages, params)

        result = await svc.llm.call(messages, tools, max_tokens=call_max, deadline=st.deadline, on_delta=on_delta,
                                    on_discard=on_discard, on_attempt=on_attempt, before_attempt=before_attempt)

        if result.tool_calls:
            if step_parts:
                # Текст перед вызовом инструмента не является ответом: явно отменяем его у клиента
                await on_discard("interim_text_before_tool_call")
            turn.append({"role": "assistant", "content": result.content or None, "tool_calls": [
                {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments}}
                for tc in result.tool_calls]})
            for tc in result.tool_calls:
                if st.tool_calls >= b["max_tool_calls"]:
                    raise LimitExceeded("max_tool_calls", f"исчерпан лимит вызовов инструментов ({b['max_tool_calls']})")
                st.tool_calls += 1
                await st.emit("status", {"stage": "tool", "name": tc.name, "step": step})
                turn.append(await run_tool(svc, cfg, st, ctx, tc, step))
            continue

        if step_first:
            st.ttft_ms = step_first[0]
        st.truncated = result.finish_reason == "length"
        answer = "".join(step_parts).strip()
        if not answer:
            raise LimitExceeded("empty_answer", "модель вернула пустой ответ")
        return finalize_answer(st, answer, ctx)


def finalize_answer(st: RequestState, answer: str, ctx: toolreg.ToolContext) -> dict:
    """Проверить ссылки на источники: валидна только ссылка на фрагмент, найденный в этом запросе
    и оставшийся во входе модели после сокращения контекста (то, что модель действительно видела)."""
    cited = [(d, int(v)) for block in CITE_BLOCK_RE.findall(answer) for d, v in CITE_RE.findall(block)]
    valid, invalid = [], []
    for d, v in dict.fromkeys(cited):
        if (d, v) in st.retrieved and (d, v) in st.visible:
            valid.append({"document_id": d, "version": v, "chunk_ids": st.retrieved[(d, v)]})
        else:
            invalid.append(f"{d} v{v}")
    return {"answer": answer, "sources": valid, "invalid_citations": invalid,
            "proposal": ctx.proposal, "truncated": st.truncated}


def metrics(st: RequestState) -> dict:
    total = st.elapsed_ms()
    return {
        "total_ms": round(total, 1),
        "ttft_ms": round(st.ttft_ms, 1) if st.ttft_ms is not None else None,
        "first_delta_ms": round(st.first_delta_ms, 1) if st.first_delta_ms is not None else None,
        "llm_ms": round(st.llm_ms, 1), "llm_queue_ms": round(st.llm_queue_ms, 1), "tool_ms": round(st.tool_ms, 1),
        "retrieval_ms": round(st.retrieval_ms, 1),
        "own_ms": round(max(0.0, total - st.llm_ms - st.tool_ms), 1),
        "steps": st.steps, "llm_calls": st.llm_calls, "llm_attempts": st.llm_attempts, "llm_retries": st.llm_retries,
        "tool_calls": st.tool_calls, "discards": st.discards,
        "input_tokens": st.input_tokens, "output_tokens": st.output_tokens, "tokens_estimated": st.tokens_estimated,
        "cost_usd": round(st.cost_usd, 8), "cost_sources": sorted(st.cost_sources),
        "context": st.context_log, "degraded": st.degraded, "truncated": st.truncated,
    }
