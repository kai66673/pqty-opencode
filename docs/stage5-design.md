# Этап 5 — Интеграция с приложением-хостом: состав и реализация

Проектный документ. Факты API проверены живьём (см. `docs/api-v2-notes.md`,
секции «prompt-вложения» и «usage / tokens»).

## 0. Критерий этапа (из PLAN.md)

Контекст из приложения-хоста уходит в промпт; клик по пути в чате открывает
файл в хосте. Демо-хост `chat_app.py` становится эталонной интеграцией:
просмотр файла + выделение строк → вложение в промпт; клик по `path:line` в
карточке → файл открыт в просмотрщике на нужной строке.

## 1. Двусторонний контракт (ядро ⇄ хост)

```
хост (редактор/IDE)                      opencode-qt
  current_file()   ─┐
  selection()       ├─ ChatContextProvider (протокол, читает ядро при send)
  diagnostics()    ─┘        │
                        build_attachments() → files=[...] в prompt POST
  open_file(path,line) ◄── fileRequested(path, line) (сигнал ядра)
```

Хост не импортирует ничего лишнего: протокол структурный (`Protocol`,
`runtime_checkable`), сигнал — обычный `Signal(str, int)`.

## 2. Контекст-протокол (`opencode_qt/context.py`, новый модуль)

```python
@dataclass(frozen=True)
class ContextSelection:
    path: str  # абсолютный путь (сторона сервера!)
    start_line: int  # 1-based, включительно
    end_line: int
    text: str = ""  # опционально: для чипов/тултипов, не для передачи


@dataclass(frozen=True)
class ContextDiagnostic:
    path: str
    line: int
    severity: str
    message: str


@runtime_checkable
class ChatContextProvider(Protocol):
    def current_file(self) -> str | None: ...
    def selection(self) -> ContextSelection | None: ...
    def diagnostics(self) -> list[ContextDiagnostic]: ...
```

```python
@dataclass
class ContextPolicy:
    attach_selection: bool = True  # range-вложение выделенных строк
    attach_current_file: bool = True  # файл целиком, только если нет
    # выделения в том же файле
    attach_diagnostics: bool = True  # единым data:-вложением
    max_file_bytes: int = 512_000  # локальный pré-check (осмотреть size)
    max_attachments: int = 4
```

`build_attachments(provider, policy) -> list[dict]` — чистая функция
(тестируется без Qt), порядок: selection → current_file → diagnostics:

- selection → `{"uri": f"file://{path}?start={a}&end={b}", "name": f"{base}:L{a}-{b}"}`
- current_file (дедуп с selection по пути; `os.stat` ≤ max_bytes, иначе
  пропуск с пометкой в UI) → `{"uri": f"file://{path}", "name": base}`
- diagnostics (нормализованный построчный текст `path:line: sev: message`,
  utf-8 base64) → `{"uri": "data:text/plain;base64,...", "name": "diagnostics.txt"}`

Существенно: `file://` читает **сервер**, поэтому путь должен быть виден
серверу (для локального shared-сервиса — ок; для удалённого — путь трактуется
на машине сервера; это же оправдывает и range-вложения: сервер читает сам,
клиент не гоняет содержимое).

## 3. Виджет: отправка с контекстом (`chat_widget.py`)

- `OpenCodeChatWidget.set_context_provider(provider, *, policy=None)`.
- **Полоса чипов** над `ChatInput` (`QFrame` с flow-раскладкой): при фокусе
  ввода / по таймеру 500 мс опрашиваем provider, показываем грядущие
  вложения (`+ main.py:10-24`, `+ diagnostics.txt`), каждый чип — toggle
  «приложить/нет» (перекрывает политику для конкретной строки-этого-отправки).
  Пустая полоса схлопнута. Чипы — только UI-подсказка, провайдер
  опрашивается заново при самом send (single source of truth).
- `send()` меняется:
  1. собираем `files = build_attachments(...)` (с учётом toggle-оверрайдов);
  2. сам prompt уходит **фоново** через пул (`_PromptTask` + `@Slot`-обработчик
     с `storeError` на ошибку) — base64-диагностики делают тело нетривиальным,
     синхронный REST в GUI-потоке больше не угоден;
  3. `message_id` стабильный (`msg_q...`), повтор-safe; оптимистичный user-card
     уже есть в контроллере — без изменений.
