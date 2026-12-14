# Карта StreamDock

[Главная](../README.md) · [Что изменилось](../CHANGELOG.md) · [Частые проблемы](TROUBLESHOOTING.md) · [Вики проекта](#вики-проекта)

## Пользователю

| Если нужно | Откройте |
|---|---|
| Установить приложение, обновить или перенести его | [Установка и обслуживание](INSTALLATION.md) |
| Скачать запись по ссылке, обработать файл или отредактировать текст | [Руководство по приложению](USER_GUIDE.md) |
| Скачать список из PowerShell, продолжить задачу или очистить очередь | [Команды CLI](CLI.md) |
| Сохранить видео из открытой вкладки или Telegram Web K | [Расширение Chrome](../browser-extension/README.md) |
| Выбрать режим для русской речи, английского или нескольких собеседников | [Модели и готовые субтитры](MODELS.md) |
| Получить помощь или сообщить о проблеме | [Поддержка](../.github/SUPPORT.md) · [Приватное сообщение об уязвимости](../.github/SECURITY.md#как-сообщить-об-уязвимости) |

## Что лежит в корне

Все команды запускают из одной постоянной папки. Для обычной установки достаточно `install.bat` и `start.bat`. Остальные файлы нужны для отдельных задач.

| Файл или папка | Назначение |
|---|---|
| [`install.bat`](../install.bat), [`start.bat`](../start.bat) | [Подготовить окружение и открыть приложение](INSTALLATION.md#обычная-установка) |
| [`streamdock.ps1`](../streamdock.ps1), [`streamdock.bat`](../streamdock.bat) | [Управлять из PowerShell или командной строки](CLI.md#запуск) |
| [`download_models.bat`](../download_models.bat) | [Заранее скачать модели](MODELS.md#предварительная-загрузка) для работы без сети |
| [`update.bat`](../update.bat), [`repair_extension.bat`](../repair_extension.bat), [`uninstall.bat`](../uninstall.bat) | [Обновить зависимости](INSTALLATION.md#обновление), [восстановить связь с Chrome](TROUBLESHOOTING.md#расширение-пишет-что-локальный-помощник-не-найден) или [удалить регистрацию помощника](INSTALLATION.md#удаление) |
| `downloads/`, `models/`, `logs/` | [Результаты, модели и журналы](USER_GUIDE.md#где-хранятся-данные). Их содержимое остаётся на компьютере |
| `.venv/`, `.pytest_cache/`, `work/` | Локальное окружение Python, кеш проверок и необязательная папка для личных материалов. В Git не входят |
| [`app/`](../app/), [`browser-extension/`](../browser-extension/), [`scripts/`](../scripts/) | Код приложения, расширение Chrome, команды и установщики |
| [`tests/`](../tests/), [`.github/`](../.github/) | Тесты, автоматические проверки, шаблоны и правила участия |
| [`requirements.txt`](../requirements.txt), [`requirements-dev.txt`](../requirements-dev.txt), [`constraints.txt`](../constraints.txt) | Пакеты приложения, инструменты разработки и проверенные версии |
| [`.gitignore`](../.gitignore), [`.gitattributes`](../.gitattributes), [`.editorconfig`](../.editorconfig) | Исключения для Git, правила хранения файлов и форматирование |
| [`LICENSE`](../LICENSE), [сторонние компоненты](THIRD_PARTY_NOTICES.md) | Условия проекта и ссылки на используемые библиотеки |

## Разработчику

Начните с [правил проекта](../AGENTS.md). В [правилах участия](../.github/CONTRIBUTING.md) есть команды проверок. Общение в проекте регулирует [кодекс поведения](../.github/CODE_OF_CONDUCT.md).

- В `docs/development/` находятся [архитектура](development/ARCHITECTURE.md), [очередь и восстановление](development/STREAMDOCK_RUNTIME.md) и [дизайн-система](development/DESIGN.md).
- В `docs/benchmarks/` собраны результаты [загрузки Kinescope](benchmarks/DOWNLOAD_BENCHMARK.md), [сравнения моделей](benchmarks/HYBRID_BENCHMARK.md) и [разделения по спикерам](benchmarks/SPEAKER_DIARIZATION_BENCHMARK.md).
- В `docs/plans/` сохранена история реализации [функций приложения](plans/product-features.md) и [совместного распознавания](plans/hybrid-transcription.md). Для текущих настроек используйте руководства выше.
- В `docs/assets/` хранятся иллюстрации для главной страницы и руководства Chrome.

## Вики проекта

Для переходов по вики-ссылкам откройте корень StreamDock как хранилище заметок. Исключите из индекса `downloads/`, `models/`, `logs/` и `work/`, чтобы личные файлы оставались за пределами карты. На GitHub используйте ссылки в таблицах выше.

<details>
<summary>Открыть маршруты по вики-ссылкам</summary>

**От установки до результата**

- [[docs/INSTALLATION#Обычная установка|Установка]] → [[docs/USER_GUIDE#Одна ссылка|Проверка ссылки]] → [[docs/USER_GUIDE#Результаты и редактор Markdown|Редактор текста]]
- [[docs/CLI#Скачать список с транскрибацией|Серия уроков]] → [[docs/CLI#Как узнать результат|Статус задачи]] → [[docs/CLI#Очистить очередь или удалить видео|Очистка]]
- [[browser-extension/README#Первое скачивание|Загрузка из Chrome]] → [[browser-extension/README#Очередь и восстановление|Восстановление]] → [[docs/TROUBLESHOOTING#Расширение не видит поток|Поиск причины]]

**От вопроса до кода и замеров**

- [[docs/development/ARCHITECTURE#Фоновые задачи|Задачи]] → [[docs/development/STREAMDOCK_RUNTIME#Важная особенность Kinescope|Загрузка Kinescope]] → [[docs/benchmarks/DOWNLOAD_BENCHMARK|Замеры скорости]]
- [[docs/plans/hybrid-transcription|План распознавания]] → [[docs/MODELS#Режимы|Модели]] → [[docs/benchmarks/HYBRID_BENCHMARK#Финальные результаты|Сравнение режимов]]
- [[docs/plans/product-features|История функций]] → [[docs/MODELS#Разделение по спикерам|Спикеры]] → [[docs/benchmarks/SPEAKER_DIARIZATION_BENCHMARK#Ограничения проверки|Границы проверки]]
- [[AGENTS#Границы изменений|Правила работы]] → [[docs/development/DESIGN#9. Правило добавления новых элементов|Новый элемент интерфейса]] → [[AGENTS#Проверки и версия|Проверки]]
- [[docs/INSTALLATION#Обновление|Обновление]] → [[CHANGELOG|История версий]] → [[docs/THIRD_PARTY_NOTICES|Сторонние компоненты]]

</details>
