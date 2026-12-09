# Трасса 6_after_clock_fix

trace_id: `55b0acdc46b6d09ebea61b5879436285`, request_id: `cad08e09-9743-449e-ad88-c7b097db6d1f`, спанов: 11

Вход: Сколько дней хранится корзина на Team?

Выход: На тарифе Team корзина хранит удалённые файлы 30 дней. После этого срока восстановление средствами NimbusDesk недоступно; ручная окончательная очистка удаляет возможность восстановления раньше срока [deleted_retention v2].

Учтите: это общее правило тарифа. Ваш текущий тариф организации можно проверить отдельно — скажите, если нужно.

## Дерево спанов

- POST /v1/conversations/{cid}/messages [2320.09 ms, UNSET]
  - fastapi.dependencies [0.52 ms, UNSET]
  - fastapi.endpoint [6.7 ms, UNSET]
    - agent.request [2311.91 ms, UNSET] status=completed config_version=baseline-8d7760d2c6 prompt_version=system_v1-ed7a4d69 attempt=1
      - history.load [1.47 ms, UNSET] history_messages=0
      - memory.search [52.5 ms, UNSET] filters={"namespace": "main", "owner_user_id": "alice", "top_k": 3, "min_score": 0.75}
      - llm.call [1003.64 ms, UNSET] status=ok prompt_version=system_v1-ed7a4d69 step=1 model_name=deepseek/deepseek-v4.1-flash-1017 provider=Cohere attempt=1 prompt=1871 completion=49 total=2.1265e-05 queue_ms=0.0 finish_reason=tool_calls discarded_output=False
      - tool.search_knowledge [44.91 ms, UNSET] step=1 name=search_knowledge tool_status=ok
        - knowledge.search [0.11 ms, UNSET] index_version=idx-c2f75eda1cdd filters={"corpus": "main", "active": true, "allowed_scopes": ["public", "tenant:aurora"]
      - llm.call [1198.2 ms, UNSET] status=ok prompt_version=system_v1-ed7a4d69 step=2 model_name=deepseek/deepseek-v4.1-flash-1017 provider=Cohere attempt=1 prompt=2494 completion=95 total=3.452e-05 queue_ms=0.0 first_content_ms=612.4 finish_reason=stop discarded_output=False
      - request.commit [4.08 ms, UNSET] status=completed
