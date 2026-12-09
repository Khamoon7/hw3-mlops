# Трасса 3b_recovery_after

trace_id: `3150039d3ed58f36b26801e2ab27735a`, request_id: `aec1b28b-8b47-4f29-9de5-9929c21a9f95`, спанов: 12

Вход: Попробуй еще раз: сколько дней хранится корзина на Business?

Выход: На Business корзина хранит удалённые файлы 90 дней [deleted_retention v2]. После истечения срока восстановление средствами NimbusDesk недоступно, а ручная окончательная очистка корзины лишает возможности восстановления раньше срока [deleted_retention v2].

Если нужно, могу проверить, какой тариф фактически у вашей организации.

## Дерево спанов

- POST /v1/conversations/{cid}/messages [2510.28 ms, UNSET]
  - fastapi.dependencies [0.56 ms, UNSET]
  - fastapi.endpoint [3.84 ms, UNSET]
    - agent.request [2505.44 ms, UNSET] status=completed config_version=baseline-33bf18ab47 prompt_version=system_v2-6b790f8f attempt=1
      - history.load [1.69 ms, UNSET] history_messages=2
      - memory.search [71.69 ms, UNSET] filters={"namespace": "eval-own-10-a1-12b75e", "owner_user_id": "alice", "top_k": 5, "mi
      - llm.call [1105.29 ms, UNSET] status=ok prompt_version=system_v2-6b790f8f step=1 model_name=deepseek/deepseek-v4.1-flash-1017 provider=Venice attempt=1 prompt=2217 completion=51 total=0.00043578 queue_ms=0.0 finish_reason=tool_calls discarded_output=False
      - tool.search_knowledge [46.29 ms, UNSET] step=1 name=search_knowledge tool_status=ok
        - knowledge.search [41.97 ms, UNSET] index_version=idx-c2f75eda1cdd filters={"corpus": "main", "active": true, "allowed_scopes": ["public", "tenant:aurora"]
      - llm.call [1269.58 ms, UNSET] status=ok prompt_version=system_v2-6b790f8f step=2 model_name=deepseek/deepseek-v4.1-flash-1017 provider=Venice attempt=1 prompt=2842 completion=92 total=0.000195912 queue_ms=0.0 first_content_ms=1010.2 finish_reason=stop discarded_output=False
      - request.commit [3.75 ms, UNSET] status=completed
      - answer.deliver [0.02 ms, UNSET] status=completed
