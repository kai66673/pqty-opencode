# PLAN.md — уточнённый план (V2 API, живой аудит v2.5.1)

Оригинальный `plan.txt` опирался на V1 API. Уточнения по реальному V2 API
зафиксированы в `docs/api-v2-notes.md` (проверено запросами к живому сервису).
Здесь — статус, скорректированная декомпозиция и критерии готовности.

## Архитектура

```
PySide6-приложение
  └─ GUI (Этап 3/4): OpenCodeChatWidget
       ├─ CardListModel (QAbstractListModel)   ← rows = MessageCard
       ├─ RecursiveCardDelegate                ← рисует BlockNode-дерево
       ├─ ChatController                       ← ревизии карточек, collapse-состояния
       └─ OpenCodeSessionStore (main thread)   ← единственный источник истины
              ▲ Qt signals (auto-queued)
              │  SSEWorker (QThread)  ← GET /api/event (volatile, heartbeat ~10s)
              │
  opencode HTTP server (shared-service discovery ИЛИ ManagedServer)
```

- Состояние хранит только стор; GUI-слой идемпотентно перекладывает его в модель.
- REST сейчас синхронный (main thread) — в Этапе 4 загрузка истории уйдёт
  в `QThreadPool`, чтобы GUI не подвисал на больших сессиях.

## Этап 1 — Сеть и стор — ГОТОВО ✅

- `server.py`: discovery shared-сервиса через
  `$XDG_STATE_HOME/opencode/service.json` (url/pid/secret; Basic-auth логином
  `opencode`) + `ManagedServer` (свой `opencode serve`, общий DB, регистрация
  shared-сервиса не трогается — проверено).
- `api.py`: `GET/POST /api/session` (cursor-пагинация; `order`+`cursor` вместе —
  400), `…/message` (+пагинация), `…/prompt`, `…/interrupt`, `…/permission*`.
- `sse.py`: `SSEWorker(QThread)`, автопереподключение с backoff, остановка флагом +
  close-клиента (heartbeat-комментарии сервера ~10с гарантируют пробуждение
  чтения; `terminate()` не используется).
- `store.py`: идемпотентные индексы `messages[sid][msgID]` и сегменты
  `text:o<ord>` / `reasoning:o<ord>` / `tool:<call_id>` (ordinal — счётчик по
  типу части, подтверждено live); буферизация событий при загрузке истории +
  replay со стражем «ordinal уже покрыт снапшотом»; финальный reconcile через
  `GET …/message/{messageID}` на `session.step.ended`; дедупликация по id
  событий; permissions подгружаются сразу после истории; агент-стейт
  running/waiting_permission/idle.

Критерий из плана выполнен: приложение подключается, события идут в консоль без
дублей; живой тест: 9 символов в стриме = 9 символов в финальном TEXT-блоке.

## Этап 2 — Маппер в карточки — ГОТОВО ✅

- `cards.py`: `build_cards()` — user → простая карточка;
  последовательные assistant-сообщения одного хода → одна карточка.
- Маппинг: text → TEXT; reasoning → REASONING (свёрнут по умолчанию);
  tool → TOOL (статус running/completed/error, автосворачивание >1200 символов
  или `meta.truncated`); file-tools с unified-diff во входе → отдельный DIFF
  (+ `refs["path"]` для Этапа 5); субагент-тулзы (`subagent`, `task`...) +
  дочерние сессии → SUBAGENT с вложенными карточками (уровень 2+);
  `snapshot.files` → `meta.files`.
- Проверено live на сессии с 2 субагентами (уровень 2 виден).

## Этап 3 — ChatListView + RecursiveCardDelegate — ГОТОВО ✅

### Что было запланировано (выполнено)

1. **ChatController + CardListModel**
   - Ревизия карточки = hash(id, len блоков, статусы, collapse-биты).
   - Слот `messageChanged(sid,mid)`: пересобрать только задетую карточку,
     `dataChanged(row, row, [Qt.SizeHintRole])` только для неё; троттлинг
     `QTimer` ~70мс.
   - Пользовательские collapse-состояния живут в контроллере
     (`block_id -> bool`), маппер даёт только дефолты — состояния не теряются
     при обновлении стрима.
