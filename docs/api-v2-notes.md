# OpenCode V2 HTTP API - проверенные заметки (v2.5.1)

Всё ниже проверено запросами к живому shared-сервису 2026-12-16.

## Отличия от исходного плана (V1 -> V2)

| План (V1) | Реальность V2 |
|---|---|
| `GET /session`, `POST /session` | `GET/POST /api/session` (cursor-пагинация; `order`+`cursor` вместе - 400) |
| `GET /session/{id}/message` | `GET /api/session/{id}/message` (parts в `content[]`: text/reasoning/tool) |
| `POST /session/{id}/prompt_async` | `POST /api/session/{id}/prompt` (тоже асинхронный; идемпотентен по `id`) |
| `POST /session/{id}/abort` | `POST /api/session/{id}/interrupt` (query `resume`) |
| Порт 4096, `OPENCODE_SERVER_PASSWORD` | Порт динамический; регистрация в `$XDG_STATE_HOME/opencode/service.json` (`url`, `pid`, secret). Basic-auth: логин строго `opencode` |
| `GET /event?directory=` | `GET /api/event` без directory; фильтр по `event.location.directory` на клиенте; query `types`; поток volatile; keepalive `: heartbeat` ~10 с |
| `message.part.delta` и т.п. | `session.text.started/delta/ended`, `session.reasoning.*`, `session.tool.input.called/progress/success/failed`, `session.step.*`, `session.execution.*`, `session.idle`, `permission.asked/replied`, `session.inbox.enqueued/delivered` |
| `patch`/`file` как parts | Диффы живут в tool-частях (`edit`/`write`...) + `snapshot.files` сообщения |

## Детали, важные для стрима

- `session.text.delta`: `{assistantMessageID, ordinal, delta}`; `ordinal` - счётчик
  частей **по типу** (per-kind), что используется в индексах `store.py`
  (`text:o0`, `reasoning:o0`, `tool:<call_id>`).
- `session.text.ended` / `session.reasoning.ended` несут полный текст части;
  финальная сверка всё равно идёт через `GET /api/session/{id}/message/{messageID}`
  (`session.step.ended` -> reconcile) - гарантия против потерь volatile-стрима.
- `session.tool.input.started` даёт `name`; `input.ended` - собранный JSON-вход;
  `tool.success/failed` - `content[]` (`{type:text}` и/или `{type:file,uri,mime}`).
- `permission.asked` -> `POST /api/session/{sid}/permission/{rid}/reply`
  c `decision: once|always|reject` - совпадает с планом.
- Субагенты: дочерние сессии (`parentID`), события приходят в общий поток;
  привязка к tool-блоку `subagent`/`task` - по порядку создания (см.
  `store._collect_child_cards`, кастомизируется колбэком `child_match`).
- `ManagedServer` (`opencode serve --port ...`) не трогает регистрацию
  shared-сервиса и видит общие сессии (общая база). Проверено: до/после - идентично.

## usage / tokens - грабля для метра контекста (проверено 2026-12-17)

- `session.usage.updated` несёт **накопленные итоги сессии**: `input`/`output`/
  `cache.read` суммируются по всем LLM-вызовам (проверено живьём: 2 вызова ->
  `cache.read` 490, затем 490+5502=5992; у рабочей сессии на счётчик выходило
  64M при лимите 262k). `id` сообщения в payload нет (`mid: None`).
- **Реальные per-message токены** (для метра контекста) приходят в
  `session.step.ended` (`assistantMessageID` + `tokens`) и в истории
  `GET /api/session/{id}/message`.
- Объект сессии в списке (`GET /api/session`) тоже содержит cumulative
  `tokens`/`cost` - не путать с per-message.
- Поэтому store хранит `session.usage.updated` отдельно (`session_usage()`),
  в записи сообщений не смешивает; метр строится только на step.ended/истории.

## prompt-вложения (проверено живьём 2026-12-17, OpenAPI с shared-сервиса)

- `POST /api/session/{id}/prompt` принимает `files: [PromptInput.FileAttachment]`:
  `{"uri": ..., "name"?, "description"?, "source"?, "mention"?}` (required только `uri`).
