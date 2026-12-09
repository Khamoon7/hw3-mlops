# Трасса 4_cancel

trace_id: `2a9dae32db897da4079450ba8b183e07`, request_id: `e5d7bd16-fea7-4c9c-a116-fa8a60dad8b4`, спанов: 14

Вход: Подробно, по пунктам, расскажи про лимиты загрузки файлов на всех тарифах и проверь, работает ли сейчас загрузка у нас.

Выход: 

## Дерево спанов

- POST /v1/conversations/{cid}/messages [3154.52 ms, UNSET]
  - fastapi.dependencies [0.51 ms, UNSET]
  - fastapi.endpoint [6.11 ms, UNSET]
    - agent.request [3146.7 ms, ERROR] status=cancelled error_code=user_cancelled config_version=baseline-33bf18ab47 prompt_version=system_v2-6b790f8f attempt=1
      - history.load [2.98 ms, UNSET] history_messages=0
      - memory.search [128.63 ms, UNSET] filters={"namespace": "demo-cancel-91cbcb", "owner_user_id": "alice", "top_k": 5, "min_s
      - llm.call [1888.43 ms, UNSET] status=ok prompt_version=system_v2-6b790f8f step=1 model_name=deepseek/deepseek-v4.1-flash-1017 provider=Cohere attempt=1 prompt=2146 completion=93 total=3.464e-05 queue_ms=0.0 finish_reason=tool_calls discarded_output=False
      - tool.search_knowledge [57.7 ms, UNSET] step=1 name=search_knowledge tool_status=ok
        - knowledge.search [54.42 ms, UNSET] index_version=idx-c2f75eda1cdd filters={"corpus": "main", "active": true, "allowed_scopes": ["public", "tenant:aurora"]
      - tool.get_service_status [8.67 ms, UNSET] step=1 name=get_service_status tool_status=ok
      - tool.get_account [3.18 ms, UNSET] step=1 name=get_account tool_status=ok
      - llm.call [1038.18 ms, ERROR] status=cancelled prompt_version=system_v2-6b790f8f step=2 model_name=deepseek/deepseek-v4.1-flash-1017 provider=unknown attempt=1 queue_ms=0.0 discarded_output=True
      - request.commit [5.21 ms, UNSET] status=cancelled
      - answer.deliver [0.02 ms, UNSET] status=cancelled
