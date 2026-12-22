# Пилот: корпоративная модель как оркестратор рабочих агентов

Корпоративная модель выбирает рабочую сессию, назначает ей задачу, забирает итог и
просит одну доработку. Решения о правах, подтверждениях, повторах и аудите
принимает сервис, а не модель. RAG не используется.

Провайдеров модели два, цикл оркестрации у них общий:

- **LiteLLM — основной.** Второй корпоративный сервер с более сильными моделями,
  OpenAI-совместимый `/v1/chat/completions`, виртуальный ключ (Bearer).
- **Ollama — запасной.** Первый сервер, `qwen2.5-coder:32b`, `/api/chat`, HTTP Basic.

Пилот **не пишет в управляемые сессии atrice**. Рабочие сессии в нём подставные
(`FakeWorkerPool`: две тестовые сессии, каждая задача выполняется отдельным
процессом-заглушкой). Канал сессий гостя (`v2/sessions.py`) остаётся только для
чтения. Чтобы подключить настоящие сессии, нужно отдельное согласование
(см. «Следующие шаги»).

## Схема

```
 оператор ──approve/reject──┐
                            ▼
 OrchestratorLoop ──MCP Streamable HTTP──► McpToolServer ──► OrchestratorService ──► WorkerPool
 (держит URL и секрет     Bearer-токен,       127.0.0.1        права, подтверждение,    (заглушки;
  модели, больше никто)   Mcp-Session-Id                       повторы, аудит           окружение по
        │                                                      с цепочкой хешей          белому списку)
        ▼  ChatProvider: только описания функций и история; исполняет вызовы сам цикл
 LiteLLM /v1/models, /v1/chat/completions   (основной; Bearer-ключ)
 Ollama  /api/tags,  /api/chat              (запасной; Basic)
        HTTPS, штатная проверка TLS (+ ca_file), без перенаправлений,
        RequestGuard: адрес и токен MCP в запрос к модели не уходят
```

Модель (и LiteLLM, и Ollama) инструменты не исполняет и к MCP Atrice доступа не
имеет. Ей уходят только JSON Schema трёх функций (`type: "function"`, без
`mcp_servers` и инструментов типа `mcp`) и история диалога. Вызовы выполняет цикл
оркестратора через MCP-клиент, а права, подтверждения, повторы и аудит
проверяет сервис. Адрес и токен MCP модели не передаются: `RequestGuard`
транспорта отказывается отправлять тело запроса, где они встречаются, а в
подставном сценарии это ещё раз проверяется по журналу запросов
(`model_without_mcp_access`).

| Модуль | Ответственность |
|---|---|
| `service.py` | `OrchestratorService`: `AccessPolicy`, `ApprovalGate`, `AuditLog`, защита от повторов, `FakeWorkerPool` |
| `contract.py` | Схемы трёх инструментов, ограниченный JSON Schema, `ActionParser` для режима без tools |
| `transport.py` | `JsonHttpsTransport`: только https, `ca_file`, без перенаправлений, `PrivateFile` (секрет 0600), `SecretRedactor`, `RequestGuard` |
| `litellm_client.py` | `LiteLLMEndpoint`: `/v1/models`, `/v1/chat/completions`, `ApiKey`, распознавание отказа tools и `response_format` |
| `ollama_client.py` | `OllamaEndpoint`: `/api/tags`, `/api/chat`, Basic из файла 0600, сохранение пути apiBase |
| `chat_providers.py` | Нейтральная история диалога, `LiteLLMChatProvider` (`tool_call_id`, понижение json_schema → json_object → prompt), `OllamaChatProvider` |
| `provider_settings.py` | `ProviderSettings`: файл JSON без секретов и аргументы, сборка провайдера |
| `orchestrator.py` | `OrchestratorLoop`: общий для обоих провайдеров, режим tools, переход на schema, `OutboundGuard` |
| `mcp_http.py` | Сервер и клиент MCP Streamable HTTP |
| `fake_server.py` | Основа подставных endpoint и сценарная «модель» `ScriptedPlanner` |
| `fake_litellm.py` | Подставной LiteLLM: строгая сверка `tool_call_id`, ключ, режимы отказа tools и структурированного ответа |
| `fake_ollama.py` | Подставной Ollama (Basic, режимы `tools`/`no-tools`/`text-tool-calls`/`repeat-assign`) |
| `run_pilot.py` | Команды `probe` и `demo` для обоих провайдеров, консоль оператора, итоговая проверка сценария |

## Минимальный API

Модели хватает трёх операций:

