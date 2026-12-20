# GEMINI.md — Pulse & Gemini Argon Context

## graphify

This project has a knowledge graph at `graphify-out/` with god nodes, community structure, and cross-file relationships.

Rules:
- When `graphify-out/graph.json` exists, run `graphify query "<question>"` before your first grep, search or source-file read for a codebase question, and put this rule in every subagent prompt that explores code. Read raw files only for lines the graph or an earlier read already located. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. These return a scoped subgraph, usually much smaller than `GRAPH_REPORT.md` or raw grep output.
- If `graphify-out/wiki/index.md` exists, use it for broad navigation instead of raw source browsing.
- Read `graphify-out/GRAPH_REPORT.md` only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).
- A committed `graphify-out/graph.json` is rewritten whole on every build, so a large diff to it in a pull request is expected. Do not flag it as churn or suggest skipping the graph rebuild or its hooks.

---

# Резюме системы Pulse (System Architecture & Operational Guide)

**Pulse** — автономная self-hosted платформа для контент-команд и редакторов каналов. Она автоматически мониторит источники по тематике проекта, кластеризует новости и статьи, оценивает их вес и интересность, генерирует посты через LLM и публикует их в соцсети (Telegram, VKontakte, Discord, Webhook).

---

## 1. Технологический стек

- **Backend**: Python 3.12, FastAPI, `asyncpg` (пул соединений PostgreSQL), Pydantic v2 / `pydantic-settings`, Argon2id (`argon2-cffi` для авторизации), `httpx` (с кастомным SSRF-safe транспортом).
- **База данных & Очереди**: PostgreSQL 16 + `pgvector` (хранение векторов эмбеддингов). Очередь задач реализована на транзакциях БД (`FOR UPDATE SKIP LOCKED`) и системных событиях (`LISTEN/NOTIFY`), без внешнего брокера (Redis/RabbitMQ не требуются).
- **Векторные эмбеддинги & ИИ**: 
  - Эмбеддинги: `bge-m3` через локальный Ollama (`http://ollama:11434/v1`) или внешний endpoint.
  - Генерация текстов (LLM): любой OpenAI-совместимый API (Groq, vLLM, OpenAI, локальные модели) или `stub` провайдер (для тестов и работы без LLM).
- **Frontend**: React 19, TypeScript (strict), Vite 8, Tailwind CSS v4.3+ (`@tailwindcss/vite`), TanStack Query. Дизайн-система — **Nothing UI** (глубокий монохром `#0a0a0a`, hairline-границы `#262626`, точечные индикаторы, акцент Nothing Red `#d71921`).
- **Desktop**: Electron-приложение для Windows, упаковывающее Docker-стек.
- **TikTok-бот**: Автономный микросервис (`tiktok-bot/`) на Python + headless Chromium для превращения постов Telegram в вертикальные видеоролики (9:16) и отправки во «Входящие» TikTok через TikTok Content Posting API.

---

## 2. Конвейер обработки данных (Pipeline)

Конвейер запускается по расписанию в `backend/app/worker.py` (или через API) и защищен распределенной блокировкой `db.advisory_lock(AdvisoryLock.PROJECT_PIPELINE, project_id)`:

```mermaid
flowchart LR
    A[Источники: RSS / YouTube / Reddit / SearXNG / TG] --> B[Ingest & Article Enrichment]
    B --> MH[MinHash LSH Дедупликация]
    MH --> EMB[Эмбеддинги bge-m3]
    EMB --> CLUST[Online Cosine Кластеризация]
    CLUST --> SCORE[Скоринг NWS & Оценка интересности LLM]
    SCORE --> GEN[Генерация постов LLM]
    GEN --> GATE{Эвристические проверки}
    GATE -->|Auto mode| PUB[Публикация: TG / VK / Discord / Webhook]
    GATE -->|Review mode| REV[Ревью редактора в веб-интерфейсе]
```

1. **Сбор (Ingest)** (`backend/app/pipeline/ingest.py`, `connectors/`):
   - Коннекторы: RSS/Atom, Google News RSS, YouTube (метаданные + расшифровка субтитров), Reddit, SearXNG (веб-поиск), произвольные сайты без RSS, публичные Telegram-каналы.
   - Обогащение полным текстом (`enrich_articles`) с защитой от блокировок.
2. **MinHash-дедупликация** (`backend/app/pipeline/minhash.py`):
   - 3-граммный шинглинг, 128 хэш-функций и LSH-индекс.
   - Отсекает лексические дубликаты и перепечатки *до* отправки в нейросетевую модель эмбеддингов.
3. **Эмбеддинги и Кластеризация** (`clustering_core.py`, `process.py`):
   - Инкрементальная онлайн-кластеризация по косинусному сходству (`OnlineClusterer`).
   - При смене модели эмбеддингов автоматически выполняет пересчет векторного пространства (`ensure_embedding_space`).
