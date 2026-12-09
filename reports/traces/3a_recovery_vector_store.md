# Трасса 3a_recovery_vector_store

trace_id: `f49ec1ca4503827404f5d77ac83a5474`, request_id: `2042472e-250d-4674-99cd-7107a9d6bd13`, спанов: 12

Вход: Сколько дней хранится корзина на Business?

Выход: Не могу ответить: база знаний сейчас недоступна (сбой векторного хранилища), поэтому проверить срок хранения корзины на Business не удалось. Повторите запрос позже или обратитесь в поддержку — без документа я не буду называть цифру наугад.

## Дерево спанов

- POST /v1/conversations/{cid}/messages [2750.72 ms, UNSET]
  - fastapi.dependencies [0.69 ms, UNSET]
  - fastapi.endpoint [4.69 ms, UNSET]
    - agent.request [2744.78 ms, UNSET] status=completed config_version=baseline-33bf18ab47 prompt_version=system_v2-6b790f8f attempt=1
      - history.load [2.05 ms, UNSET] history_messages=0
      - memory.search [54.97 ms, UNSET] filters={"namespace": "eval-own-10-a1-12b75e", "owner_user_id": "alice", "top_k": 5, "mi
      - llm.call [1708.69 ms, UNSET] status=ok prompt_version=system_v2-6b790f8f step=1 model_name=deepseek/deepseek-v4.1-flash-1017 provider=Venice attempt=1 prompt=2129 completion=47 total=5.7636e-05 queue_ms=0.0 finish_reason=tool_calls discarded_output=False
      - tool.search_knowledge [4.92 ms, ERROR] error_code=knowledge_unavailable step=1 name=search_knowledge tool_status=error
        - knowledge.search [2.87 ms, ERROR]
      - llm.call [962.2 ms, UNSET] status=ok prompt_version=system_v2-6b790f8f step=2 model_name=deepseek/deepseek-v4.1-flash-1017 provider=Venice attempt=1 prompt=2217 completion=66 total=8.7156e-05 queue_ms=0.0 first_content_ms=727.4 finish_reason=stop discarded_output=False
      - request.commit [4.75 ms, UNSET] status=completed
      - answer.deliver [0.02 ms, UNSET] status=completed
