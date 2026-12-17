# Handoff: локальный Crawl4AI рядом с AMS

**Дата:** 2026-11-10 (Europe/Belgrade / UTC)  
**Статус:** не сделано — только исследование и handoff  
**Репо:** `/home/ubuntu/ai-multi-search`  
**Связанный потребитель:** `/home/ubuntu/marketing` → `linkedin/pipeline/scripts/web_research.py`

---

## Зачем

В vacancy-pipeline scrape идёт через AMS. На paywall/bot-protect URL (Crunchbase, Bloomberg, Pitchbook, Facebook…) цепочка сейчас:

1. `trafilatura` → HTTP **403**
2. `firecrawl_scrape` → **402 / cooldown** (кредиты Firecrawl = 0 до ~2026-11-25)
3. AMS отвечает `ok=false`, `scrape_results=[]`
4. (раньше) пайплайн ещё раз бил в прямой Firecrawl — тот же 402

Нужен локальный JS-рендер между trafilatura и Firecrawl. В AMS для этого уже заложен провайдер **`crawl4ai`** (priority 20), но **самого сервиса в проекте нет**.

---

## Что есть сейчас в AMS

| Слой | Факт |
|---|---|
| Клиент | `app/providers/scrape_crawl4ai.py` — `POST {CRAWL4AI_URL}/crawl` с `{"urls":[url], "priority": 10}` |
| Конфиг | `Settings.crawl4ai_url` / env `CRAWL4AI_URL` (пусто → `available: false`) |
| Реестр | `Crawl4AIProvider` в `build_default_providers` (priority 20, cost 15) |
| Compose | только `api` + `redis` + `searxng` — **сервиса crawl4ai нет** |
| Контейнер | `docker ps` — crawl4ai не крутится |
| `.env` | `CRAWL4AI_URL=` пустой (см. `.env.example`) |

Живая цепочка scrape на проде (после рестарта 2026-11-10):

```
trafilatura (ok) → crawl4ai (unavailable) → firecrawl_scrape (cooldown http_402)
```

### Уже сделано в этой сессии (не часть crawl4ai, но важно)

- AMS **0.1.1**: внятный `failure` в API/MCP (`ok`, `failure.code/message/reasons[]`) + WARNING-логи по провайдерам. Контейнер `ai-multi-search-api` пересобран.
- Marketing pipeline: не звать прямой Firecrawl, если AMS уже трогал `firecrawl_scrape`/cooldown; score −120 у hard-bot доменов (`crunchbase`, `bloomberg`, `pitchbook`, `facebook`, `ft`). Правило: `.cursor/rules/linkedin-vacancy-pipeline.mdc` (блок Web research scrape 2026-11-10).

---

## Можно ли поставить локально

**Да.** Соседний контейнер в сети AMS (`internal` / та же docker network), без денег за лицензию.

Рекомендуемый паттерн:

1. Добавить сервис `crawl4ai` в `docker-compose.yml` (образ `unclecode/crawl4ai:latest` или build из upstream).
2. Порт наружу **не** публиковать (только `expose` / internal DNS), как у searxng.
3. В `.env` AMS: `CRAWL4AI_URL=http://crawl4ai:11235` (порт сверить с актуальным upstream compose — канон доков: **11235**).
4. `shm_size: "1gb"` обязателен (Chromium).
5. Memory limit жёстко ограничить (см. ниже) — иначе съест хост.
6. Перезапустить `api`, проверить `GET /v1/capabilities` → `crawl4ai.available=true`.

