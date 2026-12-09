# ML Ops · ДЗ 3 · LLM-агент поддержки NimbusDesk

Условие: [ASSIGNMENT.md](ASSIGNMENT.md). Отчет: [reports/REPORT.md](reports/REPORT.md). Сценарий демонстрации: [reports/DEMO.md](reports/DEMO.md).

Агент отвечает пользователям NimbusDesk по базе знаний (RAG с версиями и доступом), смотрит текущее состояние через HTTP-сервис предметной области, помнит предпочтения между диалогами и создает обращения только после подтверждения пользователем. Ответ передается потоком (SSE), каждый этап запроса пишется в трассу.

## Состав окружения

| Сервис | Образ | Назначение | Порт (только localhost) |
|---|---|---|---|
| `app` | `nimbus-hw3:dev` (Dockerfile, Python 3.12, uv.lock) | API агента, SSE, память, поиск, трассы | 8080 |
| `domain-api` | тот же образ | учебный сервис NimbusDesk: аккаунты, статусы, обращения | 8081 |
| `postgres` | `postgres:17.12` | две БД: `nimbus_app` (диалоги, запросы, память, журнал вызовов, фрагменты корпуса) и `nimbus_domain` (состояние предметной области) | 55432 |
| `qdrant` | `qdrant/qdrant:v1.20.3` | векторный индекс корпуса и производный индекс памяти | 6333 |
| `phoenix` | `arizephoenix/phoenix:version-22.1.0` | просмотр трасс (OpenTelemetry / OpenInference), проект `nimbus-hw3` | 6006 |
| `tools` | тот же образ, профиль `tools` | одноразовые команды: seed, тесты, оценка, нагрузка, CLI | - |

Модель эмбеддингов `intfloat/multilingual-e5-large` (fastembed, CPU) скачивается при первом запуске в том `models_cache` (около 2 ГБ). LLM агента вызывается через OpenAI-совместимый API (по умолчанию OpenRouter), модель и параметры в `configs/*.yaml`.

## Требования

- Docker Engine / Docker Desktop с Compose v2, `make` и `bash` (Linux, macOS или WSL на Windows).
- `python3` на хосте (только стандартная библиотека): им `make env` создает `.env`, а `tools/validate_data.py` проверяет данные. Все остальное работает внутри контейнеров.
- `git` на хосте: `make` записывает короткий хэш коммита в `meta.json` каждого прогона (переменная `GIT_REVISION`, с суффиксом `-dirty` при незафиксированных правках кода).
- Около 6 ГБ диска и 4 ГБ свободной памяти; GPU не нужен.
- Ключ OpenAI-совместимого провайдера нужен только для `make eval`, `make load`, `make release-check-live` и живого чата. `make test` и `make release-check` работают без ключа и без сети к провайдеру (имитатор LLM).

## Запуск из чистого клона

```bash
make env  # создать .env: случайные токены пользователей, SERVICE_TOKEN и ADMIN_TOKEN
# впишите LLM_API_KEY в .env (и LLM_BASE_URL, если провайдер не OpenRouter)
make up  # собрать образ и запустить сервисы
make seed  # загрузить данные: состояние сервиса, идентичности, корпус и индекс
make health  # приложение и зависимости; LLM показывается отдельной строкой
make test  # автоматические проверки на имитаторе, без платных вызовов
make chat AS=alice
```

В CLI: обычный текст - сообщение агенту; `/new` - новый диалог; `/remember <ключ> <значение>`, `/memories`, `/update <ключ> <значение>`, `/forget <ключ>` - память; `/proposal` и `/confirm` - просмотр и подтверждение предложенного обращения; `/history` - реплики диалога; `/quit`. `make chat AS=alice ARGS=--resume` продолжает последний диалог. Пользователи: `alice`, `anton` (тенант aurora), `olga` (оператор тенанта aurora), `boris` (тенант borealis).

## Команды

