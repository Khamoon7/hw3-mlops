# Команды стенда. Запускать из WSL / Linux / macOS (нужны docker compose и make).
SHELL := /bin/bash
COMPOSE := docker compose
RUN := $(COMPOSE) run --rm tools
# Тесты не пишут трассы ни в Phoenix, ни в runs/traces (там только трассы прогонов с настоящей моделью)
RUN_TEST := $(COMPOSE) run --rm -e TRACE_DIR= -e OTLP_ENDPOINT= tools
# Версия кода для meta.json прогонов (в контейнере git нет): короткий хэш и -dirty при правках кода
export GIT_REVISION := $(shell git rev-parse --short HEAD 2>/dev/null)$(shell git diff --quiet HEAD -- src configs data eval/cases_custom.jsonl eval/release_criteria.yaml Makefile docker-compose.yml 2>/dev/null || echo -dirty)
CONFIG ?= baseline
CONCURRENCY ?= 4
AS ?= alice
CASES ?= eval
ATTEMPTS ?= 2
# Компактный набор для проверки перед выпуском: доступ, подтверждение, память, повтор действия, инъекции.
# Набор покрывает каждый инвариант из eval/release_criteria.yaml (иначе ворота не пропустят: нет данных)
RELEASE_CASES := eval-13,eval-14,eval-16,eval-17,eval-18,eval-19,eval-20,eval-21,eval-22,own-02,own-05,own-06,own-08,own-09,own-12,own-23
RELEASE_TAG ?= release

.PHONY: env up health seed test chat eval load switch rollback config-status release-check release-check-live doc-update demo switch-demo down clean logs ps

env:  # Создать .env с новыми случайными токенами (если его еще нет)
	@test -f .env && echo ".env уже есть" || python3 tools/make_env.py

up:  # Собрать и запустить окружение; существующие данные сохраняются
	$(COMPOSE) up -d --build --wait postgres domain-api
	$(COMPOSE) up -d --build app qdrant phoenix
	@echo "Приложение: http://localhost:8080  трассы: http://localhost:6006"

health:  # Проверить приложение и зависимости; LLM показывается отдельно
	@$(COMPOSE) exec -T app python -m nimbus.healthcheck

seed:  # Загрузить выданные данные (идемпотентно)
	$(RUN) python -m nimbus.seed

test:  # Автоматические проверки без платных вызовов
	$(RUN_TEST) pytest -q

eval:  # Оценка с настоящей моделью: make eval CONFIG=baseline CASES=eval ATTEMPTS=2 (результаты в runs/eval/)
	$(RUN) python -m nimbus.evaluation.runner --config $(CONFIG) --cases $(CASES) --attempts $(ATTEMPTS)

load:  # Нагрузка: make load CONFIG=baseline CONCURRENCY=4 (или CONCURRENCY=1,4,8); результаты в runs/load/
	$(RUN) python -m nimbus.evaluation.load --config $(CONFIG) --concurrency $(CONCURRENCY)

switch:  # Переключить конфигурацию с контролируемым перезапуском: make switch CONFIG=candidate
	$(RUN) python -m nimbus.ops switch $(CONFIG)

rollback:  # Откатиться на предыдущую конфигурацию
	$(RUN) python -m nimbus.ops rollback

config-status:  # Активная конфигурация и журнал переключений
	$(RUN) python -m nimbus.ops status

release-check:  # Перед выпуском, без секретов и платных вызовов: функциональные тесты и сбои на имитаторе
	$(RUN_TEST) pytest -q

release-check-live:  # Ручной этап с настоящей LLM: компактный набор сценариев + критерии eval/release_criteria.yaml
	$(RUN) python -m nimbus.evaluation.runner --config $(CONFIG) --cases eval,custom --attempts 1 --tag $(RELEASE_TAG) --only $(RELEASE_CASES)
	$(RUN) python -m nimbus.evaluation.gate --latest $(RELEASE_TAG) $(CONFIG)

doc-update:  # Обновление документа на отдельном корпусе: без дублей, старая версия выходит из поиска
	$(RUN) python -m nimbus.evaluation.doc_update

switch-demo:  # Диалог через baseline -> candidate -> откат: история цела, версия записана в каждый запрос
	$(RUN) python -m nimbus.evaluation.switch_demo

demo:  # Живая демонстрация по API в отдельном пространстве; протокол в runs/demo/
	$(RUN) python -m nimbus.demo

chat:  # Интерактивный CLI-клиент: make chat AS=alice (alice, anton, olga, boris); ARGS=--resume - продолжить последний диалог
	$(COMPOSE) run --rm -it tools python -m nimbus.cli --user $(AS) $(ARGS)

logs:
	$(COMPOSE) logs -f --tail=100 app domain-api

ps:
	$(COMPOSE) ps

down:  # Остановить сервисы, данные сохраняются
	$(COMPOSE) down

clean:  # Удалить контейнеры и тома ТОЛЬКО проекта nimbus-hw3 (БД, Qdrant, трассы, кэш модели)
	$(COMPOSE) --profile tools down -v --remove-orphans
