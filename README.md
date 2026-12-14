<p align="center">
  <img src="browser-extension/icons/streamdock-source.png" width="128" alt="Логотип StreamDock">
</p>

<h1 align="center">StreamDock</h1>

<p align="center">
  Локальное приложение для скачивания видео, аудио и распознавания речи на Windows.
</p>

<p align="center">
  <a href="https://github.com/arseniy-io/StreamDock/actions/workflows/ci.yml"><img src="https://github.com/arseniy-io/StreamDock/actions/workflows/ci.yml/badge.svg" alt="Проверка проекта"></a>
  <img src="https://img.shields.io/badge/version-0.4.20_beta-315efb" alt="Версия 0.4.20 beta">
  <img src="https://img.shields.io/badge/Windows-10%20%7C%2011-0b5ed7" alt="Windows 10 и 11">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-16a34a" alt="Лицензия MIT"></a>
</p>

<p align="center">
  <a href="docs/INSTALLATION.md">Установка</a> ·
  <a href="docs/USER_GUIDE.md">Приложение</a> ·
  <a href="docs/CLI.md">CLI</a> ·
  <a href="browser-extension/README.md">Chrome</a> ·
  <a href="docs/TROUBLESHOOTING.md">Помощь</a>
</p>

StreamDock сохраняет видео, извлекает звук и превращает речь в текст с таймкодами. Распознавание выполняется на вашем компьютере. Интернет нужен для получения материалов и первой загрузки моделей. С подготовленными моделями можно расшифровать локальную запись без сети.

## Быстрый запуск

1. Установите 64-разрядный Python 3.11 или 3.12 на Windows 10 или 11. Скачайте [исходники из основной ветки](https://github.com/arseniy-io/StreamDock/archive/refs/heads/main.zip) или выберите [выпуск](https://github.com/arseniy-io/StreamDock/releases). Распакуйте архив в постоянную папку.
2. Запустите `install.bat`. Если установщик сообщает об отсутствии FFmpeg или Node.js, [установите нужный компонент](docs/INSTALLATION.md#что-проверяет-установщик).
3. Запустите `start.bat` и откройте [локальное приложение](http://127.0.0.1:8765/). Вставьте ссылку или выберите файл с компьютера. Результаты появятся в `downloads`.

## Что хотите сделать

| Задача | Куда перейти |
|---|---|
| Сохранить ролик, звук или отрывок | [Видео](docs/USER_GUIDE.md#скачать-видео) · [Аудио](docs/USER_GUIDE.md#скачать-только-аудио) · [Фрагмент](docs/USER_GUIDE.md#обработать-только-фрагмент) |
| Скачать несколько уроков Kinescope и получить текст | [Список ссылок в PowerShell](docs/CLI.md#скачать-список-с-транскрибацией) |
| Расшифровать готовое видео без повторной загрузки | [По ID из очереди](docs/CLI.md#получить-текст-готового-видео) · [Из файла до 20 ГБ](docs/USER_GUIDE.md#файл-с-компьютера) |
| Получить текст, субтитры или реплики участников | [Настройки MD, TXT, SRT и VTT](docs/USER_GUIDE.md#создать-транскрибацию) · [Выбор модели](docs/MODELS.md#режимы) · [Спикеры](docs/MODELS.md#разделение-по-спикерам) |
| Скачать видео из открытой вкладки | [Установить расширение](browser-extension/README.md#установка) · [Instagram](browser-extension/README.md#instagram) · [Telegram Web K](browser-extension/README.md#скачать-видео-из-telegram) |
| Разобраться с прерванной загрузкой | [Проверить задачу CLI](docs/CLI.md#что-делать-если-терминал-перестал-ждать) · [Восстановить очередь Chrome](browser-extension/README.md#очередь-и-восстановление) |
| Убрать запись из очереди и сохранить файл | [Как выбрать между `clear` и `cancel`](docs/CLI.md#очистить-очередь-или-удалить-видео) |

**Перед отменой проверьте, где запущена задача.** В терминале и расширении у каждого ролика свой ID. В окне приложения отмена [пакетной задачи](docs/USER_GUIDE.md#прогресс-и-отмена) может удалить результаты всех её элементов.

<p align="center">
  <img src="docs/assets/streamdock-home.png" alt="Главный экран StreamDock">
</p>

## Источники и доступ

Основное поле принимает [поддерживаемые ссылки](docs/USER_GUIDE.md#одна-ссылка), включая YouTube, Rutube, VK Видео, Vimeo и отдельные ролики Instagram. Для открытых страниц Kinescope используйте [терминал](docs/CLI.md#скачать-один-ролик). Для доступных вам страниц с видеоплеером подходит [расширение Chrome](browser-extension/README.md#первое-скачивание).

Скачивайте только материалы, которые вам разрешено сохранять. StreamDock не обходит DRM, оплату и ограничения чужих аккаунтов. Сервер работает на `127.0.0.1`. Перед отправкой диагностики [проверьте её на личные данные](.github/SUPPORT.md#что-нельзя-прикладывать-публично).

## Документация и разработка

[Карта проекта и вики](docs/README.md) объясняет назначение папок, команд запуска и рабочих документов. Для обновления используйте [инструкцию для Git или архива](docs/INSTALLATION.md#обновление). Изменения по версиям собраны в [истории проекта](CHANGELOG.md).

[Как внести изменения](.github/CONTRIBUTING.md) · [Правила поведения](.github/CODE_OF_CONDUCT.md) · [Поддержка](.github/SUPPORT.md) · [Сообщить об уязвимости приватно](.github/SECURITY.md#как-сообщить-об-уязвимости)

Код StreamDock распространяется по [лицензии MIT](LICENSE). У [сторонних компонентов и моделей](docs/THIRD_PARTY_NOTICES.md) свои условия использования.