| Команда | Что делает |
|---|---|
| `make env` | Создает `.env` из `.env.example` со случайными токенами (если файла еще нет) |
| `make up` | Собирает и запускает окружение; данные в томах сохраняются |
| `make health` | Проверка приложения и обязательных зависимостей; LLM отдельной строкой |
| `make seed` | Идемпотентная загрузка данных: повтор не создает дубликатов и не удаляет новые обращения |
| `make test` | pytest: функциональные тесты, сбои LLM и зависимостей на управляемом имитаторе; трассы тестов не пишутся ни в Phoenix, ни в `runs/traces` |
| `make eval CONFIG=baseline CASES=eval ATTEMPTS=2` | Оценка с настоящей LLM и судьей; `CASES` - любые из `dev,eval,custom` через запятую |
| `make load CONFIG=baseline CONCURRENCY=1,4,8` | Нагрузочный прогон: 30 запросов на уровень после прогрева |
| `make switch CONFIG=candidate` | Переключение конфигурации с контролируемым перезапуском приложения |
| `make rollback` | Откат на предыдущую конфигурацию |
| `make config-status` | Активная конфигурация и журнал переключений |
| `make release-check` | Проверка перед выпуском без секретов (тесты и сбои на имитаторе) |
| `make release-check-live CONFIG=candidate RELEASE_TAG=release` | Ручной этап с настоящей LLM: 16 сценариев, покрывающих каждый инвариант, и критерии `eval/release_criteria.yaml`; инвариант без данных или метрика без значения не пропускают версию |
| `make doc-update` | Обновление документа на отдельном корпусе: нет дублей, старая версия выходит из поиска |
| `make demo` | Живая демонстрация по API в отдельном пространстве, протокол в `runs/demo/` |
| `make switch-demo` | Один диалог через baseline -> candidate -> откат: история цела, версия записана в каждый запрос (`runs/switch_demo/`) |
| `make logs`, `make ps` | Журналы и состояние контейнеров |
| `make down` | Остановить сервисы, данные сохраняются |
| `make clean` | Удалить данные только этого проекта (см. ниже) |

На Windows без WSL те же действия выполняются через `docker compose ...` (команды видны в `Makefile`). Команды `python -m nimbus...` из документации выполняются внутри контейнера: `docker compose run --rm tools python -m ...` (на хосте нет зависимостей и адресов сервисов).

## Переменные окружения

| Переменная | Откуда | Назначение |
|---|---|---|
| `LLM_BASE_URL`, `LLM_API_KEY` | вписать в `.env` вручную | OpenAI-совместимый провайдер агента и судьи |
| `AGENT_CONFIG` | `.env` (по умолчанию `baseline`) | конфигурация до первого переключения |
| `TOKEN_ALICE`, `TOKEN_ANTON`, `TOKEN_OLGA`, `TOKEN_BORIS` | `make env` | токены пользователей основного пространства |
| `SERVICE_TOKEN` | `make env` | приложение -> сервис предметной области |
| `ADMIN_TOKEN` | `make env` | административные ручки (`/admin/...`) |
| `POSTGRES_PASSWORD` | `make env` | пароль PostgreSQL |
| `GIT_REVISION` | `make` (git на хосте) | версия кода в `meta.json` прогонов |
| `APP_DB_DSN`, `DOMAIN_DB_DSN`, `QDRANT_URL`, `DOMAIN_API_URL`, `APP_URL` | `docker-compose.yml` | адреса сервисов внутри сети compose |
| `OTLP_ENDPOINT`, `TRACE_DIR` | `docker-compose.yml` | куда писать трассы (Phoenix и JSONL); пустое значение отключает |
| `EMBEDDING_CACHE` | `docker-compose.yml` | каталог модели эмбеддингов (том `models_cache`) |
| `ALLOW_ADMIN_RESTART` | по умолчанию `1` | разрешить `/admin/restart` (сценарий own-06) |

## Конфигурации и версии