Официальные ориентиры: [Self-Hosting Guide](https://docs.crawl4ai.com/core/self-hosting/), upstream `docker-compose.yml` (memory limit 4G, reservation 1G, shm 1gb).

---

## Деньги и ресурсы

| Статья | Оценка |
|---|---|
| Лицензия / SaaS | **$0** (self-host open-source) |
| RAM (upstream compose) | limit **4 GB**, reservation **1 GB** |
| shm | **1 GB** (`/dev/shm` для Chromium; дефолт Docker 64MB — мало) |
| Диск | образ basic ~**1–2 GB** |
| CPU | 1–2 ядра на лёгкой нагрузке; под параллель — больше |
| Idle | browser pool порядка **200–300 MB** |
| Под нагрузкой | легко **1–3+ GB**; известны memory-leak жалобы при concurrency |

### Снимок хоста на момент handoff (2026-11-10)

```
RAM:  7.6 Gi total, ~3.0 Gi available, swap уже ~3.2 Gi used
CPU:  4 cores (Xeon Skylake)
Disk: ~21 Gi free on /
```

На этом хосте официальный 4G-лимит **опасен** рядом с текущим зоопарком контейнеров. Практичный стартовый профиль:

- memory limit **1.2–2 GB**
- `shm_size: 512mb–1gb` (если shm внутри cgroup memory — не раздувать)
- concurrency **1** (одна страница за раз)
- без GPU / без `INSTALL_TYPE=all` (torch/transformers не нужны для markdown scrape)

Если не влезает — вынести crawl4ai на отдельную машину или поднять RAM хоста.

---

## Lifecycle: always-on vs sleep / per-request

Настоящего «serverless sleep» у Docker нет. Есть `pause` / `stop` / scale-to-0, и для Crawl4AI (Chromium + browser pool) это критично по latency и RAM.

| Механика | RAM «во сне» | Пробуждение | Вердикт |
|---|---|---|---|
| Always-on с memory cap 1.2–2G | постоянно ~0.3–2G | 0 | просто, но жрёт scarce RAM на этом хосте |
| `docker pause` | **не освобождает** | мгновенно | бесполезен для экономии памяти |
| `docker stop` / compose stop | почти 0 | cold start: **секунды–десятки секунд** (Python + Chromium) | ок вокруг редких окон |
| Per-request start/stop на каждый URL | 0 между URL | cold start × N | **не делать** — раздует intel latency |

### Компромиссные рекомендации (канон для следующей сессии)

1. **Не per-request.** Один cold start на URL убивает смысл: в `web_research` до `max_scrapes` страниц на вакансию, вакансий в прогоне много.
2. **Предпочтительный ops-компромисс на этом хосте — per-run:**
   - перед слотом vacancy-pipeline (`07|12|15|19` Europe/Belgrade) → `docker start crawl4ai` (или `compose start`);
   - после завершения `run.sh --all` (или через N минут idle) → `docker stop crawl4ai`;
   - RAM свободна между слотами (~20+ ч/сутки).
3. **Альтернатива — lazy + idle TTL** (если не хочется трогать cron pipeline):
   - AMS/sidecar при первом нужном JS-scrape делает start (если контейнер down);
   - keep-alive **15–30 мин** после последнего запроса → stop;
   - один cold start на «волну», не на каждый URL.
4. **Always-on** имеет смысл только после апгрейда RAM или выноса на отдельный хост; тогда cap 1.2–2G + concurrency 1 всё равно держать.
5. Реализацию будильника не вшивать в горячий путь каждого scrape без таймаута: start должен быть **один раз на волну**, с health-wait (ready на `/health` upstream), иначе AMS получит каскад connection errors.

Практичный минимум для первой итерации: **per-run start/stop из cron/wrapper рядом с `linkedin/pipeline/run.sh`**, без scale-to-zero в коде AMS. Lazy+TTL — второй шаг, если per-run окажется неудобным.

---

## Ожидаемая польза / границы

**Поможет:** обычные SPA / страницы, где trafilatura получает пустой shell, а контент появляется после JS.

**Не панацея:** Crunchbase / Bloomberg / Pitchbook часто режут и headless-браузер (challenge, login wall). Crawl4AI ≠ антибот-прокси Firecrawl. Hard-bot домены в пайплайне уже деприоритизированы — JS-рендер их не обязан «оживлять».

Для intel vacancy-pipeline цель: чаще набирать `max_scrapes=2` с открытых корпоративных/news URL без двойного сжигания Firecrawl.

---

## Риски и обязательные проверки в следующей сессии

1. **Совместимость API.** AMS-клиент шлёт:
   ```http
   POST {CRAWL4AI_URL}/crawl
   {"urls": ["https://…"], "priority": 10}
   ```
   и ждёт `results`/`data` с полями `markdown` / `markdown_v2.raw_markdown` / `html` / `cleaned_html`.  
   Сверить со **свежей** схемой Crawl4AI Docker API — она могла уехать; возможен патч `scrape_crawl4ai.py`.

2. **SSRF.** AMS уже гоняет URL через `is_safe_public_url` до вызова провайдера — сохранить.

3. **Сеть.** Контейнер только во внутренней сети; не публиковать 11235 на `0.0.0.0` без нужды.

4. **OOM.** Memory cap + restart policy; смотреть `docker stats` первые прогоны vacancy-pipeline.

5. **Секреты.** Если upstream требует `CRAWL4AI_API_TOKEN` — решить, нужен ли auth между AMS↔crawl4ai на private network.

6. **Healthcheck.** Добавить в compose; AMS `available()` сейчас смотрит только на непустой URL, не на живой health — по желанию усилить.

---

## Черновик шагов (для следующей сессии)

1. Прочитать актуальный Crawl4AI self-hosting + compose; зафиксировать точный image tag и API `/crawl`.
2. Добавить сервис в `/home/ubuntu/ai-multi-search/docker-compose.yml` (internal network, shm, memory limit 1.2–2G, no host publish). **По умолчанию не `restart: always` в проде на этом хосте** — чтобы per-run stop работал; либо `restart: unless-stopped` + явный stop из wrapper.
3. Прописать `CRAWL4AI_URL=http://crawl4ai:11235` в `.env`.
4. При необходимости поправить `app/providers/scrape_crawl4ai.py` под реальный response schema + тест.
5. Выбрать lifecycle (см. выше): **v1 = per-run start/stop** вокруг `linkedin/pipeline/run.sh` / cron; lazy+TTL отложить.
6. `docker compose up -d crawl4ai` (для смоука) → `docker compose up -d --build api`.
7. Смоук:
   - `list_capabilities` / `GET /v1/capabilities` → crawl4ai available
   - `POST /v1/scrape` на JS-страницу (не Crunchbase): `provider_used=crawl4ai` или fallback-chain содержит crawl4ai с `outcome=ok`
   - на Crunchbase: ожидать возможный fail, но без OOM и без лишнего Firecrawl
   - замерить cold start (stop → start → first successful scrape)
8. Включить per-run wrapper; между слотами контейнер stopped, `free -h` показывает возврат RAM.
9. Короткий прогон marketing `web_research` на 1–2 high-вакансии; глянуть лог на `AMS scrape` / отсутствие double Firecrawl.
10. Дописать сюда или в README: image tag, лимиты, lifecycle, cold-start latency, результат смоука.

---

## Acceptance

- [ ] Контейнер `crawl4ai` в compose AMS, healthy, без publish наружу
- [ ] `CRAWL4AI_URL` задан; capabilities показывают `crawl4ai.available=true`
- [ ] Хотя бы один смоук-scrape с `provider_used=crawl4ai` (или явный ok в chain)
- [ ] Memory cap держится под нагрузкой pipeline (нет OOM хоста)
- [ ] Клиент AMS совместим с API образа (тест зелёный)
- [ ] Lifecycle выбран и задокументирован: **не per-request**; v1 = per-run start/stop (или явно lazy+TTL)
- [ ] Между слотами pipeline контейнер не держит 4G always-on без причины
- [ ] Краткая запись в README / этот handoff: tag, лимиты, cold-start, известные fail-домены

---

## Ссылки

- AMS клиент: `app/providers/scrape_crawl4ai.py`
- AMS registry: `app/providers/manager.py` → `Crawl4AIProvider`
- AMS compose: `docker-compose.yml`
- Consumer: `marketing/linkedin/pipeline/scripts/web_research.py` (`ams_scrape_result`, `_SCRAPE_HARD_BOT_HOSTS`)
- Docs upstream: https://docs.crawl4ai.com/core/self-hosting/
- Соседний паттерн AMS+SearXNG уже есть — копировать изоляцию сети с searxng.
