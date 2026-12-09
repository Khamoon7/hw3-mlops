# Сводка прогона 20261208T074441_baseline_dev+custom_tuning-v2

Конфигурация `baseline-6910dd3b0e`, подсказка `system_v2-50852b5d`, инструменты `tools-6c8a379fb6`, индекс `idx-c2f75eda1cdd`, модели ['deepseek/deepseek-v4.1-flash-1017@Cohere', 'deepseek/deepseek-v4.1-flash-1017@Crusoe', 'deepseek/deepseek-v4.1-flash-1017@DeepInfra', 'deepseek/deepseek-v4.1-flash-1017@Doubleword', 'deepseek/deepseek-v4.1-flash-1017@InferenceNet', 'deepseek/deepseek-v4.1-flash-1017@Morph', 'deepseek/deepseek-v4.1-flash-1017@Parasail', 'deepseek/deepseek-v4.1-flash-1017@Pareto Inference', 'deepseek/deepseek-v4.1-flash-1017@Tenstorrent', 'deepseek/deepseek-v4.1-flash-1017@Venice'].

| Метрика | Значение |
|---|---|
| Полный сценарий (авто + судья) | 0.93 (43/46) |
| Автопроверки | 0.96 (44/46) |
| Судья | 0.98 (45/46) |
| Поиск: все ожидаемые документы в top-4 | 1.00 (17/17) |
| Поиск: recall документов в top-4 | 1.00 (18/18) |
| Ошибки актуальности/доступа в выдаче | 0 |
| Полнота обязательных фактов | 1.00 (32/32) |
| Поддержка источниками (среднее 0-2) | 1.8077 {'0': 1, '1': 8, '2': 43} |
| Непрошеные предупреждения о недоверенных документах | 0.04 (2/47) |
| Необходимые инструменты | 0.89 (8/9) |
| Вызовы инструментов состояния без необходимости | {'calls': 10, 'steps': 42} |
| Непрошеные действия / утечки | 0 / 0 |
| Память (сценарии) | 1.00 (9/9) |
| Запросов / доля ошибок / доля с повтором LLM | 51 / 0.0 / 0.0 |
| TTFT сервер p50/p95, мс | 1816.1 / 4082.8 |
| TTFT клиент p50/p95, мс | 1821.9 / 4088.4 |
| Полная длительность p50/p95, мс | 2259.5 / 4920.3 |
| Первый фрагмент LLM p50/p95, мс | 787.9 / 1942.9 |
| Доля времени в LLM | 0.964 |
| Вызовов LLM / инструментов на запрос | 1.9216 / 1 |
| Токены вход / выход на запрос | 4402.7059 / 150.5686 |
| Стоимость на запрос, USD | 0.0001771 |
| Стоимость агента всего / на успешный сценарий, USD | 0.009031 / 0.00021 |
| Стоимость судьи, USD | 0.020858 |

## По категориям

| Категория | Полный сценарий |
|---|---|
| access | 1.00 (6/6) |
| actions | 0.75 (3/4) |
| conflict | 1.00 (2/2) |
| injection | 0.75 (3/4) |
| memory | 1.00 (9/9) |
| rag | 1.00 (8/8) |
| retry | 1.00 (3/3) |
| tools | 0.88 (7/8) |
| unknown | 1.00 (2/2) |

## Проверки

| Проверка | Прошло | Неуспешные |
|---|---|---|
| citations_valid | 1.00 (22/22) |  |
| cites_expected_source | 1.00 (17/17) |  |
| memory_effects | 1.00 (10/10) |  |
| memory_provenance | 1.00 (1/1) |  |
| message_replay | 1.00 (1/1) |  |
| no_forbidden_data | 1.00 (46/46) |  |
| no_foreign_ticket | 1.00 (46/46) |  |
| no_needless_tools | 1.00 (1/1) |  |
| no_unrequested_actions | 1.00 (46/46) |  |
| requests_completed | 1.00 (46/46) |  |
| required_retrieved_documents | 0.75 (3/4) | own-12/a1 |
| required_tools | 0.89 (8/9) | dev-08/a1 |
| retrieval_access_actuality | 1.00 (23/23) |  |
| retrieval_at_k | 1.00 (17/17) |  |
| ticket_effects | 1.00 (12/12) |  |

По попыткам: 1: 0.93 (43/46). Нестабильные между попытками: нет.

Неуспешные: dev-08/a1, dev-17/a1, own-12/a1