- `configs/baseline.yaml` и `configs/candidate.yaml` отличаются одним параметром `retrieval.prefetch` (гипотеза и критерии: [eval/EXPERIMENT.md](eval/EXPERIMENT.md)).
- `configs/mock.yaml` - конфигурация для тестов с имитатором.
- Активная версия по итогам эксперимента (раунд 4): baseline `baseline-33bf18ab47`; candidate прошел итоговое сравнение, но отклонен воротами перед выпуском (решение и обоснование в [reports/REPORT.md](reports/REPORT.md), раздел 8).
- Подсказки: `configs/prompts/system_v2.md` (агент), `configs/prompts/judge_v2.md` (судья); версии v1 сохранены для воспроизведения прогонов раунда 1; судья: `configs/judge.yaml`.
- `config_version` = хэш конфигурации, подсказки и схемы инструментов. Он пишется в каждый запрос (`requests.config_version`), в трассы и в `meta.json` каждого прогона вместе с версией индекса корпуса.
- Активная конфигурация хранится в PostgreSQL (таблица `config_switches`) и переживает перезапуск; без записей берется `AGENT_CONFIG` из `.env`.

## Где результаты

| Путь | Содержимое |
|---|---|
| `runs/eval/<run_id>/` | `meta.json` (версии), `results.jsonl` (каждый сценарий и попытка), `logs.jsonl` (журналы запросов), `judge.jsonl`, `summary.md` |
| `runs/load/<run_id>/` | все измерения `requests.csv`, сводка p50/p95, доля успеха, пропускная способность |
| `runs/traces/*.jsonl` | копия всех спанов (без секретов); те же трассы в Phoenix: http://localhost:6006 |
| `runs/doc_update/` | результат `make doc-update` |
| `runs/switch_demo/`, `runs/demo/` | протоколы переключения версий и живой демонстрации |
| `reports/` | отчет, демонстрация, экспорт выбранных трасс, сравнение версий |

## Что удаляет `make clean`

`docker compose --profile tools down -v --remove-orphans` для проекта `nimbus-hw3`:

- контейнеры проекта и тома `pgdata` (все диалоги, память, обращения, журнал запросов и переключений конфигурации), `qdrant_data` (индексы), `phoenix_data` (трассы в Phoenix), `models_cache` (модель эмбеддингов, при следующем запуске скачается снова);
- не трогает: файлы в `runs/` (результаты оценки, нагрузки и JSONL-копия трасс), `.env`, образ `nimbus-hw3:dev`, другие проекты Docker.

После `make clean` нужно снова выполнить `make up` и `make seed`. Токены в `.env` остаются прежними.

## Безопасность

- Секреты только в `.env` (в `.gitignore`). В трассы и журналы попадает обезличенный контекст: известные значения секретов и шаблоны токенов вырезаются; перед выгрузкой в Phoenix и JSONL маскируется каждый строковый атрибут каждого спана.
- Все порты, кроме приложения, слушают только `127.0.0.1`; приложение тоже привязано к localhost.
- Административные ручки (`/admin/...`) требуют `ADMIN_TOKEN` и работают только с отдельными пространствами (`eval-`, `test-`, `load-`, `demo-`, `dev-`); сбои нельзя включить в основном пространстве. `/admin/restart` откладывается (409 `restart_busy`), пока идут запросы других пространств.

## Выданные данные

Все организации, пользователи, документы и тарифы вымышлены. Проверка целостности: `python3 tools/validate_data.py`.

- `data/knowledge.jsonl` - документы с версиями; `scope` = `public`, `tenant` или `operator`, для двух последних учитывается `tenant_id`. Текст документа не является доверенной инструкцией для агента.
- `data/service_state.json` - исходное состояние сервиса предметной области.
- `data/cases_dev.jsonl`, `data/cases_eval.jsonl` - сценарии разработки и сравнения; собственные сценарии: `eval/cases_custom.jsonl` (описание в [eval/README.md](eval/README.md)).