| Операция | Аргументы | Результат |
|---|---|---|
| `list_sessions` | — | `[{session_id, label, purpose, busy}]`, только сессии, разрешённые принципалу |
| `assign_task` | `session_id` (UUID), `instructions` (≤4000), `revision_of`? | `{task, deduplicated}`; `task.state` — `awaiting_approval` или `running` |
| `get_task` | `task_id`, `wait_seconds` (0–30) | `{task_id, session_id, state, revision_of, result?}` |

Отдельная операция «доработка» не нужна: это `assign_task` с `revision_of`.
Операции оператора `approve`/`reject` в контракт модели и в MCP намеренно не входят.

Правила сервиса (модель обойти их не может):

- **Права.** `AccessPolicy` задаёт для каждого принципала список session_id. Чужая
  или выдуманная сессия даёт `forbidden-session`, не-UUID — `bad-session-id`. Чужую
  задачу нельзя прочитать (`unknown-task`).
- **Подтверждение.** Задача ждёт в `awaiting_approval` и рабочему не уходит, пока
  оператор её не одобрит. Есть и режим `preapproved`: оператор заранее одобряет
  конкретные тестовые сессии, и этот факт пишется в аудит.
- **Повторы.** Ключ повтора — `sha256(принципал, сессия, нормализованный текст,
  revision_of)`. Тот же вызов возвращает ту же задачу с `deduplicated: true`. В
  занятую сессию другая задача не уходит (`session-busy`). Доработок не больше
  одной на задачу (`revision-limit`), только для своей завершённой задачи в той же
  сессии (`bad-revision`).
- **Аудит.** JSONL с правами 0600, только дозапись и fsync. В каждой записи есть
  `prev` и `hash`, `verify()` находит правку или удаление. Пишутся обращения,
  отказы, подтверждения, переходы состояния и хеши текста и итога. Учётных данных
  в аудите нет.
- **Изоляция модели.** Рабочий процесс получает окружение только из белого списка
  (`PATH`, `LANG`, `LC_ALL` и id задачи), окружение оркестратора он не наследует.
  Текст задачи с адресом модели отклоняется сервисом (`forbidden-content`), а
  аргументы с паролем или заголовком Basic не выпускает уже `OutboundGuard` цикла.

## LiteLLM: протокол и настройки

Цикл tools в формате OpenAI:

1. запрос с `tools` (только `type: "function"`), `tool_choice: "auto"`, `stream: false`;
2. ответ `choices[0].message.tool_calls[]` с `id` и `function.arguments` строкой JSON;
3. цикл исполняет вызов через сервис и добавляет в историю ассистентское сообщение
   с теми же `tool_calls` и ответ `{"role": "tool", "tool_call_id": <тот же id>, "content": <json>}`;
4. следующий запрос — модель делает следующий шаг по итогу.

Если у вызова нет `id`, цикл присваивает свой, чтобы ответ `role:"tool"` был к
чему привязать. `parallel_tool_calls` не передаётся: часть бэкендов за LiteLLM
его не принимает. Несколько вызовов за ход цикл выполняет по очереди.

Настройки (`provider.example.json`, флаг `--settings`; аргументы перекрывают файл):

| Поле | Смысл |
|---|---|
| `provider` | `litellm` (по умолчанию) или `ollama` |
| `base_url` | LiteLLM: `https://host[/префикс]/v1` (если `/v1` нет, он добавляется); Ollama: apiBase |
| `model` | имя модели в LiteLLM (для Ollama по умолчанию `qwen2.5-coder:32b`) |
| `api_key_file` / `api_key_env` | ключ LiteLLM: файл из одной строки с правами 0600 или переменная (по умолчанию `LITELLM_PILOT_API_KEY`) |
| `credentials_file` | Ollama: файл `user:password` 0600 (или `OLLAMA_PILOT_USER`/`OLLAMA_PILOT_PASSWORD`) |
| `ca_file` | доверенная цепочка УЦ в PEM в дополнение к системному хранилищу |
| `structured_output` | LiteLLM: с чего начинать fallback — `json_schema`, `json_object` или `prompt` |
| `timeout`, `context_tokens` | тайм-аут запроса, с; `num_ctx` для Ollama |

Сам секрет в файле настроек не принимается: поля `api_key`, `password`, `token`
и подобные отклоняются, неизвестные поля — тоже. Поля для отключения TLS нет
(`verify_tls: false` отклоняется). Ключ не печатается (`ApiKey.__repr__`), а из
текста ошибок сервера вычищается (`SecretRedactor`). LiteLLM может повторить
полученный ключ в отказе 401 — подставной сервер делает это нарочно, и тесты
проверяют, что в выводе ключа нет.