2. **Delegate**
   - Кэш: `card (id, revision, width, collapse-набор) → QTextDocument + size`;
     LRU ~200 записей; Markdown через `markdown`, код — Pygments → HTML внутри
     `<pre><code>`; DIFF-линии `+/-` красятся на paint.
   - `resizeEvent` → debounce 120мс → пересчёт кэша видимых карточек.
   - `editorEvent`: hit-rect'ы заголовков кэшируются при paint; клик по
     заголовку — сворачивание/разворачивание карточки и отдельных блоков;
     hover → `PointingHandCursor` (mouseTracking), кнопка «Копировать» у
     TEXT/TOOL/DIFF-заголовков → `QApplication.clipboard`.
3. **Тесты**: offscreen (`QT_QPA_PLATFORM=offscreen`) — диффы модели,
   кэш документа, hit-тесты.

Критерий: 500+ сообщений — плавный скролл; сворачивание на всех уровнях;
ресайз без фризов видимой области.

Реализовано и проверено (33 теста, offscreen):
- `chat_model.py`: `CardListModel` (роли `CardRole`/`RevisionRole`, точечные
  mutators) + общий `iter_blocks` (стабильные id блоков `card#i/j`).
- `chat_controller.py`: `ChatController` — ревизии (kind/title/status/длина/
  collapse-биты), collapse-оверрайды живут в контроллере (дефолты маппера
  фиксируются при первой встрече — общие mutable-объекты кэша детей не ломаются),
  дебаунс 70 мс, дифф-синхронизация (append хвоста / remove хвоста / точечные
  replace+dataChanged, полный reset только на смене сессии или расхождении в
  середине), реакция на события детей (SUBAGENT-сессии).
- `chat_delegate.py`: `RecursiveCardDelegate` — LRU-кэш 200 записей по
  ключу `(card_id, revision, width)`, layout-записи содержат header/copy/body
  rect'ы (hit-тесты бесплатно), markdown→Qt-rich-text с Pygments-цветом через
  `<font>`, DIFF с раскраской +/- прямо в HTML, TOOL/REASONING mono-пре,
  клик по header — сворачивание, клик по иконке — копирование в clipboard
  (работает и на свёрнутых блоках), hover-курсор; SUBAGENT сворачивает всё
  поддерево. Важные грабли: шрифты копировать из option (C++-владение),
  ширина layout'а ограничена viewport (иначе QListView разгоняет widths по
  кругу), тестовые view — дочерние виджеты (offscreen переопределяет
  top-level геометрию вопреки fixed-width).
