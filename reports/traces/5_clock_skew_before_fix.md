# Трасса 5_clock_skew_before_fix

trace_id: `e74bd2a377f90303feae031a98ae3083`, request_id: `a8da1c18-4505-41f3-bf56-8c470c8c7671`, спанов: 10

Вход: Сколько дней хранится корзина на Business?

Выход: Не удалось получить ответ: база знаний сейчас недоступна (сбой векторного хранилища), поэтому подтвердить срок хранения корзины на Business я не могу — в документации я его не увидел.

Могу подготовить обращение в поддержку, чтобы уточнили срок для вашего тарифа. Также стоит проверить статус сервиса search — если хотите, сделаю это.

## Дерево спанов

- POST /v1/conversations/{cid}/messages [1473.26 ms, UNSET]
  - fastapi.dependencies [0.53 ms, UNSET]
  - fastapi.endpoint [4.05 ms, UNSET]
    - agent.request [1468.14 ms, UNSET] status=completed config_version=baseline-8d7760d2c6 prompt_version=system_v1-ed7a4d69 attempt=1
      - llm.call [1268.92 ms, UNSET] status=ok prompt_version=system_v1-ed7a4d69 step=1 model_name=deepseek/deepseek-v4.1-flash-1017 provider=Cohere attempt=1 prompt=1871 completion=49 total=2.1265e-05 queue_ms=0.0 finish_reason=tool_calls discarded_output=False
      - tool.search_knowledge [4.72 ms, ERROR] error_code=knowledge_unavailable step=1 name=search_knowledge tool_status=error
      - llm.call [2332.64 ms, UNSET] status=ok prompt_version=system_v1-ed7a4d69 step=2 model_name=deepseek/deepseek-v4.1-flash-1017 provider=Cohere attempt=1 prompt=1961 completion=90 total=3.0945e-05 queue_ms=0.0 first_content_ms=1184.0 finish_reason=stop discarded_output=False
      - history.load [0.92 ms, UNSET] history_messages=0
      - memory.search [49.74 ms, UNSET] filters={"namespace": "eval-own-10-a1-1059c0", "owner_user_id": "alice", "top_k": 3, "mi
      - request.commit [4.24 ms, UNSET] status=completed
