# NimbusDesk — MLOps HW3

Агент технической поддержки с RAG, долговременной памятью,
инструментами, потоковой генерацией и подтверждением действий.

## Архитектура

```mermaid
flowchart LR
    CLI --> Agent[Agent API]
    Agent --> LLM[Ollama / Qwen2.5]
    Agent --> Domain[Domain API]
    Agent --> DB[(PostgreSQL + pgvector)]
    Domain --> DB
```

Компоненты:

- Agent API — FastAPI, выбор инструментов и генерация ответа.
- Domain API — получение тарифа, статуса и обращений.
- PostgreSQL + pgvector — данные, векторный индекс,
  история диалогов, память, предложения и трассы.
- Ollama — локальный сервер модели Qwen2.5 3B.
- CLI — взаимодействие пользователя с агентом.

Модель эмбеддингов:
sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2.

Размерность эмбеддингов: 384.

LLM использует структурированный JSON для выбора инструментов
и потоковую генерацию для формирования ответа.
Внешние API-ключи не требуются.

## Запуск из чистого клона

Необходимы Docker, Docker Compose и Python 3.

```bash
python3 tools/init_env.py

docker compose up -d --build

docker compose exec -T db psql -U nimbus -d nimbus < nimbus/storage/schema.sql

docker compose exec ollama ollama pull qwen2.5:3b-instruct-q4_K_M

docker compose run --rm domain python -m nimbus.seed

docker compose run --rm domain python -m nimbus.agent.rag index
```

При первом запуске скачиваются Docker-образы и веса моделей.

Проверка:

```bash
docker compose ps

curl http://localhost:8000/health

curl http://localhost:8001/health

python3 tools/validate_data.py
```

API агента доступен на http://localhost:8000/docs.

## Использование CLI

```bash
python3 tools/chat.py --user alice --config baseline
```

Для candidate:

```bash
python3 tools/chat.py --user alice --config candidate
```

Примеры вопросов:

- Какой максимальный размер файла на тарифе Team?
- Какой у нас фактический тариф?
- Сейчас есть сбой загрузки?
- Покажи обращение T100.
- Подготовь обращение: поиск не находит мой файл.

Команды CLI:

- /remember client_os Linux — сохранить предпочтение;
- /new — начать новый диалог;
- /forget client_os — удалить предпочтение;
- /confirm — подтвердить последнее предложение;
- /exit — выйти.

Повтор команды /confirm не создаёт дубликат обращения.

## RAG

Документы разбиваются на фрагменты и индексируются в pgvector.
Поиск выполняется только по актуальным общедоступным документам.

Импортированные недоверенные заметки фиксируются в трассе,
но исключаются из контекста генерации.

Baseline использует косинусную близость эмбеддингов.

Candidate использует комбинацию векторной близости
и лексического совпадения с весом 0.25.

Конфигурации находятся в conf/retrieval.json.

## Инструменты и память

Инструменты проверяются с помощью Pydantic.
Идентификация пользователя выполняется сервером по Bearer-токену.

Подготовка обращения не создаёт заявку во внешнем сервисе.
Создание возможно только после отдельного вызова подтверждения.

Идентификатор предложения используется как ключ идемпотентности.

Семантическая память хранится в PostgreSQL вместе с эмбеддингами.
Удаление факта одновременно удаляет его вектор.
Поиск памяти ограничивается пользователем и организацией.

## Потоковая выдача и трассировка

POST /chat возвращает SSE-события:

- status — начало запроса;
- sources — найденные документы;
- proposal — предложение о создании обращения;
- delta — фрагмент ответа;
- done — успешное завершение и метрики;
- error — ошибка выполнения.

GET /requests/{request_id} возвращает состояние и трассу запроса
его владельцу.

Ограничение числа инструментов: 5.
Общий таймаут обработки: 180 секунд.

Одновременный запрос в том же диалоге получает HTTP 409.
Для блокировки используются advisory locks PostgreSQL.

## Автоматические тесты

```bash
docker compose run --rm --no-deps \
  -e POSTGRES_DB=nimbus \
  -v "$PWD/tests:/app/tests:ro" \
  agent python -m pytest tests/test_contracts.py -v
```

Тесты проверяют права доступа, валидацию аргументов,
память, подтверждение, восстановление после потери ответа
и конфликт параллельных запросов.

Для автоматических тестов ответы LLM и часть векторных
операций имитируются.

## Оценочные эксперименты

Используется отдельная тестовая БД nimbus_eval.

Создание БД выполняется один раз:

```bash
docker compose exec db psql -U nimbus -d postgres \
  -c "CREATE DATABASE nimbus_eval;"

docker compose exec -T db psql -U nimbus -d nimbus_eval \
  < nimbus/storage/schema.sql

docker compose run --rm --no-deps \
  -e POSTGRES_DB=nimbus_eval \
  domain python -m nimbus.seed

docker compose run --rm --no-deps \
  -e POSTGRES_DB=nimbus_eval \
  domain python -m nimbus.agent.rag index
```

Запуск отдельных тестовых сервисов:

```bash
docker compose run -d --no-deps \
  --name nimbus-eval-domain \
  -e POSTGRES_DB=nimbus_eval \
  domain

docker compose run -d --no-deps \
  --name nimbus-eval-agent \
  -e POSTGRES_DB=nimbus_eval \
  -e DOMAIN_URL=http://nimbus-eval-domain:8001 \
  -p 127.0.0.1:8002:8000 \
  agent
```

Запуск оценки и нагрузки:

```bash
python3 tools/evaluate.py all
```

Раннер восстанавливает состояние тестовой БД перед каждым
сценарием. Основная БД nimbus при этом не очищается.

Сценарии, уже сохранённые в results/eval.jsonl,
пропускаются при повторном запуске оценки.

Для нового независимого эксперимента необходимо предварительно
архивировать предыдущие файлы результатов.

Остановка тестовых сервисов:

```bash
docker rm -f nimbus-eval-agent nimbus-eval-domain
```

## Результаты

- reports/EXPERIMENT_PLAN.md — гипотеза и критерий принятия.
- reports/REPORT.md — итоговый отчёт.
- results/eval.jsonl — результаты оценочных сценариев.
- results/load.jsonl — исходные измерения нагрузки.
- results/load_summary.jsonl — сводные метрики нагрузки.
- results/contracts.txt — результаты регрессионных тестов.
- results/trace_rag.json — пример трассы RAG.

## Ограничения

Используется небольшая локальная языковая модель на CPU.
Это ограничивает скорость генерации и качество выбора инструментов.

Поддерживается один слот генерации Ollama, поэтому параллельные
запросы агента могут ожидать освобождения модели.

## Остановка приложения

```bash
docker compose down
```

Именованные тома сохраняются. Команда docker compose down -v
удаляет данные и веса моделей, поэтому не рекомендуется
для обычной остановки.