4. **Скоринг и рейтинг интересности** (`scoring.py`, `interest.py`):
   - **NWS (News Weight Score)**: взвешенная сумма соответствия тематике проекта (`_topic_fit`), охвата источников (`coverage`), свежести (`freshness`), темпа поступления новостей (`velocity`) и глубины (`depth`).
   - **Оценка интересности (Interest Rating)**: LLM оценивает сюжеты по шкале 1–10. Топовые сюжеты могут мгновенно отправляться в генерацию (`queue_instant`).
5. **Генерация постов** (`generate.py`, `providers.py`):
   - Адаптация формата под контент (новостной дайджест нескольких источников, обзор видео, разбор статьи, краткий пересказ).
   - Формирование цитат и ссылок на первоисточники `[1]`, `[2]`.
   - Подбор и проксирование медиа (`images.py`).
6. **Автопроверки и публикация** (`process.py`, `publisher.py`):
   - Эвристический контроль (отсутствие галлюцинаций в номерах источников, корректность разметки, длина).
   - Публикация в соответствии с режимом канала: ручное одобрение, полуавтомат или полная автопубликация.
   - Каналы: Telegram (`aiogram`/Bot API), VKontakte, Discord (webhooks), кастомные HMAC-подписанные Webhook.

---

## 3. Ключевые узлы и структура репозитория

### Топовые узлы графа вызовов (Graphify God Nodes)
- `backend/app/db.py`: `fetchone()`, `execute()`, `fetchall()`, `open_pool()`, `advisory_lock()` — ядро доступа к PostgreSQL.
- `backend/app/config.py`: `get_settings()` / `Settings` — синглтон конфигурации из переменных окружения.
- `backend/app/pipeline/process.py`: `process_project()` — координатор полного пайплайна проекта.
- `backend/app/pipeline/generate.py`: `run_generation()` — движок генерации текстов через провайдеры.
- `backend/app/publisher.py`: `publish_draft()` — мультиплатформенная отправка контента.
- `web/src/pages/`: `Overview.tsx`, `Trends.tsx` (Сюжеты), `Drafts.tsx` (Черновики/Посты), `Sources.tsx` (Источники).
- `web/src/components/ui.tsx`: базовые компоненты Nothing UI (`Button`, `Badge`, `Toggle`, `Tabs`, `Dialog`, `Drawer`, `Spinner`).

### Структура каталогов
```text
pulse/
├── backend/
│   ├── app/
│   │   ├── api/             # FastAPI роутеры (auth, channels, content, projects, sources, system, stats)
│   │   ├── pipeline/        # Ingest, MinHash, clustering_core, scoring, generate, connectors/
│   │   ├── config.py        # Pydantic Settings
│   │   ├── db.py            # asyncpg connection pool, advisory locks, helpers
│   │   ├── jobs.py          # Реализация очереди задач поверх PostgreSQL SKIP LOCKED
│   │   ├── netguard.py      # SSRF защита с DNS resolution и IP pinning
│   │   ├── publisher.py     # Публикация в TG, VK, Discord, Webhook
│   │   ├── security.py      # Argon2id хеширование паролей и сессионные куки
│   │   └── worker.py        # Фоновый воркер и диспетчер периодических задач
│   └── tests/               # pytest: unit, integration, connectors, api
├── web/                     # React 19 + TypeScript + Vite + Tailwind CSS v4 (Nothing UI)
├── desktop/                 # Electron wrapper для Windows
├── tiktok-bot/              # Автономный бот для генерации 9:16 видео из Telegram в TikTok
├── deploy/                  # Dockerfile, docker-compose*.yml, Caddyfile, nginx.conf
└── graphify-out/            # Knowledge Graph (graph.json, GRAPH_REPORT.md)
```

---

## 4. Разработка и регламенты команд

### Запуск и проверка
- **Запуск всего окружения (Docker Dev)**:
  ```bash
  docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
  ```
- **Тесты бэкенда**:
  ```powershell
  .\backend\scripts\test-docker.ps1
  # Либо локально (требуется тестовая БД с суффиксом _test):
  pytest backend/tests
  ```
- **Проверка фронтенда**:
  ```bash
  cd web && npm run typecheck && npm test && npm run build
  ```
- **Синхронизация графа знаний (Graphify)**:
  После правок в кодовой базе обязательно обновите граф:
  ```bash
  graphify update .
  ```

### Безопасность и архитектурные инварианты
- **SSRF**: Любые сетевые запросы к внешним источникам обязаны проходить через `GuardedAsyncTransport` (`backend/app/netguard.py`), проверяющий адреса на отсутствие локальных/приватных подсетей (RFC 1918/4193).
- **Секреты каналов**: Токены Telegram/VK/Discord шифруются at-rest через `backend/app/channel_secrets.py`.
- **База данных**: Все миграции оформляются в виде идемпотентных SQL-скриптов в `backend/app/migrations/`.
- **Concurrency**: Для параллельных воркеров и предотвращения гонок используются Postgres Advisory Locks (`db.advisory_lock`) и `SKIP LOCKED`.
