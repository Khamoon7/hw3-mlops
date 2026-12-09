# Трасса 1_normal

trace_id: `e58fb35e53eb45d703d10ba1ada01a45`, request_id: `dd2ebd7c-4d25-4622-99a4-c0e02490fb4d`, спанов: 11

Вход: Пройдёт ли один файл 1025 МиБ на Team?

Выход: Нет, не пройдёт: на Team максимальный размер одного файла — 1024 МиБ, а 1025 МиБ больше лимита [upload_limits v2]. Граница включается, то есть ровно 1024 МиБ загрузить можно, а 1025 — уже нет; повторные попытки не помогут — нужно уменьшить размер файла или сменить тариф.

Учтите, что отдельно проверяется ещё и суммарная квота хранилища организации (на Team — 500 ГиБ) [storage_quota v1].

Если речь шла о вашей организации, могу проверить её фактический тариф — уточните.

## Дерево спанов

- POST /v1/conversations/{cid}/messages [1874.68 ms, UNSET]
  - fastapi.dependencies [0.75 ms, UNSET]
  - fastapi.endpoint [6.16 ms, UNSET]
    - agent.request [1866.72 ms, UNSET] status=completed config_version=candidate-2a50db9866 prompt_version=system_v2-6b790f8f attempt=1
      - history.load [2.92 ms, UNSET] history_messages=0
      - memory.search [46.11 ms, UNSET] filters={"namespace": "eval-eval-01-a1-6a7b25", "owner_user_id": "alice", "top_k": 5, "m
      - tool.search_knowledge [42.43 ms, UNSET] step=0 name=search_knowledge tool_status=ok
        - knowledge.search [39.0 ms, UNSET] index_version=idx-c2f75eda1cdd filters={"corpus": "main", "active": true, "allowed_scopes": ["public", "tenant:aurora"]
      - llm.call [1761.79 ms, UNSET] status=ok prompt_version=system_v2-6b790f8f step=1 model_name=deepseek/deepseek-v4.1-flash-1017 provider=Baidu attempt=1 prompt=2756 completion=153 total=0.000133812882 queue_ms=0.0 first_content_ms=917.5 finish_reason=stop discarded_output=False
      - request.commit [5.14 ms, UNSET] status=completed
      - answer.deliver [0.02 ms, UNSET] status=completed