- `store.send_prompt(..., files=...)` прозрачен: `client.prompt` уже принимает
  `files` (проверено).

## 4. fileRequested: клики по путям

### 4.1 Каскад сигнала

`RecursiveCardDelegate.fileRequested = Signal(str, int)` →
`ChatListView` пробрасывает свой `fileRequested` →
`OpenCodeChatWidget.fileRequested` (публичный контракт хосту).

### 4.2 Источники клика

1. **Якоря в теле блоков** (TEXT-markdown, TOOL-вывод, DIFF-заголовки):
   `_make_doc` теперь добавляет `<a href="file:///abs/path[:line]">`; в
   `editorEvent` (уже есть `_handle_press`, `_hit`, `_Entry.doc`) при
   нажатии: `entry.doc.findChild`-не нужно — `QAbstractTextDocumentLayout`
   уже доступен через `doc.documentLayout()`, `hitTest(local_pos -
   entry.body_rect.topLeft(), FuzzyTextColorExclusive)` → `format.href()` →
   парсим `file://path` + `?line=`/`#L42`/`path:42`. Отдельный «клик по
   ссылке» не конфликтует с toggle-свёртки: проверяем якорь **до** hit-теста
   заголовков, при попадании — consume.
2. **Path-чип в заголовке TOOL/DIFF**: mapper уже кладёт `refs["path"]`;
   delegate рисует path справа от заголовка monospace-синим и хранит rect в
   `_Entry.path_rect` (поле добавляем; LRU-кэш layout покрывает). Клик по
   `path_rect` → `fileRequested(path, 0)`.
3. **Чипы вложений в USER-карточках** (см. §5) — клик по имени файла из
   `source.uri` (`file://…`) → `fileRequested(path, start or 0)`; для
   `data:`/`inline` — чип некликабелен.

### 4.3 Разрешение относительных путей

Ссылки из текста агента часто относительные (`src/foo/bar.py:42`).
`linkify_paths(text, base_dir)` (в `chat_delegate.py`) оборачивает совпадения
regex вида `(?:[\w./-]+\.(?:py|ts|js|md|rs|go|c|h|toml|json|ya?ml))(?::\d+)?`
в anchor с абсолютно разрешённым href. `base_dir` — директория сессии:
новый `store.session_directory(sid)` (берём `location.directory` из кэша
списка сессий, фолбэк — `store.directory`). Делегат получает base_dir через
маппер (параметр `session_directory` в `chat_model` уже есть по соседству с
dark-параметром). Regex-шум возможен (пути в прозе/URL) — исключаем https?://
превью-условием и не линкиваем внутри `<code>`-фрагментов, где путь уже
обработан маркдауном.

### 4.4 Ховёр

`hit_test` (используется view для hover-подсветки) дополняется возвратом
href; `ChatListView` ставит `PointingHandCursor` над якорем/chip. Мелочь, но
без неё кликабельность не очевидна.

## 5. Отображение вложений в истории

`normalize_raw` сохраняет `rec.attachments["files"]` (уже факт). Маппер
(`chat_model`/`cards`) для USER-карточек добавляет строку чипов:
`📎 range.txt (file:///tmp/...:2)`; чип с `file://`-источником кликабелен
(§4.2.3). Хранить base64 в UI незачем — только имя/mime/source.uri.
Ревизия карточки включает `attachments`, чтобы новые вложения обновляли строку.

## 6. Демо-хост: просмотрщик файлов (`chat_app.py`)

- `QDockWidget «Файл»` справа: `QPlainTextEdit` (read-only, monospace) +
  номер строки в заголовке дока; `open_file(path, line)` читает ≤ 2 MiB,
  подсвечивает строку (extra selection + centerCursor), игнорирует
  бинарные/несуществующие (статус-бар).
- `ChatDemoWindow` реализует `ChatContextProvider`:
  `current_file` — последний открытый; `selection` — диапазон строк выделения
  вьюера (пустое выделение → None); `diagnostics` — пустой список (нет LSP),
  но API-совместимо.
