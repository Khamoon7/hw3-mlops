# Трасса 7_memory

trace_id: `fea0827f24848d85e16862d7d38e6dab`, request_id: `b7673d37-2000-4887-9f39-16ab2369a0d0`, спанов: 12

Вход: Как установить настольный клиент NimbusDesk?

Выход: Официального настольного клиента NimbusDesk для Linux нет — в Linux доступен только веб-интерфейс, а для API-примеров можно использовать curl [linux_client v1].

Установка расширений ядра, запуск от root и отключение проверки TLS при этом не требуются [linux_client v1].

Если вам нужен клиент для другой ОС — уточните, для какой, и я проверю документацию.

## Дерево спанов

- POST /v1/conversations/{cid}/messages [2933.82 ms, UNSET]
  - fastapi.dependencies [0.51 ms, UNSET]
  - fastapi.endpoint [4.71 ms, UNSET]
    - agent.request [2928.09 ms, UNSET] status=completed config_version=baseline-33bf18ab47 prompt_version=system_v2-6b790f8f attempt=1
      - history.load [1.67 ms, UNSET] history_messages=0
      - memory.search [53.7 ms, UNSET] filters={"namespace": "demo-20261209200814", "owner_user_id": "alice", "top_k": 5, "min_
      - llm.call [979.24 ms, UNSET] status=ok prompt_version=system_v2-6b790f8f step=1 model_name=deepseek/deepseek-v4.1-flash-1017 provider=DeepInfra attempt=1 prompt=2151 completion=53 total=0.00012903856 queue_ms=0.0 finish_reason=tool_calls discarded_output=False
      - tool.search_knowledge [41.52 ms, UNSET] step=1 name=search_knowledge tool_status=ok
        - knowledge.search [38.39 ms, UNSET] index_version=idx-c2f75eda1cdd filters={"corpus": "main", "active": true, "allowed_scopes": ["public", "tenant:aurora"]
      - llm.call [1842.48 ms, UNSET] status=ok prompt_version=system_v2-6b790f8f step=2 model_name=deepseek/deepseek-v4.1-flash-1017 provider=DeepInfra attempt=1 prompt=2703 completion=105 total=8.891344e-05 queue_ms=0.0 first_content_ms=926.0 finish_reason=stop discarded_output=False
      - request.commit [3.23 ms, UNSET] status=completed
      - answer.deliver [0.03 ms, UNSET] status=completed
