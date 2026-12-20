# opencode-qt

[![CI](https://github.com/kai66673/pqty-opencode/actions/workflows/ci.yml/badge.svg)](https://github.com/kai66673/pqty-opencode/actions/workflows/ci.yml)

PySide6-виджет для встраивания OpenCode-агента (V2 HTTP/SSE API) в PySide6-приложение.
План этапов - в `PLAN.md`; фактические V2-эндпоинты и расхождения с планом - в
`docs/api-v2-notes.md` (проверено на живом opencode v2.5.1).

## Статус

| Этап | Что готово |
|---|---|
| 1. Сеть и Store | `server.py` (discovery shared-сервиса + ManagedServer), `api.py` (REST), `sse.py` (SSEWorker(QThread)), `store.py` (OpenCodeSessionStore: индексы, анти-гонка, reconcile, permissions, агент-стейт) |
| 2. Маппер | `cards.py`: `build_cards()` - Turn-группировка (ход цельный: compaction/synthetic склеивают, idle невидим; activity-группы шагов со счётчиками «2 commands, 1 edit»; наглядные tool-блоки: «$ cmd» с подсветкой, реальные патчи edit со счётчиками), BlockNode (TEXT/REASONING/TOOL/DIFF/SUBAGENT/NOTICE), вложенность субагентов |
| 4. Интерактив | `chat_widget.py`: `OpenCodeChatWidget` - combo сессий, новая сессия, индикатор стейта, Abort, ввод (Enter/Shift+Enter/Esc), permissions-плашка, плашка ответа на вопросы агента (FormsBar), sticky-scroll «↓ N», фоновый REST через QThreadPool |
| 3. GUI-слой | `chat_model.py` (CardListModel+iter_blocks), `chat_controller.py` (ревизии, collapse, дебаунс, дифф-синхронизация), `chat_delegate.py` (LRU-кэш QTextDocument, hit-rects, копирование, markdown/Pygments/DIFF), `chat_view.py` (ChatListView + relayout) |
| 4b. Хост-GUI | `chat_app.py` (запуск: `opencode-chat`): сайдбар сессий, строка состояния (SSE/сервер), меню — демо-хост виджета |
| 5. Интеграция | `context.py` (`ChatContextProvider`/`build_attachments`), вложения в send (`files[]`) + полоса чипов с toggle и пользовательскими аттачами (📎-выбор, drag&drop, ✕/«очистить», автоочистка после отправки); click-to-open: `fileRequested(path, line)` (линки в TEXT/TOOL, path-чипы TOOL/DIFF, чипы вложений `📎` в USER-карточках); хост `chat_app.py`: док «Файл» (подсветка строки) + provider из выделения вьюера |

Статус зафиксирован тегом `v0.1.0` (101 тест, ruff/format/basedpyright чистые).
План доработок: [ROADMAP.md](ROADMAP.md); разбор геометрических граблей вью и
хит-теста — [docs/stage5-design.md](docs/stage5-design.md) §9–§10.

## Установка (uv)

```bash
uv venv && uv sync                   # окружение + пакет в editable-режиме
uv run pytest                        # тесты (dev-группа подтягивается автоматически)
```

## Демо (Этап 1+2, без GUI)

```bash
uv run python -m opencode_qt.demo                          # список сессий + карточки
uv run python -m opencode_qt.demo --session ses_...        # конкретная сессия
uv run python -m opencode_qt.demo --children               # + субагенты (уровень 2)
uv run python -m opencode_qt.demo --new --prompt "2+2?"    # живая отправка + стриминг
uv run python -m opencode_qt.demo --managed                # поднять свой `opencode serve`
uv run python -m opencode_qt.demo --gui                    # живое GUI-окно чата (ридер)
uv run python -m opencode_qt.demo --gui --chat             # интерактивный чат (ввод/сессии)
uv run python -m opencode_qt.demo --gui --chat --prompt "2+2?"  # + промпт в живую сессию
QT_QPA_PLATFORM=offscreen uv run python -m opencode_qt.demo \
    --session ses_... --children --gui --screenshot out.png  # headless-скриншот
```

Подключение: по умолчанию - discovery shared-сервиса
(`$XDG_STATE_HOME/opencode/service.json`, Basic-auth логином `opencode`).
Явный сервер: `--url http://127.0.0.1:PORT --server-password <значение>`.

## Демо-приложение (хост виджета)

Полноценное окно вокруг `OpenCodeChatWidget`: панель сессий (поиск по
названию, переименование F2 и удаление Del из контекстного меню, сортировка
по активности со штампом времени), док «Файл» (read-only просмотрщик — цель
кликов по путям в чате и источник контекста: выделенные строки уходят в
промпт как `files[]`-вложение), статус-бар (SSE, адрес сервера), меню
(Ctrl+N новая сессия, Ctrl+R обновить список). Хост запоминает последнюю
сессию и раскладку окон/доков — следующее окно открывается там, где вы
закончили.

```bash
uv run opencode-chat                       # запомненная сессия + список слева
uv run opencode-chat --session ses_...     # конкретная сессия
uv run opencode-chat --managed             # поднять свой `opencode serve`
```

Класс `ChatDemoWindow` экспортируется из пакета — его можно встроить или
взять как образец для своего приложения-хоста.

## Тесты, линтинг, типы

```bash
uv run pytest              # 237 юнит- + offscreen GUI/E2E-тестов (сервер не нужен);
                           # порядок случайный (pytest-randomly), локально воспроизводится:
                           # --randomly-seed=last (уже в addopts)
uv run ruff check .        # линтер (конфиг в pyproject.toml)
uv run ruff format .       # форматтер (единый стиль)
uv run basedpyright        # типы (basedpyright, recommended)
```

Все гейты прогоняются в CI (GitHub Actions, `.github/workflows/ci.yml`) на
Python 3.10 и 3.13, headless-Qt (`QT_QPA_PLATFORM=offscreen`). Изменения —
в [CHANGELOG.md](CHANGELOG.md).

## Диагностика (логирование)

Библиотека только пишет записи через стандартный `logging` (поддерево
логгеров `opencode_qt`) и никогда сама не настраивает обработчики — это
дело хоста. Для своих хостов есть готовая кнопка: `setup_logging()`
(уровень DEBUG включает диагностику вида press-dbg / геометрия-аудит; по
умолчанию уровень берётся из `OPENCODE_QT_DEBUG=1`, формат — компактный,
с миллисекундами и именами потоков). Хосты `opencode-chat` и
`opencode_qt.demo` вызывают её сами, так что привычный рычаг работает:

```bash
OPENCODE_QT_DEBUG=1 uv run opencode-chat --session …   # DEBUG-диагностика в stderr
```

Встраиваясь как библиотека, настраивайте логгер `opencode_qt` как угодно
своему — код диагностики ключуется от эффективного уровня, а не от
окружения. (Например: `setup_logging(debug=True)` или
`logging.getLogger("opencode_qt").setLevel(logging.DEBUG)` + свой handler.)

## Быстрый старт (как библиотеки)

```python
from PySide6.QtCore import QCoreApplication
from opencode_qt import (
    OpenCodeClient,
    OpenCodeSessionStore,
    SSEWorker,
    discover_service,
    render_cards,
)

app = QCoreApplication([])
info = discover_service()
client = OpenCodeClient(info)
store = OpenCodeSessionStore(client, directory="/path/to/project")
worker = SSEWorker(client.stream_client())
store.attach_worker(worker)
worker.start()

store.load_session("ses_...")
print(render_cards(store.build_cards("ses_...", include_children=True)))
worker.stop()
```

## Публичный API чата (встраивание, обе стороны)

Горячие клавиши списка карточек (когда фокус на списке): Home/End — к
началу/концу текущей карточки, Ctrl+Home/Ctrl+End — к первой/последней
карточке; Ctrl+End включает следование за низом (как кнопка «↓»). Текущая
карточка обведена акцентной рамкой: сплошной, пока фокус на списке, и
полупрозрачной пунктирной, когда фокус ушёл (например, в поле ввода) — она
показывает, к какой карточке применятся клавиши.

Правый клик открывает контекстное меню, состав действий зависит от элемента
под курсором: на блоке — Expand/Collapse (один уровень) и Expand
all/Collapse all (по поддереву блока), Copy, а если блок ссылается на файл —
Open file/Copy path (то же работает для file-ссылок под курсором); на фоне
карточки — сворачивание самой карточки целиком (см. ниже) плюс сворачивание
всех блоков внутри и Copy card; на пустом месте списка — по всей сессии
(отдельно блоки и карточки-ходы). Неприменимые действия показаны неактивными.

Карточка-ход (assistant) умеет сворачиваться целиком: свёрнутая карточка —
шапка (agent/model) и одна summary-строка с итогом хода («6 commands, 1
edit · done — all wrapped»), клик по ней разворачивает ход обратно.
Гигантские завершённые ходы сворачиваются автоматически (живые и ошибочные —
никогда); свёртка всех карточек сжимает реальную сессию примерно в 17 раз.
Внутренние свёртки (группы шагов, tool-блоки) — независимый слой: свёртка
карточки их не трогает и разворот восстанавливает всё как было.

К чип-полосе над полем ввода можно прикрепить свои файлы: кнопка «📎 файл»
(несколько за раз, диалог запоминает последнюю папку) или перетаскивание
файлов прямо на поле ввода. Каждый файл — чип-пилюля с крестиком ✕ (убрать
навсегда), рядом кнопка «очистить» (убрать все); лимит — 12 файлов. После
того как сообщение с файлами принято сервером, вложения очищаются сами;
при ошибке отправки черновик остаётся для ретрая. Файлы за пределами папки
сессии тоже работают — сервер читает их и передаёт агенту.

Контекстные чипы хоста (выделение в редакторе, диагностика) — отдельный слой
полосы, с тоглом on/off на отправку. Само по себе открытие файла (клик по
ссылке из чата) во вложения не попадает: `ContextPolicy.attach_current_file`
по умолчанию выключен — открытие чтобы прочитать, не равно «прикрепить»;
хостам с IDE-ambient-контекстом включается явно. В демо-хосте тот же явный
жест — меню «Файл → Прикрепить текущий файл» (Ctrl+T).

Когда агент задаёт вопрос (`question`-тул), в транскрипте он печатается
диалогом — заголовок и варианты ответов, выбранные помечены ✓, невыбранные
остаются видны (·). Пока ответ не дан, над полем ввода появляется плашка
ответа: варианты (с описаниями), мультивыбор, «свой вариант…», кнопки
ответа; «Ответить» активна, только когда на все поля есть ответ. Несколько
вопросов в одном вызове — вкладки по вопросу плюс финальная вкладка
«Ответить» со сводкой выбранного (как в TUI). Если ответил другой клиент
(например, открытый рядом TUI), плашка просто закрывается: гонку ответов
разрешает сервер. Индикатор состояния подсвечивает ожидание
(«waiting answer»), вопрос учтён в сводке хода («2 commands, 1 question · …»).

`OpenCodeChatWidget(store)` — самодостаточная панель чата; взаимодействие с
приложением-хостом идёт только через эти сигналы/методы (продвинутый сценарий
демо-хоста `ChatDemoWindow` — живой пример их использования).

**Чат → хост (сигналы)**

| Сигнал | Смысл |
|---|---|
| `sessionChanged(session_id)` | хост переключил/создал сессию |
| `fileRequested(path, line)` | клик по пути/линку в карточке — хост открывает файл (демо открывает свой док «Файл») |
| `agentStateChanged(state)` | состояние агента текущей сессии (`idle` / `running` / `waiting_permission` / `waiting_form` — `AgentState.value`) |
| `promptFinished(message_id, error)` | отправленный через виджет промпт завершён; `error == ""` — успех |
| `attachmentsChanged()` | черновик прикреплённых файлов изменился (atтач/✕/очистка/автоочистка после отправки) |

**Хост → чат (методы)**

| Метод | Смысл |
|---|---|
| `set_session(sid, background=True)` / `new_session()` | открыть/создать сессию |
| `can_load_older()` / `load_older_messages()` | есть ли выше ещё более старые страницы истории и подгрузить их (ленивая пагинация; скролл к верху делает это сам) |
| `send_prompt(text, attachments=None) -> id \| None` | программная отправка; `None` во вложениях = текущие чипы, явный список — одноразовые вложения поверх них; возврат — стабильный id промпта (или `None`, если пусто/нет сессии) |
| `send()` | отправка того, что в поле ввода |
| `input_text()` / `set_input_text(text)` | прочитать/предзаполнить поле ввода |
| `set_context_provider(provider, policy=…)` | тянуть контекст из редактора хоста (см. `ChatContextProvider`, `ContextPolicy`; ambient-файл — только по `attach_current_file=True`) |
| `attach_files(paths)` / `attached_files()` / `remove_attached_file(path)` / `clear_attached_files()` | пользовательские аттачи: прикрепить (можно несколько), посмотреть черновик, убрать один, убрать все (C23) |
| `pending_attachments()` | что уйдёт в ближайшей отправке |
| `abort()` | прервать текущий ход агента |

```python
widget = OpenCodeChatWidget(store)  # SSE-воркер уже подключён к store
widget.fileRequested.connect(my_editor.open)  # чат -> хост
widget.agentStateChanged.connect(bar.set_busy)
mid = widget.send_prompt("собери проект")  # хост -> чат
widget.promptFinished.connect(on_done)  # итог отправки хосту
```