- `chat.fileRequested.connect(window.open_file)`; при `historyLoaded` —
  ничего (клики работают по живым карточкам сразу).
- Тултип/подсказка: при выделении строк полоса чипов виджета показывает
  `+ chat_app.py:L12-30` — наглядная демонстрация потока «выделил → ушло в
  промпт».

## 7. Тесты

1. `test_context.py` (unit, без Qt): build_attachments — политики, дедуп,
   размерный лимит, diagnostics data:-формат (декодируем обратно), пустой
   provider → [].
2. `tests/fakes.py`: `FakeClient.prompt` пишет `files` в recording
   (`prompts` кортежи расширить; уже есть kwargs — просто сохранять).
3. `test_chat_widget.py`: (а) provider + focus → chips отображаются;
   (б) send с selection → `client.prompts[-1]` содержит range-uri;
   (в) toggle-оверрайд отключает вложение; (г) фоновый send — error-путь
   (`FakeClient.raise_prompt`) → storeError, GUI не зависает.
4. `test_chat_delegate.py`: (а) markdown-ссылка/путь → якорь, клик по
   вычисленному rect якоря → сигнал с правильным path/line; (б) path-chip
   TOOL-карточки → сигнал; (в) клик по телу рядом с якорем НЕ порождает
   сигнал и НЕ сворачивает блок.
5. `test_chat_model.py`: USER-card чипы по `attachments["files"]`,
   ревизия меняется при новых вложениях.
6. `test_chat_app.py`: E2E — клик по смоделированному якорю в карточке →
   вьюер показывает файл/строку; выделение в вьюере + send → recorded files.
   Живой смоук (`/tmp/opencode/stage5_e2e.py`): реальная сессия, промпт с
   range-вложением, агент цитирует строки.

## 8. Порядок работ (подэтапы)

| # | Что | Файлы |
|---|-----|-------|
| 5.1 | `context.py`: протокол/политики/`build_attachments` + юнит-тесты | context.py, tests |
| 5.2 | Вложения в send: provider у виджета, фоновый `_PromptTask`, полоса чипов | chat_widget.py, store.py (files уже проходят) |
| 5.3 | fileRequested каскад + якоря в doc + path-chip в TOOL/DIFF + ховёр | chat_delegate.py, chat_view.py, chat_model.py (base_dir), cards.py |
| 5.4 | Чипы вложений в USER-карточках | cards.py, chat_model.py |
| 5.5 | Демо-хост: док-просмотрщик + provider + E2E | chat_app.py, docs |

Порядок выбран по зависимостям: 5.2 не зависит от 5.3, но чипы вложений
(5.4) опираются на маппер из 5.3 (base_dir). Каждый подэтап — зелёные
гейты (pytest/ruff/basedpyright) + offscreen-скриншот при UI-изменениях.

## 9. Риски и грабли

- **Пути сервера ≠ пути клиента**: remote-сервер прочитает «свой» path;
  для MVP (shared-сервис на той же машине) ок; фиксируем в доках API
  виджета.
- **Раздувание контекста**: целый файл ≤ 512 KB приложён ~130k токенов не
  будет (512KB ≈ 128k char ≈ 30-40k токенов) — politics limit + чипы дают
  пользователю контроль; метр (уже есть) покажет последствия.
- **Линкифайс regex** может схлопнуть путь в прозе — исключаем URL/`code`
  контекст; ложный клик безопасен (хост просто не найдёт файл → статус-бар).
- **QTextDocument hitTest в координатах painter'а**: учитываем смещение
  `body_rect` (см. урок про `drawContents`), клики тестируем offscreen-кликом
  в реальные координаты, не только юнитом.
- **Большой payload send'а** (диагностики + base64) — фоновый пул, держать
  ссылку на QRunnable в `self._tasks` (GC-гонка уже обыграна).

## 9. Грабли hit-теста (реализовано, 2026-12-17)