- `chat_view.py`: `ChatListView` — ресайз-дебаунс 120 мс → `relayout_now()`
- Пост-финишные фиксы после живого прогона на рабочем столе:
  **`QTextDocument.drawContents(painter, rect)` не позиционирует документ** —
  rect это клип в координатах painter, а doc рисуется из своего (0,0); тела
  всех блоков молча не рисовались (дыры вместо вывода). Правильно: save →
  setClipRect(body_rect) → translate(body_rect) → drawContents() без rect.
  Регресс-тест на пиксели внутри body_rect. Плюс: тема-aware цвета тел
  (dark палитра → Pygments `native`, DIFF/NOTICE светлее, неокрашенные runs
  через `<div style="color:palette-Text">`; тема входит в ключ layout-кэша),
  и demo-окно теперь с QVBoxLayout (tiling WM ломал фиксированную геометрию).
  (clear кэша + touch_all + перезапрос layout'а), `item_option()` helper.
- Стор для этого этапа: двухуровневый кэш карточек субагентов
  (child-list + raw-history + built-cards с fingerprint), локальная история
  детей вместо REST при live-стриминге (слияние snapshot+live по id),
  инвалидация на session.* события.
- Live-проверка GUI на реальной сессии `mc` (shared-сервис, `--children`):
  137 строк, 2 SUBAGENT-блока (55 и 112 вложенных записей layout'а),
  скриншоты 900x680 с цветным содержимым; `demo --gui --screenshot PATH`.


## Этап 4 — Интерактив и управление — ГОТОВО ✅

- `OpenCodeChatWidget` (точка встраивания): header (переключатель сессий,
  создание новой, индикатор стейта), список, ввод (`Enter` — send,
  `Shift+Enter` — newline, `Esc` — abort), кнопка Abort.
- Permissions — встроенная плашка в конце списка (не модалка): action,
  resources, «Разрешить один раз / Всегда / Отклонить» →
  `store.reply_permission(...)`.
- Sticky scroll: автоскролл если `maximum - value <= 40px`, иначе плавающая
  кнопка «↓ Вниз» со счётчиком новых сообщений.
- Загрузка истории — фоновый `QThreadPool`-worker (снять main-thread freeze;
  частично смягчено: кэши стора и дебаунсы GUI уже сняли основную нагрузку).
- Уточнить привязку субагентов: вместо порядковой эвристики — id дочерней
  сессии из metadata tool-блока (проверить live, при отсутствии — оставить
  колбэк `child_match`).

Реализовано и проверено (11 новых тестов + живой E2E, всего 47 тестов):
- `chat_widget.py`: `OpenCodeChatWidget` — combo сессий (+фоновый список),
  «Новая» (создание и переключение), индикатор стейта (idle/running/waiting
  permission по `agentStateChanged`), Abort; `ChatInput` (Enter — send со
  стабильным `msg_q…` idempotent message_id, Shift+Enter — newline, Esc —
  interrupt); `PermissionsBar` — не-модалка внизу списка: action+resources и
  кнопки «Разрешить / Всегда / Отклонить» → `store.reply_permission`
  (оптимистичный resolve скрывает плашку до SSE-эха).
- Фоновая загрузка: `QThreadPool` + `QRunnable`, **только REST в воркере**;
  результаты — Signal'ом в GUI-поток (связка строго на bound-слоты self:
  bare-lambda выполнялся бы в worker-потоке и трогал бы виджеты), store
  принимает `prefetched=(messages, permissions)`. Держим сильные ссылки на
  задачи (`self._tasks`): PySide GC'ит Python-обёртку QRunnable вместе с
  её Signal-объектом посреди run() («Signal source has been deleted»).
- Sticky-scroll в `ChatListView`: пин низа через рост диапазона
  (`rangeChanged`: максимум вырос и мы были у старого низа → догоняем после
  отложенной layout'ом прокрутки; фикс фриза «пингнул максимум раньше
  лэйаута»), кнопка «↓ N» со счётчиком новых строк, юзер-жест (pressed /
  скролл вверх) снимает пин.
- Store для этапа: `prefetched` в `load_session`, `create_session`
  (+инвалидация кэша списков), `client`-свойство.
- `demo --gui --chat` — интерактивный режим; живой E2E: создание новой
  сессии через виджет, реальный prompt, стрим «OK-WIDGET» в карточку с
  [streaming]-бейджами, стейт idle→running→idle, скриншот подтверждён.
- Привязка субагентов метаданными tool-блока: live-проверка mc-сессии
  подтвердила текущую эвристику (55/112 вложенных записей корректны),
  явного child-session id в metadata нет — остаётся колбэк `child_match`.


Критерий: prompt/abort/переключение живых сессий, подтверждения команд,
умный автоскролл; GUI не замирает на больших историях.

## Этап 5 — Интеграция с приложением-хостом

**Дизайн:** `docs/stage5-design.md` (проверенный формат prompt-вложений -
`docs/api-v2-notes.md`, секция «prompt-вложения»).

**СТАТУС: готов полностью (5.1–5.5).**

- 5.1 `opencode_qt/context.py`: структурный протокол `ChatContextProvider`
  (`current_file() / selection() / diagnostics()`), `ContextPolicy`, чистая
  `build_attachments()` (порядок selection→file→diagnostics, дедуп, лимиты).
  Тесты `tests/test_context.py`.
- 5.2 `OpenCodeChatWidget.set_context_provider()` + полоса чипов над полем
  ввода (poll 1500 мс + debounce), toggle чипа = «не отправлять»; отправка —
  фоновая `_PromptTask`, `files=[{uri,name}]` только при непустых вложениях.
- 5.3 click-to-open: `linkify_paths()` (TEXT/TOOL-тела) и path-чипы в
  заголовках TOOL/DIFF; якорные rect'ы кэшируются с layout'ом; хит-тест раньше
  свёртки; PointingHand + подсветка ховера; каскад сигнала
  delegate → `ChatListView` → публичный `OpenCodeChatWidget.fileRequested(path, line)`.
  base_dir = `store.session_directory(sid)` (fallback: директория стора).
- 5.4 USER-карточки: чип-блоки `BlockKind.ATTACH` («📎 name[:line]») из
  `attachments["files"]`; `file://`-источники кликабельны (refs abs+line),
  `data:` — нет; чипы попадают в ревизию карточки.
- 5.5 демо-хост: док «Файл» (`QPlainTextEdit` read-only, ≤2 MiB, подсветка
  строки + centerCursor, заголовок «Файл — имя :N») как цель `fileRequested`
  и он же `ChatContextProvider` (выделение вьюера = selection-вложение).
  E2E-тест `test_send_carries_host_selection_attachment` + живой смоук.

Тесты: `pytest -q` = 90 (новая грабля-регрессия: `lineForTextPosition` у
`block.layout()` — блок-относительная; невалидный `QTextLine` = сегфолт, см.
`docs/api-v2-notes.md`). Критерий этапа выполнен: контекст уходит в промпт,
клик по пути открывает файл в хосте.

## Риск-реестр

| Риск | Решение |
|---|---|
| Volatile SSE теряет дельты | reconcile по финальному сообщению (реализовано) |
| Две сервер-процессы на одной SQLite (shared + managed) | по умолчанию shared; managed — изолированный сценарий |
| Тормоза делегата на 500+ карточках | LRU-кэш документов + троттлинг + точечный dataChanged |
| Карточка-«монстр» > 32767 px (qint16 высоты строки в QListView) | делегат режет layout на 30000 px c плашкой-truncation; гигантские TEXT сворачиваются маппером (TEXT_COLLAPSE_CHARS=8000) |
| Три разных option-width у одной карточки (sizeHint 734 / paint 722 / события 734) — измерение, отрисовка и хит-тест шли разными раскладками; расхождение росло с числом строк | `_effective_width` канонизирует ширину (paint-конвенция vp−2*spacing), paint ставит setClipRect по строке; stage5-design §10.1 |
| Делегат съедал press на хедерах (рамка залипала), а выделение строки при клике скроллило вью к верху высокой карточки — дезориентация; позже тот же прыжок давали и «пустые» клики (пресс утекал в QListView: current index → scrollTo/AlignAuto по айтему выше вьюпорта) | пресс внутри карточки поглощается делегатом полностью (любой left-пресс по валидному индексу), `NoSelection`, selected-fill вычищен; sticky-unpin — event filter viewport'а; см. stage5-design §10–§10.4 |
| Дефолт свёртки «замерзал» на первом увиденном состоянии: застримившийся блок (running → нельзя складывать) оставался развёрнутым навсегда, даже когда маппер после завершения хотел сложить | `_apply_overrides` сверяет текущее предпочтение маппера с записанным дефолтом: смена мнения маппера сбрасывает замерзший дефолт (и stale override); ручной toggle пользователя выживает, пока предпочтение маппера не менялось. Регрессия `test_streamed_giant_block_auto_folds_when_finished` |
| Перенесённый на несколько строк путь-ссылка имел хит-зону только по первой строке — клики по «хвосту» ссылки не мапились | `_token_rects` отдаёт по rect'у на каждую визуальную строку токена; ловушки PySide6 (`doc.find().position()` = конец совпадения; `QTextLine.cursorToX` = позиции в масштабе блока) — в коде и stage5-design §10.2; сверка якорей на реальных данных: аудит кликов (ok=6 miss=0); регрессии `tests/test_wrapped_links.py` + `test_wrapped_path_anchor_covers_every_visual_line` |
| Потеря collapse-состояний при стриминге | collapse живёт в контроллере, не в маппере |

## Порядок работ

1. Этап 3: ChatController + CardListModel + delegate (кэш, сворачивание).
2. Этап 3: интерактив делегата (копирование, hover, DIFF-раскраска).
3. Этап 4: виджет целиком (сессии, статус, Abort, permissions, sticky scroll).
4. Фоновая загрузка истории.
5. Этап 5: контекст + fileRequested.
6. Live-тесты с маркером `live` (пропускаются без сервера).
7. Доработки после v0.1.0 — см. `ROADMAP.md`.
