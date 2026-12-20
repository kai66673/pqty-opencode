# Changelog

Формат — [Keep a Changelog](https://keepachangelog.com/ru/1.1.0/),
версии — [Semantic Versioning](https://semver.org/lang/ru/).

## [Unreleased]

План следующих версий — в [ROADMAP.md](ROADMAP.md).

### Added

- Контекстное меню по правому клику с составом действий по элементу: на
  блоке — Expand/Collapse (один уровень) и Expand all/Collapse all
  (поддерево), Copy, Open file/Copy path (по refs блока и по file-ссылке
  под курсором); на панели карточки — сворачивание/разворачивание всей
  карточки и «Copy card»; на пустом месте — по всей сессии. Неприменимые
  действия показаны неактивными; правый клик не сворачивает и не сдвигает
  current index.
- Наглядная отрисовка tool-блоков без новых сворачиваемых секций: shell —
  тело «$ команда» с bash-подсветкой; edit — настоящий git-патч из
  `meta.files[].patch` со счётчиками «(+13 −8)» в заголовке (difflib по
  old/new — только фолбэк без meta-патча); write — new-file diff с «(+N)»;
  read — тело без input JSON; grep/glob — паттерн в заголовке; в парных
  -/+ строках жирным выделяются только реально изменившиеся подстроки.
- Вложенная группировка шагов внутри assistant-карточек (как low-detail TUI):
  серия подряд идущих tool/thought шагов сворачивается в одну строку-сводку
  со счётчиками («9 commands, 1 edit, 9 thoughts»), разворачиваемую по клику
  до отдельных tool-заголовков; живые и ошибочные шаги остаются развёрнутыми.
  На реальной истории высота крупнейшей карточки упала 20546→11099 px.
- Карточка-ход стала цельной: `compaction` и `synthetic` внутри хода
  склеивают последующие assistant-сообщения с карточкой (compaction —
  NOTICE-маркер «Compaction», synthetic — TEXT-блок «Injected context»),
  `idle` больше не рисуется вовсе (молча закрывает ход). Реальная история:
  71 → 42 карточки без потери контента.
- Хоткеи списка карточек: Home/End — к началу/концу текущей карточки,
  Ctrl+Home/Ctrl+End — к первой/последней карточке списка (Ctrl+End включает
  режим следования за низом, как плавающая кнопка «↓»); клавиатурный подъём
  вверх снимает этот режим; формальный current item (`currentIndex`)
  перемещается при каждом переходе — на нём держатся стрелки/PageUp/PageDown.
- Текущая карточка списка обводится акцентной рамкой: сплошной Highlight,
  пока фокус на списке, полупрозрачной пунктирной, когда current устарел
  (фокус в поле ввода — обычное состояние) — видно, к какой карточке
  применятся клавиши навигации.
- Публичный API встраивания чата в обе стороны: сигналы `agentStateChanged`,
  `promptFinished(message_id, error)`; методы `send_prompt(text, attachments=None)`
  (программная отправка с одноразовыми вложениями, возврат стабильного id),
  `input_text`/`set_input_text`. Полная поверхность задокументирована в README.
- Различимые USER и ASSISTANT-карточки (ROADMAP B8): 3px акцентная полоса
  слева в цвет роли, собственная подложка у assistant (раньше — прозрачная),
  чуть подсиненная подложка user, жирный роль-бейдж в шапке. Только отрисовка:
  геометрия блоков и хит-тесты не менялись.

### Fixed

- Лишняя печатная «>» после каждого подсвеченного токена в rich-text:
  span→font конверсия съедала открывающий span-тег без завершающей «>»
  (fenced code в TEXT — с первого коммита; поймано на превью shell-тела).
- Обычный текст в карточках больше не рисует отдельную заголовок-строку
  «text [completed]» над каждым абзацем ответа (статус-заголовки остались
  только у гигантского свёрнутого текста).

### Changed

- Блоки shell/edit/read/grep сворачиваются по умолчанию (ROADMAP B7):
  завершённые TOOL-блоки этих орудий складываются независимо от длины тела
  (порог в 1200 символов больше не единственный повод); вместе с телом
  сворачивается и diff-блок у edit-орудий. Running-блоки остаются
  развёрнутыми, ручное разворачивание кликом — как раньше. На реальной
  сессии 935 из 938 TOOL/DIFF-блоков теперь свёрнуты.

## [0.1.1] - 2026-12-19

Только инженерная гигиена, рантайм не менялся (изменены лишь конфигурация
CI/репозитория и документация).

### Added

- CI (GitHub Actions): матрица Python 3.10/3.13, ruff + ruff format +
  basedpyright + pytest (offscreen, случайный порядок тестов с воспроизводимым
  seed'ом).
- Release-workflow: по тегу `v*` — `uv build` (wheel+sdist) и выкладка
  артефактов на GitHub Release.
- `CHANGELOG.md` (первая опись — v0.1.0); pytest-randomly в dev-группе
  (локально порядок воспроизводится: `--randomly-seed=last`).

## [0.1.0] - 2026-12-19

Первый релиз: этапы 1–5 плана (PLAN.md) и демо-хост.

### Added

- **Сетевой слой (V2 API):** `server.py` (discovery shared-сервиса +
  ManagedServer), `api.py` (REST-клиент на httpx), `sse.py` (SSEWorker на
  QThread, авто-реконнект), `store.py` (`OpenCodeSessionStore`: индексы,
  анти-гонка истории/стрима, reconcile, permissions, агент-стейт).
- **Маппер в карточки:** `cards.py` — Turn-группировка, BlockNode
  (TEXT/REASONING/TOOL/DIFF/SUBAGENT/NOTICE), вложенность субагентов.
- **GUI-слой:** `chat_model.py` (CardListModel + точечный dataChanged),
  `chat_controller.py` (ревизии, collapse-оверрайды, дебаунс пересчёта),
  `chat_delegate.py` (RecursiveCardDelegate: LRU-кэш QTextDocument,
  hit-rect'ы, сворачивание, копирование, markdown/Pygments/DIFF, линки
  путей с якорем на каждую визуальную строку), `chat_view.py` (ChatListView:
  NoSelection, полное поглощение прессов делегатом, sticky scroll).
- **Виджет целиком:** `OpenCodeChatWidget` — combo сессий, новая сессия,
  индикатор стейта, Abort, ввод (Enter/Shift+Enter/Esc), permissions-плашка,
  sticky-кнопка «↓ N», фоновая загрузка истории через QThreadPool.
- **Контекст и click-to-open (Этап 5):** `context.py`
  (`ChatContextProvider`/`build_attachments`), вложения `files[]` + полоса
  чипов с toggle; сигнал `fileRequested(path, line)` для линков в TEXT/TOOL,
  path-чипов TOOL/DIFF и чипов вложений.
- **Демо-хост:** `chat_app.py` (entry point `opencode-chat`) — сайдбар
  сессий, строка состояния (SSE/сервер), док «Файл» с подсветкой строки и
  provider'ом из выделения вьюера.
- **Тесты:** 101 тест (unit + offscreen GUI/E2E, полностью герметичные —
  fake-клиенты, живой сервер не нужен).
- **Инструменты:** `tools/audit_file_clicks.py` (аудит кликов по всем
  якорям файло-линков на реальной истории) и `tools/scroll_probe.py`
  (проба мёртвых зон и скролл-дельт внутри высоких карточек).
- **Документация:** `docs/api-v2-notes.md` (находки по V2 API),
  `docs/stage5-design.md` §9–§10 (дизайн и закрытые баги вью/хит-теста),
  `PLAN.md`, `ROADMAP.md`.

[Unreleased]: https://github.com/kai66673/pqty-opencode/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/kai66673/pqty-opencode/releases/tag/v0.1.1
[0.1.0]: https://github.com/kai66673/pqty-opencode/releases/tag/v0.1.0