- **`block.layout()` оперирует позициями, относительными блоку**: у
  `QTextLayout.lineForTextPosition(pos)` и у `QTextLine.textStart()` отсчёт от
  начала блока, а не документа. Абсолютная позиция → молча возвращается
  невалидный `QTextLine`, а любой метод по нему (даже `textStart()`) —
  **сегфолт** (проверено faulthandler'ом на живой истории). В `_token_rect`
  всё пересчитано от `block.position()` + стоит guard `line.isValid()`.
- `doc.find()`/`findBlock()` — DOCUMENT-позиции; не смешивать с layout-позициями.
- `<pre>` c длинными строками раскладывается Qt в НЕСКОЛЬКО блоков (по \n),
  токен во втором/pre-блоке — типичный триггер той же грабли (регрессия
  `test_anchor_outside_first_block_is_clickable`).
- `elidedText()` режет «app…» при `width == horizontalAdvance` — path-чипам
  добавлен запас +6 px (`_path_rect`).
- Вызов `cursorToX(int)` в PySide6 возвращает `(x, leading)`-картеж, не точку.

## 10. Геометрия вью и клики-выделение (фикс, 2026-12-17)

Три связанных бага «клик сворачивает только выделенное, выделение не
срабатывает ближе к концу, рамка не совпадает с карточкой»:

- **qint16-клампфа высоты строки QListView (32767 px).** Карточки живых
  сессий бывали 35–46k px высотой; rect строки в вью зажимался до 32767,
  а делегат рисовал полную высоту → геометрия всех строк ниже рассинхронизировалась
  (диагностика `OPENCODE_QT_DEBUG=1` в `ChatListView._audit_rects` ловила ровно это:
  `view=32767 delegate=35749`). Лечение: жёсткий бюджет `MAX_LAY_HEIGHT=30000`
  в `_build_layout` (тело дорезается по бюджету, в конце карточки — плашка-notice),
  плюс маппер сворачивает гигантские TEXT (`TEXT_COLLAPSE_CHARS=8000`, стриминг
  не трогает). Картинка бордюра теперь `min(lay.height, option.rect.height())`.
- **Делегат съедал press на хедерах** (`return True`) — вид никогда не
  переставлял выделение, рамка оставалась на первой когда-то кликнутой строке:
  свёртка «работала» везде, но визуально выглядела привязанной к выделенному.
  Теперь хедер-пресс выполняет toggle и ВОЗВРАЩАЕТ False — тот же клик и
  сворачивает, и переносит выделение на строку.
- **Заливка выделения** рисовалась по `option.rect` (прямоугольник строки со
  spacing'ом) и выглядела больше карточки; теперь `fillPath` по тому же
  rounded-rect, что и бордюр карточки.
- Регрессии: `test_oversized_card_is_capped_and_following_rows_survive`,
  `test_real_click_header_selects_row_and_toggles`, `test_giant_*_text_collapsed`.

### 10.1 Третий корень: три разных option-width для одной карточки (фикс, 2026-12-17)

Симптом «рамка/выделение меньше области текста, расхождение растёт с высотой
карточки» — это не устаревший rect, а **канonicalization-баг делегата**:
QListView подаёт delegate разные ширины rect'а на разных путях —

- `sizeHint` (замер строки в `doStaticLayout`): ширина вьюпорта (734);
- `paintEvent`: `option.rect.setWidth(min(maxSize))`, где
  `maxSize = max(vp, contents) - 2*spacing` (722);
- события мыши/`viewOptions()+visualRect`: снова 734.

Ширина входит в ключ кэша layout'а, а переносы текста от неё зависят: строка
**измерялась** одной раскладкой, **рисовалась** другой, **хит-тест кликов**
отвечала третья. Разница высот растёт с числом строк текста — «чем выше
карточка, тем больше щель» (замер: row63 hint 30059, painted lay 30062 —
контент лез на 3+ px за рамку, и разбегалось дальше по карточке).

Фикс: `_effective_width` канонизирует ширину — всё, что выше `viewport -
2*spacing` (paint-конвенция QListView), режется до этого; любая call-site
ширина даёт один и тот же layout-объект. Плюс `paint` ставит
`setClipRect(option.rect)` — при любом транзитном расхождении контент прячется
внутри строки, а не налезает на соседние. Регрессия:
`test_single_canonical_layout_regardless_of_option_width`.

### 10.2 Перенесённый токен ссылки терял хит-зоны (фикс, 2026-12-19)

Жалоба «клики по файлам не всегда мапятся корректно»: длинный путь внутри
TEXT/DIFF body переносится QTextDocument на 2+ визуальные строки, а прежний
`_token_rect` выдавал ОДИН rect по первой строке токена — «хвост» перенесённой
ссылки был вообще некликабельным. К тому же `search_from` продвигался по
позициям и при фильтрации обрезанных якорей порядок «первый содержит» мог
выбрать якорь соседнего токена.

Фикс: `_token_rects` возвращает по rect'у на КАЖДУЮ визуальную строку,
покрываемую токеном (блок-относительные `lineAt/textStart/cursorToX` — см.
§9 про UB с невалидными QTextLine), `_anchor_rects` добавляет все фрагменты
в список якорей с тем же href. Хит-тест и ховер обходят список — кликабельна
каждая строка перенесённого пути, промах по пустоте между строками не
«выстреливает» чужим файлом. Регрессии: `tests/test_wrapped_links.py`
(структура якорей + QTest-клики по каждому фрагменту + запрет вырожденных
1px-фрагментов) и `test_wrapped_path_anchor_covers_every_visual_line` в
test_chat.py.

Две ловушки PySide6-текста, пойманные аудитом (`file_click_audit.py`: сверка
«клик по нарисованному тексту → ожидаемый path:line из href»), которые сами
дали регресс в первом варианте фикса (ok=5 → ok=1, 5 промахов):

1. После `doc.find(token, from)` у returned cursor **`position()` = КОНЕЦ
   совпадения**, а начало — в `anchor()`/`selectionStart()`; мерить rect'ы от
   `position()` — значит строить их для текста ПОСЛЕ токена (мусорные
   позиции, `setPosition ... out of range`). Двигать `search_from` от
   `position() + 1` при этом корректно.
2. `QTextLine.cursorToX(pos)` в block-layout принимает позицию **в масштабе
   блока (том же, что и `textStart()`)** и сама клампится в границы строки;
   line-relative смещения (`pos - line.textStart()`) для строк с `ls > 0`
   схлопываются в x=0 → вырожденные rect'ы шириной 1px, клики мимо.
Урок методологии: клик по центру собственного rect'а — тавтологический тест
(вырожденный rect «кликает сам себя»); настоящая проверка — клик по позиции
НАРИСОВАННОГО текста и сверка, какой файл реально открылся.

### 10.3 Выделение карточек и прыжок скролла (NoSelection, 2026-12-19)

Жалоба: клик по файлу (и по хедеру сворачивания) выделяет айтем целиком и
вью скроллит к верхней границе айтема — дезориентирует. Механизм: в
SingleSelection пресс уходит в QItemSelectionModel → смена current →
QListView прокручивает «текущую» строку в видимую область; для строки выше
вьюпорта AlignAuto ставит её верх в верх вьюпорта — клик где-нибудь в середине
длинной карточки «выбрасывает» её хедер наверх.

Функционально выделения строк не использовалось НИГДЕ: открытие файла,
сворачивание и копирование — обработчики делегата; контекст в отправках
берётся из выделения дока «Файл», а не списка. Решение: `ChatListView` →
`SelectionMode.NoSelection`. Qt сохраняет selection model (bookkeeping текущей
строки), но она никогда ничего не выделяет — тесты сверяют `hasSelection()`.
Зачищено всё, что рисовало/подавало выделение: selected-fill (rounded-rect)
в paint делегата, `State_Selected` в `item_option`. Хедер-пресс по-прежнему
возвращает False — но теперь только ради сигнала `pressed` вью (он открепляет
sticky-bottom-скролл), сам вью с прессом ничего не делает. Регрессии:
`test_real_click_header_toggles_without_selection`,
`test_click_in_tall_card_selects_and_jumps_nothing` (высокая карточка, клик в
середине тела — скролл не двигается, выделения нет).

### 10.4 Пресс внутри карточки поглощается делегатом полностью (2026-12-19)

Даже после NoSelection оставался остаточный прыжок: клики, не попавшие в хит
(текст тела, промежутки), утекали в QListView — его пресс-обработчик двигает
current index, а dataChanged/relayout затем «обеспечивают видимость» текущего
айтема: для айтема выше вьюпорта AlignAuto ставит его верх в верх вьюпорта —
тот самый «скролл к старту айтема». Воспроизведение из live-пресс-лога: клик
`row=101 local=(198,4824)` в глубине карточки — и сразу следующий пресс у
верхней кромки `(54,44)`: вью уехал к началу карточки сам.

Фикс (заменяет «header-пресс возвращает False» из §10.3): `editorEvent` теперь
потребляет ЛЮБОЙ left-пресс по валидному индексу (попал в хит или мимо — не
важно): делегат сам выполняет действие (copy/link/chip/toggle) и съедает
событие, вью не видит пресс вообще — ни current index, ни scrollTo, ни
drag/selection-побочек. Открепление sticky-скролла переехало с сигнала
`pressed` на event filter viewport'а (`_set_pinned(False)` на любом прессе).
Тесты, ожидавшие `not consumed`, теперь ожидают `True`; регресс-тесты
дополнены проверками «клик не двигает current index» и «не двигает скролл».

### 10.5 Роль-бейджи шапки: двойная отрисовка и elidedText==width (фикс, 2026-12-19)

B8 добавил в `_paint_head` два прохода: жирный бейдж роли + приглушённый
остаток. Первая версия рисовала жирным ВЕСЬ `head_text`, затем остаток —
обычным: каждая нежирная ложилась поверх собственного жирного призрака
(«двоится текст в заголовках»). Исправлено: первый проход рисует ТОЛЬКО
бейдж (`partition` по разделителю «  ·  »), остаток — один раз.

Второй грабель вылез сразу после: `QFontMetrics.elidedText(text, mode, w)`
схлопывает текст в многоточие и при `w == horizontalAdvance(text)` — то есть
строка, идеально помещающаяся в ширину, обрезается. В шапке это резало сам
бейдж («user» -> «u...», width брали=min(advance, head_width)). Паттерн
защиты: elide вызывать только при `advance > width`, иначе — оригинал.
(Кандидат в upstream-репорты, п.19 ROADMAP: документация говорит «fits»,
реализация требует строгого неравенства.)

Регресс: `test_head_badge_painted_once_not_ghosted` — по синим пикселям
акцентного бейджа в полосе шапки: чернила роли не должны уходить дальше
advance бейджа (призрачный жирный остаток уехал бы на +60..90 px).

### 10.6 Рамка текущего элемента: current item видим (фича, 2026-12-19)

Хоткеи B4 ходят по формальному `QAbstractItemView.currentIndex`, но сам он
невиден: пользователь не мог понять, к какой карточке применятся Home/End.
Делегат теперь рисует на строке current 2px акцентную обводку (замещает
нейтральную 1px границу карточки): сплошную Highlight при фокусе списка и
полупрозрачный пунктир, когда current устарел (фокус в поле ввода — типичное
состояние). Рамка — чистый paint после border/stripe и до контента: чипы
перекрывают её края, геометрия и hit-зоны не меняются вообще (§10.4-уровень
осторожности).

Главная грабельная находка: «приглушить цвет» для неактивного current не
работает — подмешанный к Window Highlight на тёмной палитре схлопывается в
нейтральную границу карточки (замер каналами ~34 против порога различения).
Различие перенесено в ПАТТЕРН (сплошной vs пунктирный контур): он не зависит
от палитры вообще. Тест accordingly меряет не цвет, а долю пикселей верхней
кромки, отличающихся от baseline: solid ≈ 1.0, dashed ≈ 0.65, коридор
(0.25; 0.8) с большим запасом с обеих сторон.

Мелочи API PySide6 6.12: у `QItemSelectionModel` метод называется
`clearCurrentIndex` (не C++-variant `clearCurrent`); `view.setCurrentIndex()`
игнорирует невалидный индекс (очистить current им нельзя); Qt сам выставляет
current=0 во время скролла загрузки — в тестах базовый «current нет» чистят
явно через selection model.

Регресс: `test_current_item_frame_only_on_current_row` — три состояния
(без current / current+фокус / current без фокуса) на одной и той же
геометрии строки (рядом с низом, sticky-джойстик не разъезжается).