- `uri` - URL **на стороне сервера**: `file:///abs/path` (файл/директория),
  `file:///abs/path?start=N&end=M` (строки текстового файла), `data:<mime>;base64,...`,
  или `media:`-ref из сообщения. Лимит 20 MiB. Сервер сам читает file:// -
  клиент передаёт только URI (проверено: range строки попал в контекст модели).
- В истории вложения лежат в user-сообщении как `files: [{data(base64), mime,
  name, source:{type:inline|uri, uri}}]` - `normalize_raw` уже складывает их в
  `MessageRecord.attachments["files"]`.
- `agents`/`skills` - массивы `{name, mention?}` (@-упоминания, отдельный field).

## Tool-result: state.content[] против state.output (замерено живьём 2026-12-20)

Жалоба пользователя на «кракозябры» в shell-блоке (`M-PM-2M-QM-^K…`) оказалась
корректным выводом самой команды: это `cat -A`, который UTF-8 байты кириллицы
намеренно печатает побайтовыми escape-нотациями. Виджет показывает вывод
инструмента дословно; регресс наverbatim-проходимость не-ASCII (кириллица,
«», em-dash, многострочная команда git commit + cat-A-вывод) через
Pygments/span→font — test_shell_body_non_ascii_survives_verbatim.

Форма результата в живой сессии (925 сообщений): у ВСЕХ completed-тулов
результат лежит в `state.content[]` (TextPart-ы), а `state["output"]` —
пустая строка (644/645 completed shell; у edit в output пустой, но есть
`state.metadata.files[].patch`, см. C18). SSE-`tool_result` такой же:
store забирает `data.content`. Тем не менее V2-типы объявляют `output: string`,
поэтому нормализатор (`tool_segment_from_raw`) предпочитает `content[]`, но
падает на `output`, если `content` отсутствует — вывод тула не должен теряться
молча (тесты test_tool_output_string_fallback / test_tool_output_content_wins_over_string).

## Forms (вопросы агента): contract (проверено живьём 2026-12-20, сервер 2.6.4)

Инструмент ``question`` сервер **перехватывает**: TOOL-часть в истории имеет
``executed: false`` и живёт своей жизнью, а для ответа создаётся **Form**
(``frm_…``). Документация V2 встроена в бинарь ``opencode.exe`` (секции
``api/form.md``, ``api/session/form.md`` — доставали из ``strings``).

**REST** (все под ``/api``): ``GET /api/form`` (pending по локации),
``GET /api/session/{sid}/form`` (pending форм сессии, ``{"data": Form.Info[]}``),
``GET /api/session/{sid}/form/{fid}`` (``Form.Detail`` с ``state``),
``POST .../form/{fid}/reply`` с телом ``{"answer": {key: value}}`` → **204 no content**.
``Form.Info = {id, sessionID, title, metadata?, fields[]}``; поля: ``string``
(у одиночных вопросов — с ``options[{value,label,description}]`` и ``custom: true``),
``multiselect`` (вопросы ``multiple: true``; ``minItems/maxItems``, ``custom``),
``boolean``, ``number``, ``integer``, ``external`` (url, недоступен для ответа);
общие атрибуты ``key/title/description/required/hidden/default`` и условности
``when: [{key, op: eq|neq, value}]``. ``Form.State = pending | answered{answer} | cancelled{message?}``.

**Живая последовательность SSE** (вопрос на 1 поле, замерено на scratch-сессии):
``session.tool.input.started → input.ended → session.tool.called (executed:false)
→ form.created``; ответ: ``POST reply 204 → form.replied (data: {id, sessionID,
answer}) → session.tool.success`` (boilerplate-текст «User has answered…» в
``content[]`` + ``metadata.answers`` — список списков по порядку вопросов).
Внешняя отмена — ``form.cancelled``. **Ключевой грабель:** у ``form.created``
НЕТ ``data.sessionID`` — весь payload (включая сессию) вложен в ``data.form``,
роутинг/бак buffering обязаны читать ``data.form.sessionID`` (в сторе —
``_event_session_id``).

**Tool-часть** в истории: пока form не отвечен, статус ``running`` (input уже
полный — вопрос виден в транскрипте до плашки ответа); после — ``completed``,
``metadata.answers[i]`` = выбранные значения (для ``custom`` — напечатанный
текст отдельным элементом). ``form.metadata = {kind: "question", tool:
{messageID, id}}`` — ссылка на TOOL-часть в той же сессии (идентификатор
``call_…``).