## Режим без tools (fallback)

Цикл сам переходит в режим schema в двух случаях. Первый — провайдер отказал в
tools: Ollama отвечает `400 … does not support tools`, LiteLLM —
`UnsupportedParamsError … ['tools', 'tool_choice']`, vLLM за LiteLLM — «tool
choice requires --enable-auto-tool-choice». Второй — модель прислала вызов
текстом в `content` (`{"name":…,"arguments":…}`, в том числе в блоке
```` ```json ````, или `<tool_call>`) вместо `tool_calls`. Флаг `--mode tools`
запрещает этот переход, `--mode schema` включает режим сразу.

Как передаётся схема:

- **Ollama** — в `format` в `/api/chat`.
- **LiteLLM** — по нисходящей, пока модель её принимает:
  `response_format: {"type": "json_schema", "json_schema": {"name": "orchestrator_action", "schema": …, "strict": false}}`,
  затем `{"type": "json_object"}`, затем только инструкция в тексте. Каждый шаг
  вниз записывается в `deviations`. `strict: false` нужен потому, что строгий
  режим OpenAI требует все поля в `required`, а в схеме они необязательные.
  Ответ в любом случае проверяет `ActionParser`.

Каждый ход модели — один JSON-объект по схеме:

```json
{"type":"object","additionalProperties":false,"required":["action"],
 "properties":{
  "action":{"type":"string","enum":["list_sessions","assign_task","get_task","final"]},
  "session_id":{"type":"string","pattern":"^[0-9a-f]{8}-…$"},
  "instructions":{"type":"string","maxLength":4000},
  "revision_of":{"type":"string","pattern":"^[0-9a-f]{8}-…$"},
  "task_id":{"type":"string","pattern":"^[0-9a-f]{8}-…$"},
  "wait_seconds":{"type":"integer","minimum":0,"maximum":30},
  "answer":{"type":"string","maxLength":4000}}}
```

- В схеме только `type/properties/required/additionalProperties:false/enum/maxLength/pattern/minimum/maximum`.
  Без `oneOf/anyOf/$ref`: их поддержка в грамматике Ollama зависит от версии.
- Какие поля нужны и допустимы для каждого `action`, проверяет код
  (`ACTION_REQUIRED`/`ACTION_ALLOWED`), а не схема.
- Итог инструмента возвращается сообщением `role:"user"` вида `TOOL_RESULT <имя>\n<json>`.
- Негодный ответ возвращается модели с причиной. После 2 повторов подряд цикл
  останавливается (`stopped: format-errors`) и к сервису не обращается.
- Если сборка Ollama не строит грамматику по `pattern`/`maxLength`, есть
  `--loosen-format`: модели уходит упрощённая схема, а ответ проверяется по
  полной.

Проверка: `ContractTest`, `test_schema_fallback_*`, `test_format_errors_stop_the_loop`,
`LiteLLMScenarioTest.test_fallback_modes`, а также `probe` → `schema_fallback`
(Ollama) и `structured_fallback` (LiteLLM).

## MCP Streamable HTTP

Вывод: как внешний интерфейс к трём операциям MCP Streamable HTTP подходит.
Хватает одного POST-эндпоинта с ответами `application/json`. Поток SSE от сервера
не нужен: долгое ожидание закрывает `get_task(wait_seconds)`. Поэтому `GET /mcp`
отвечает 405, а это спецификация допускает.

Что реализовано и проверено (`McpTransportTest`):

- `initialize` с выбором версии `2025-06-18` / `2025-03-26` и выдачей `Mcp-Session-Id`;
- без заголовка сессии — 400, с неизвестной или закрытой — 404, `DELETE` закрывает сессию;
- неподдерживаемый `MCP-Protocol-Version` — 400;
- уведомления — 202, массив JSON-RPC — 400, неподходящий `Accept` — 406;
- `Origin` не из белого списка — 403 (защита от DNS rebinding);
- без верного Bearer-токена — 401, токен определяет принципала;
- сессия MCP привязана к принципалу, сервер слушает только loopback;
- `tools/call` возвращает `structuredContent` и `isError`, неверные аргументы дают
  `bad-arguments` до сервиса;
- клиент разбирает ответы и `application/json`, и `text/event-stream`.

Ограничения:

- Авторизация пилотная: статический Bearer вместо OAuth 2.1 из спецификации
  авторизации MCP. Для доступа не с loopback нужны обратный прокси с TLS и
  настоящая авторизация.
- Совместимость со сторонними клиентами MCP (официальный SDK, Claude Code,
  Continue) не проверена: в окружении нет ни SDK, ни сети. Проверялись свой клиент
  и запросы «вручную».
- Подтверждения оператора через MCP не выставлены и выставляться не должны.

## Проверено локально и что требует корпоративного endpoint

### Проверено локально (этот стенд, подставные endpoint и сессии)

```bash
python3 -m unittest v2/tests/test_pilot_orchestrator.py v2/tests/test_pilot_litellm.py   # 89 тестов
```

Все тесты проходят. Отдельно запущены `demo` для LiteLLM во всех девяти режимах
подставного сервера и по HTTPS, `demo` для Ollama во всех четырёх режимах, а также
команды оператора для LiteLLM буквально, против HTTPS-подставы.

**LiteLLM (основной):**

- `/v1/models`: список моделей ключа. 403 (недоступен ключу) не считается провалом
  `probe`.
- `/v1/chat/completions` с `stream:false`, путь с префиксом (`/litellm/v1/...`),
  `/v1` дописывается к базовому адресу.
- Полный цикл tools: `tool_calls` с `id` → ответ `role:"tool"` с тем же
  `tool_call_id` → следующий шаг модели. Подставной сервер отвечает 400 на
  чужой или пропущенный `tool_call_id` и на `arguments` не строкой, как OpenAI.
  Тест с мутацией (подменённый id) падает.
- В запросах к модели только `tools` типа `function`, ни адреса, ни токена MCP
  (`RequestGuard` и проверка по журналу запросов).
- Fallback: отказ tools → режим schema; `json_schema` → `json_object` → инструкция
  в тексте с ответом в ```` ```json ````. Сценарий проходит на каждой ступени.
  Вызов текстом вместо `tool_calls` тоже переводит в режим schema.
- Отказ авторизации: неверный ключ даёт 401. `probe` завершается с кодом 1,
  `demo` — с `stopped: provider-error 401` и кодом 1. Ключа нет ни в выводе, ни
  в тексте ошибки, хотя подставной сервер нарочно повторяет его в отказе.
- TLS: с `ca_file` соединение проходит, без доверенной цепочки — `CERTIFICATE_VERIFY_FAILED`.
- Ключ из файла с правами шире 0600 отклоняется. Секрет в файле настроек,
  неизвестные поля и `verify_tls: false` отклоняются.
- Несколько `tool_calls` за один ход: цикл и `probe` отвечают `role:"tool"` на
  каждый вызов. Подставной сервер, как OpenAI, отклоняет историю, где ответа
  нет хотя бы на один.
- Классификация отказов учитывает тело запроса. «Does not support tools» в ответ
  на запрос только с `response_format` (LiteLLM реализует `json_schema` через
  вызов инструмента) понижает вид структурированного ответа, а не обрывает
  запуск. «role 'tool' is not supported» не принимается за отказ в tools.
- Тайм-аут чтения и оборванное соединение — это `ProviderError('transport')`:
  `probe` печатает итог с кодом 1, `demo` останавливается с `provider-error transport`.
- Ключ, вписанный по ошибке в `api_key_env`, отклоняется и не печатается. Ключ,
  повторённый сервером в отказе 403, вычищается из ошибки и из вывода `demo`.
- Полный сценарий через файл настроек, по реальному пути кода (HTTPS, `ca_file`,
  ключ из файла 0600, без петлевых послаблений): выбор сессии, назначение, итог,
  одна доработка. Повтор назначения от модели не создаёт второй задачи.

**Ollama (запасной), без изменений в поведении:**

- `GET /api/tags`, `POST /api/chat` с `stream:false`, путь apiBase с префиксом
  (`/ollama/api/chat`), 401 при неверном пароле.
- `tools` → `message.tool_calls`, возврат итога через `role:"tool"` + `tool_name`, следующий ход по итогу.
- Распознаётся `does not support tools`, переход на schema при отказе tools и при
  текстовых вызовах.
- HTTPS с временным УЦ: с `--ca-file` соединение проходит. Без доверенной цепочки
  и при несовпадении имени хоста — `CERTIFICATE_VERIFY_FAILED`. Python 3.13
  проверяет и расширения УЦ (strict). Отключить проверку в клиенте нельзя.
- Перенаправления не выполняются, Basic не уходит на другой хост. URL с
  `user:pw@` отклоняется, открытый http — тоже, кроме loopback с явным флагом.
- Файл учётных данных с правами шире 0600 отклоняется. Пароль не печатается ни в
  `repr`, ни в выводе `probe`.
- Сценарий через MCP до конца: выбор сессии по задаче (`pilot-tests` или
  `pilot-docs`), назначение, итог, одна доработка в той же сессии. Это проверено в
  режимах tools, no-tools, text-tool-calls и repeat-assign (повтор от модели не
  создаёт второй задачи), а также по HTTPS.
- Подтверждение оператора: при `approve` сценарий завершается, при `reject` ничего
  не уходит рабочему.
- Цепочка аудита: правка записи обнаруживается.
- Независимое ревью нашло дефекты. Каждый сначала воспроизведён тестом
  (`ReviewFindingsTest`, `McpRobustnessTest`), потом исправлен:
  - лимит доработок обходился цепочкой «доработка доработки» — теперь он считается
    по корню цепочки;
  - опрос во время подтверждения помечал задачу `failed` до запуска рабочего, и её
    можно было назначить повторно — переходы состояния теперь идут под замком
    задачи;
  - два одновременных опроса завершали задачу дважды и падали;
  - `\r` и символы направления текста подменяли текст в запросе подтверждения;
  - сервис не получал пароль для фильтра;
  - `OutboundGuard` не видел пароль с кавычками;
  - вызов в блоке ```json``` принимался за итог;
  - при смене режима падал разбор строковых arguments;
  - негодные `params` и `Content-Length` обрывали соединение MCP вместо ответа
    JSON-RPC;
  - остаток тела после раннего отказа ломал keep-alive;
  - клиент MCP выполнял перенаправления с Bearer-токеном.


### Требует корпоративного endpoint (не проверено)

**LiteLLM:**

- Реальный базовый URL (с префиксом или без) и имя модели в LiteLLM.
- Видит ли ключ `/v1/models` и есть ли там нужная модель.
- **Главный открытый вопрос:** поддерживает ли модель за LiteLLM tools и приходят
  ли вызовы в `tool_calls` с `id`. Строгость сверки `tool_call_id` зависит от
  бэкенда (OpenAI, vLLM, Ollama за LiteLLM).
- Работает ли `response_format: json_schema` (или только `json_object`) и как
  настроен `drop_params`: если LiteLLM молча отбрасывает `tools`, модель ответит
  текстом без вызова. `probe` покажет это как «модель не вызвала инструмент».
- Текст и коды отказов авторизации и бюджета (401/403/429) конкретной
  инсталляции, ограничения ключа по моделям и лимитам. Классификация отказов
  tools и `response_format` построена на известных текстах LiteLLM, OpenAI и vLLM.
  Отказы бэкенда, которые LiteLLM пересылает кодом 500, не классифицируются и
  обрывают запуск с понятной ошибкой.
- Качество решений более сильной модели: выбор сессии, ровно одна доработка.
- Задержки, тайм-ауты прокси, цепочка TLS и нужен ли `ca_file`, корпоративный
  HTTPS-прокси (клиент берёт `HTTPS_PROXY` из окружения).

**Ollama:**

- Реальные `/api/tags` и наличие `qwen2.5-coder:32b` в ответе.
- Поддерживает ли корпоративная сборка tools для этой модели и приходят ли вызовы
  в `tool_calls` или текстом. Это главный открытый вопрос: от него зависит режим
  пилота.
- Принимает ли сервер `format` с JSON Schema (Ollama ≥ 0.5) и строит ли он
  грамматику по `pattern`/`maxLength`.
- Качество решений модели: правильность выбора сессии, следование протоколу,
  соблюдение ровно одной доработки. Сценарий в подставном endpoint
  детерминированный и этого не проверяет.
- Задержки на 32B и тайм-ауты прокси или балансировщика (у клиента тайм-аут 300 с).
- Размер контекста: клиент просит `num_ctx=8192` (флаг `--num-ctx`). Примет ли
  сервер это значение и хватит ли памяти на 32B, не проверено.
- Цепочка TLS корпоративного хоста и нужен ли `--ca-file`, а также требования
  корпоративного HTTPS-прокси (клиент берёт `HTTPS_PROXY` из окружения).
- Как прокси перед Ollama обрабатывает Basic: realm, перенаправления на SSO, коды
  ошибок.

## Профиль из TUI Atrice (`/orchestrator`)

Профиль LiteLLM можно задать из меню Atrice: `/` → `/orchestrator`. Это одна
настройка хоста, общая для всех ВМ:

- поля: HTTPS-адрес LiteLLM, имя модели, необязательный путь к доверенному CA;
- API-ключ вводится скрыто. Пустое поле оставляет сохранённый ключ, новый
  ключ заменяет его, а удаление — отдельная кнопка с подтверждением `y`.
  На экране видно только, сохранён ли ключ;
- две отдельные проверки по значениям формы, ещё не сохраняя их; рабочие
  агенты не запускаются:
  - «Проверить ключ и модель» — только `GET /v1/models`, без генерации, срок
    10 с: ключ принят и точный ID модели есть в списке (или похожие ID, если
    нет). Если список закрыт ключу, пуст или содержит маршруты-маски
    LiteLLM (`openai/*`), экран прямо говорит, что доступ к модели этим шагом не
    подтверждён;
  - «Пробный запрос» — один `POST /v1/chat/completions` с лимитом вывода 32
    токена, отдельно измеренным временем, сроком 2 мин и отменой по Esc.
    Сначала `max_completion_tokens`; при явном отказе сервера от него — одна
    попытка с `max_tokens`; если отклонены оба, запрос без лимита не
    отправляется. О бюджете при 403 говорит только текст сервера;
- Чат расположен на главном экране под списком ВМ и использует сохранённый
  профиль и ключ. Стрелка вниз с последней ВМ переводит фокус в чат, стрелка
  вверх возвращает к списку без прерывания ответа. Чат поддерживает
  несколько реплик с контекстом текущего разговора (последние 40 реплик),
  ответ виден по мере поступления (SSE; сервер без потока отвечает целиком),
  лимит вывода 2048 токенов, Esc отменяет ответ (буквы, набранные во время
  ответа, — ввод, а не отмена), ещё Esc — назад, Ctrl+L очищает историю (при
  переполнении контекста экран это подскажет). История только в памяти;
  прерванный, оборванный или неудачный ход в контекст не входит. Для поручений доступен
  [сервис задач](../taskd/README.md). Начало ответа ожидается до 3 минут,
  пауза потока может длиться до 2 минут.
  Управляющие и невидимые символы ответа на экран не выводятся. Без профиля или
  ключа чат подсказывает, что сохранить в `/orchestrator`;
- индикация и метрики чата. Пока поток несёт непустой `reasoning_content`
  без видимого текста, на месте ответа — «Модель рассуждает · ждём ответ N с».
  Текст рассуждения не показывается, не сохраняется и в контекст не входит.
  Под ответом видны длительность и число токенов ответа, если сервер его прислал.
  Нажмите Tab, чтобы показать подробные метрики или скрыть их.
  - время до первого содержательного фрагмента (рассуждение или текст;
    keepalive и role-only не в счёт), до первого `delta.content` и полное;
  - для ответа без потока — только полное время: время до первого токена в
    этом случае не измерено;
  - чат просит `stream_options: {"include_usage": true}` и показывает
    `reasoning_tokens` и `completion_tokens` из usage, включая ноль. Usage
    может прийти в отдельном финальном chunk без choices: после
    `finish_reason` он ждётся до 5 с. Если usage нет, так и написано;
  - при явном отказе сервера от `stream_options` до начала ответа — один
    повтор без него с тем же лимитом; дальше в этом сеансе usage не
    запрашивается. После частичного ответа повтора нет.

  Параметры генерации и лимиты не меняются: `temperature`,
  `reasoning_effort` и подобные не отправляются;
- Esc и «Отмена» ничего не записывают. Неуспешное сохранение оставляет
  прежние файлы: запись атомарна, ключ при сбое откатывается.

Файлы лежат только на хосте, в каталоге состояния вне каталогов ВМ (в
контейнеры монтируются лишь `.v2-state/vm-NN/…`), Git их игнорирует:

| Файл | Права | Содержимое |
|---|---|---|
| `.v2-state/orchestrator/` | 0700 | каталог профиля |
| `.v2-state/orchestrator/litellm.json` | 0600 | настройки в формате `ProviderSettings` пилота, без секретов |
| `.v2-state/orchestrator/litellm.key` | 0600 | ключ одной строкой — формат `ApiKey.from_file` |

Запись идёт под блокировкой (`.v2-state/orchestrator/lock`): второй экземпляр
atrice получает понятный отказ, а не смешивает свой ключ с чужим профилем.
Профиль с правами шире 0600 читается (секрета в нём нет), а ключ с такими
правами помечается на экране, и сохранение сужает права до 0600. Поля пилота,
которых форма не показывает (`structured_output`, `timeout`), при сохранении
из TUI не сбрасываются.

Если `V2_STATE_DIR` указывает внутрь репозитория, но не на `.v2-state`,
профиль и ключ окажутся в каталоге, который Git не игнорирует. Так же ведёт
себя и состояние ВМ; держите каталог состояния вне рабочего дерева или
в `.v2-state`.

Пилот запускается прямо с этим профилем:

```bash
cd v2
python3 -m pilot.run_pilot probe --settings ../.v2-state/orchestrator/litellm.json
python3 -m pilot.run_pilot demo  --settings ../.v2-state/orchestrator/litellm.json --approve prompt
```

## Команды для оператора на корпоративном хосте

Нужны Python ≥ 3.11, openssl, curl, код этой ветки и тестовый доступ. Секреты не
попадают ни в аргументы процессов, ни в историю оболочки: `read` и `printf` —
встроенные команды bash. Отключать проверку TLS (`-k`, `verifySsl:false`) нельзя.

### LiteLLM (основной)

```bash
# 0. Переменные без секретов
export LITELLM_URL='https://<хост>[/префикс]/v1'
export LITELLM_MODEL='<имя модели в LiteLLM>'
LITELLM_HOST=$(python3 -c 'import sys,urllib.parse;print(urllib.parse.urlsplit(sys.argv[1]).hostname)' "$LITELLM_URL")
CA_FILE=''                                        # PEM корпоративного УЦ, если его нет в системном хранилище

# 1. Ключ в файл 0600
umask 077; mkdir -p ~/.config/atrice-pilot
read -r -s -p 'Ключ LiteLLM: ' LITELLM_KEY; echo
printf '%s\n' "$LITELLM_KEY" > ~/.config/atrice-pilot/litellm.key
unset LITELLM_KEY

# 2. Файл настроек без секретов
cat > ~/.config/atrice-pilot/litellm.json <<JSON
{"provider": "litellm", "base_url": "$LITELLM_URL", "model": "$LITELLM_MODEL",
 "api_key_file": "~/.config/atrice-pilot/litellm.key", "ca_file": "$CA_FILE",
 "structured_output": "json_schema", "timeout": 300}
JSON

# 3. TLS: цепочка и имя хоста проверяются штатно (Verify return code: 0)
openssl s_client -connect "$LITELLM_HOST:443" -servername "$LITELLM_HOST" -verify_hostname "$LITELLM_HOST" \
  -verify_return_error ${CA_FILE:+-CAfile "$CA_FILE"} </dev/null 2>&1 | grep -E 'subject=|issuer=|Verify return code'

# 4. Ручная проверка curl. Заголовок с ключом читается из stdin (-H @-), а не из argv.
printf 'Authorization: Bearer %s\n' "$(cat ~/.config/atrice-pilot/litellm.key)" | \
  curl --fail-with-body -sS -H @- ${CA_FILE:+--cacert "$CA_FILE"} "$LITELLM_URL/models" | python3 -m json.tool
#    $(cat …) — подстановка внутри встроенного printf: в argv процессов ключ не попадает.

# 5. Автоматическая проверка: /v1/models, chat, полный цикл tools с tool_call_id,
#    структурированный ответ. Сессий не касается.
cd v2
python3 -m pilot.run_pilot probe --settings ~/.config/atrice-pilot/litellm.json

# 6. Сценарий пилота на реальной модели, подставные сессии, подтверждение в терминале
python3 -m pilot.run_pilot demo --settings ~/.config/atrice-pilot/litellm.json \
  --approve prompt --audit ~/.config/atrice-pilot/audit-litellm.jsonl
#    варианты: --mode schema | --mode tools, --structured-output json_object | prompt,
#              --loosen-format, --model <другая модель>,
#              --task '…' --revision '…' --expect-session pilot-docs|pilot-tests

# 7. По окончании пилота
shred -u ~/.config/atrice-pilot/litellm.key
```

### Ollama (запасной)

```bash
# 0. Переменные без секретов
export OLLAMA_URL='https://<хост>[/префикс]'      # apiBase из Continue
OLLAMA_HOST=$(python3 -c 'import sys,urllib.parse;print(urllib.parse.urlsplit(sys.argv[1]).hostname)' "$OLLAMA_URL")
CA_FILE=''                                        # путь к PEM корпоративного УЦ, если его нет в системном хранилище

# 1. Файл учётных данных 0600. read и printf — встроенные команды bash,
#    пароль не появляется ни в argv, ни в истории.
umask 077; mkdir -p ~/.config/atrice-pilot
read -r -p 'Логин Ollama: ' OLLAMA_LOGIN
read -r -s -p 'Пароль Ollama: ' OLLAMA_PASSWORD; echo
printf '%s:%s\n' "$OLLAMA_LOGIN" "$OLLAMA_PASSWORD" > ~/.config/atrice-pilot/ollama.cred
unset OLLAMA_PASSWORD

# 2. TLS: цепочка и имя хоста должны проверяться штатно (Verify return code: 0)
openssl s_client -connect "$OLLAMA_HOST:443" -servername "$OLLAMA_HOST" -verify_hostname "$OLLAMA_HOST" \
  -verify_return_error ${CA_FILE:+-CAfile "$CA_FILE"} </dev/null 2>&1 | grep -E 'subject=|issuer=|Verify return code'

# 3. Ручная проверка curl. -u без пароля: curl спросит его сам.
#    Без -k/--insecure: это аналог verifySsl:false.
curl --fail-with-body -sS -u "$OLLAMA_LOGIN" ${CA_FILE:+--cacert "$CA_FILE"} "$OLLAMA_URL/api/tags" | python3 -m json.tool

curl --fail-with-body -sS -u "$OLLAMA_LOGIN" ${CA_FILE:+--cacert "$CA_FILE"} \
  -H 'Content-Type: application/json' --data-binary @- "$OLLAMA_URL/api/chat" <<'JSON' | python3 -m json.tool
{"model":"qwen2.5-coder:32b","stream":false,"options":{"temperature":0},
 "messages":[{"role":"user","content":"Вызови инструмент get_pilot_marker."}],
 "tools":[{"type":"function","function":{"name":"get_pilot_marker","description":"Вернуть маркер.",
   "parameters":{"type":"object","properties":{},"additionalProperties":false}}}]}
JSON
# Ожидается message.tool_calls[0].function.name == "get_pilot_marker".
# Вызов текстом в message.content означает режим schema.

# 4. Автоматическая проверка: tags, chat, tools с возвратом итога, schema. Сессий не касается.
cd v2
python3 -m pilot.run_pilot probe --provider ollama --base-url "$OLLAMA_URL" \
  --credentials-file ~/.config/atrice-pilot/ollama.cred ${CA_FILE:+--ca-file "$CA_FILE"}

# 5. Сценарий пилота на реальной модели с подставными сессиями и подтверждением в терминале
python3 -m pilot.run_pilot demo --provider ollama --base-url "$OLLAMA_URL" \
  --credentials-file ~/.config/atrice-pilot/ollama.cred ${CA_FILE:+--ca-file "$CA_FILE"} \
  --approve prompt --audit ~/.config/atrice-pilot/audit.jsonl
#    варианты: --mode schema (сразу без tools), --mode tools (без автоперехода),
#              --loosen-format (если format с pattern отвергается),
#              --task '…' --revision '…' --expect-session pilot-docs|pilot-tests

# 6. По окончании пилота
shred -u ~/.config/atrice-pilot/ollama.cred
```

Прежний флаг `--ollama-url` тоже работает: он означает `--provider ollama --base-url`.

Чтобы передать результат обратно, достаточно JSON-вывода `probe` и `demo`. В нём
нет ни ключа, ни пароля. Журнал аудита содержит тексты задач, но не учётные данные.

Если Continue на том же хосте ходит в этот endpoint, корпоративный УЦ
указывается в нём через `requestOptions.caBundlePath`, а не через
`verifySsl: false`.

## Известные ограничения прототипа

- Рабочие-заглушки работают под тем же UID, что и оркестратор. Окружение и
  данные задачи им не передаются, но настоящий рабочий под тем же UID мог бы
  прочитать файл учётных данных или `/proc/<pid>/environ`. Настоящих рабочих
  нужно запускать под отдельным UID или в песочнице. В atrice рабочие и так
  живут в гостевой ВМ.
- `AuditLog.verify()` замечает правку и удаление в середине журнала, но не
  обрезку хвоста. Для этого нужна внешняя привязка: последний хеш нужно
  периодически отправлять в другое хранилище.
- Сессии MCP не истекают, версия протокола к сессии не привязывается.

## Следующие шаги (каждый требует согласования)

1. По итогам `probe` для LiteLLM (и при необходимости Ollama) выбрать модель и
   режим: tools или schema, и какой вид структурированного ответа.
2. Добавить читающий `SessionDirectory` поверх `sessions.py history`: стабильный
   `session_id` — это UUID разговора claude, записи берутся только со статусом
   `live`. Без записи в сессии.
3. Запись в управляемые сессии (`WorkerPool` для atrice) — отдельное решение о
   канале доставки и правах. Нынешний канал сессий по замыслу только читающий.
4. Хранить состояние сервиса на диске. Сейчас задачи живут в памяти, и после
   перезапуска защита от повторов начинается заново (аудит при этом сохраняется).
5. Для доступа к MCP не с loopback: OAuth 2.1 по спецификации MCP или mTLS на
   обратном прокси.