### Гонка нескольких клиентов за ответ на форму (проверено живьём, 2.6.4)

Одну форму могут попытаться ответить несколько клиентов (TUI + наш виджет
и т.д.). Разрешает это **сервер**, порядок такой (каждая ветка замерена
отдельно на scratch-сессиях):

- первый ``POST .../form/{fid}/reply`` → 204, остальные →
  **409 ``FormAlreadySettledError``** («Form already settled: frm_…»);
- ответ на несуществующую/уже удалённую форму → **404 ``FormNotFoundError``**;
- кривое тело (например ``{"answer": 42}``) → **400 ``InvalidRequestError``**
  («Expected Form.Answer at ["answer"]») — форму не трогает.

Эхо ``form.replied`` по SSE идемпотентно: второй/сторонний ответ приходит
всем подписчикам, ``state.metadata.answers`` в TOOL-части — значения
**победившего** клиента. `GET .../form` (pending list) после ответа — пусто;
``GET .../form/{fid}`` отвечает и после settle (``state: answered``).

Вывод для клиента: 404/409 — это «форму уже решили (возможно, не мы)»:
локально снимаем молча, без ошибок; 400/транспорт — оставляем pending
(пользователь может ретраить). При (пере)загрузке сессии pending-список
сервера авторитетен: локальные записи, исчезнувшие из него, вычищаются
(ответ пришёл, пока SSE был слеп), а формы, рождённые уже буферизованными
``form.created``, от чистки защищены — снимок берётся до реплея буфера.

## Управление сессиями: rename/delete/поиск/сортировка (проверено живьём 2026-12-20, сервер 2.6.4)

- ``PATCH /api/session/{id}`` телом ``{"title": "..."}`` -> **204 пустое**;
  переименование видно следующим ``GET``. ``PUT`` не роутится (404) — PATCH
  единственный глагол переименования.
- ``DELETE /api/session/{id}`` -> **204**; повторный GET -> 404 c
  ``{"_tag": "SessionNotFoundError", ...}`` (уже удалённая сессия отличается
  от сетевой ошибки именно тегом/404).
- SSE за обоими действиями следуют события ``session.renamed`` и
  ``session.deleted`` (подтверждено прослушиванием потока) — стор чистит кэш
  списка и поднимает ``sessionListChanged``; локальная инвалидация в
  ``rename_session``/``delete_session`` при этом обязательна: SSE может быть
  не подключён (хост без worker'а) или отстать.
- ``GET /api/session`` фильтрует по названию параметром ``search=``
  (подстрока, регистронезависимо — для сайдбара хватает и серверного
  фильтра, и мгновенного клиентского по уже загруженным строкам).
- ``order=asc|desc`` сортирует **по ``time.updated``** (не по id/created:
  в desc первым идёт старый-по-созданию, но свежий-по-активности ид);
  ``asc|desc`` — единственные значения (``updated_desc`` -> 400
  InvalidRequestError), и ``order``+``cursor`` вместе по-прежнему 400.
  Неизвестные параметры (``sort``, ``sortBy``) сервер молча игнорирует.
- Объект сессии несёт ``time: {created, updated, busy, idle, viewed}`` —
  активность строки списка рисуют по ``updated``.

## Пагинация сообщений: `GET /api/session/{id}/message` (проверено живьём 2026-12-21, сервер 2.6.6)

- Порядок по умолчанию — **``order=desc``** (свежие первыми); ``limit``
  по умолчанию 200.
- ``limit`` жёстко ограничен **200**: ``limit=250`` ->
  ``InvalidRequestError``. Клиент клампит вверх (`MAX_MESSAGE_PAGE`).
- ``cursor.next`` продолжает обход в порядке ПЕРВОГО запроса: desc-обход
  даёт ровно ``reversed``(asc-обхода), перекрытий нет.
- ``order`` + ``cursor`` вместе — **400** (та же грабля, что и
  ``/api/session``): follow-up-страницы шлются только ``cursor=``,
  без ``order``.
- Практика клиента: хвост окна — ``?limit=N&order=desc`` (ответ
  разворачивается в хронологию для стора), далее старые страницы —
  синхронный обход по ``cursor``. Курсор, не сдвинувшийся за страницу,
  или пустая страница завершают обход (защита от «залипшего» курсора).
