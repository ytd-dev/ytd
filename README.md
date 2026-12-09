# YMD - загрузчик треков из Яндекс Музыки

![Version](https://img.shields.io/badge/version-0.0.4-blue)
![Python](https://img.shields.io/badge/python-3.10%2B-green)
![API](https://img.shields.io/badge/yandex--music-%3E%3D3.2.3-yellow)
![CI](https://github.com/ytd-dev/ytd/actions/workflows/ci.yml/badge.svg)

Модульный консольный загрузчик треков, альбомов, дискографий артистов, подкастов и плейлистов с `music.yandex.ru` через [неофициальный API](https://github.com/MarshalX/yandex-music-api) (без парсинга HTML и "серых" эндпоинтов). Работает в один поток на Windows, Linux и macOS.

```bash
ymd --url "[https://music.yandex.ru/album/34454581/track/134036245](https://music.yandex.ru/album/34454581/track/134036245)" -q 2
```

**Ключевые возможности:**

* **Честное качество без апскейла:** `-q 192/256/320` всегда отдают строгий MP3 (из FLAC при его наличии, либо не выше битрейта lossy-источника); `-q 2` сохраняет FLAC или обязательно конвертирует lossy-поток в MP3.
* **Полные метаданные:** запись тегов ID3v2.4 / ID3v2.3 (MP3), MP4-атомов (M4A) и Vorbis (FLAC), встраивание или сохранение обложек, загрузка текстов (`TEXT` / `LRC`), ссылка на трек в тегах.
* **Регулярная синхронизация коллекции:** архив скачанных треков (`--download-archive`), пакетная загрузка из файла (`--batch-file`), генерация `.m3u8` (`--write-m3u`), конфиг по умолчанию `~/.ymd/config.ini`, предпросмотр без скачивания (`--dry-run`).
* **Надежность и безопасность ФС:** потоковая загрузка через временный `.part`, защита существующих файлов от перезаписи, пропуск уже скачанных без лишних запросов к API, умный backoff на `429`, HTTP Keep-Alive.

---

## Оглавление

* [Быстрый старт](#быстрый-старт)
* [Требования и установка](#требования-и-установка)
  * [Требования](#требования)
  * [Подробная установка в Windows из GitHub](#подробная-установка-в-windows-из-github)
  * [Установка в Linux и macOS](#установка-в-linux-и-macos)
  * [Установка FFmpeg](#установка-ffmpeg)
  * [Запуск без установки](#запуск-без-установки)
  * [Сборка в EXE для Windows](#сборка-в-exe-для-windows)
* [Авторизация и конфигурация](#авторизация-и-конфигурация)
  * [Токен Яндекс ID и .env](#токен-яндекс-id-и-env)
  * [Конфиг по умолчанию config.ini](#конфиг-по-умолчанию-configini)
* [Использование](#использование)
  * [Источники и форматы ссылок](#источники-и-форматы-ссылок)
  * [Качество звука](#качество-звука)
  * [Пути сохранения и шаблоны](#пути-сохранения-и-шаблоны)
  * [Поведение при записи файлов](#поведение-при-записи-файлов)
  * [Метаданные: обложки, тексты, теги](#метаданные-обложки-тексты-теги)
  * [Фильтрация, пакетная работа и режимы](#фильтрация-пакетная-работа-и-режимы)
  * [Сеть, надежность и коды возврата](#сеть-надежность-и-коды-возврата)
* [Примеры команд](#примеры-команд)
* [Полная справка по ключам CLI](#полная-справка-по-ключам-cli)
* [Структура проекта](#структура-проекта)
* [Известные ограничения](#известные-ограничения)
* [История изменений](#история-изменений)
* [Отказ от ответственности](#отказ-от-ответственности)

---

## Быстрый старт

```bash
# 1. Установка последней версии из GitHub через pipx (рекомендуется)
pipx install "git+[https://github.com/ytd-dev/ytd.git](https://github.com/ytd-dev/ytd.git)"

# 2. Или установка через pip в виртуальное окружение
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\Activate.ps1
pip install "git+[https://github.com/ytd-dev/ytd.git](https://github.com/ytd-dev/ytd.git)"

# 3. Проверка установки и первый запуск (токен запросится автоматически)
ymd --version
ymd --url "[https://music.yandex.ru/album/34454581/track/134036245](https://music.yandex.ru/album/34454581/track/134036245)" -q 2
```

При первом запуске без токена программа предложит пройти интерактивный вход (Device Flow) и сама сохранит токен в `~/.ymd/.env`.

---

## Требования и установка

### Требования

| Компонент | Требование | Примечание |
|---|---|---|
| Python | **3.10+** | тестируется в CI на Python 3.10, 3.12 и 3.14 (Windows и Ubuntu) |
| Зависимости Python | `yandex-music>=3.2.3`, `mutagen`, `requests` | устанавливаются автоматически; поддержка `socks5://` (`PySocks`) уже включена через `requests[socks]` |
| FFmpeg | в `PATH` (`ffmpeg`) | нужен для конвертации и ремукса (`-q 2`, `-q 192/256/320`, `--force-mp3`). Без FFmpeg режимы `-q 0/1` и `--recheck` работают штатно, а при необходимости конвертации выводится предупреждение в шапке запуска и сохраняется нативный формат |
| Git | в `PATH` (`git`) | требуется только для установки напрямую из GitHub |
| Extra `[crypto]` | `cryptography>=41.0` (опционально) | нужен только для расшифровки потоков `encraw`, если API отдаст их вместо обычной ссылки |

### Подробная установка в Windows из GitHub

Пошаговая инструкция для чистой системы Windows 10 / 11 (команды выполняются в **PowerShell**).

#### Шаг 1. Установите Python, Git и FFmpeg

Быстрее всего поставить все три компонента через встроенный менеджер пакетов `winget`:

```powershell
winget install Python.Python.3.12
winget install Git.Git
winget install Gyan.FFmpeg
```

Если устанавливаете вручную без `winget`:
* **Python:** скачайте с [python.org](https://www.python.org/downloads/windows/) и при установке обязательно поставьте галочку **Add python.exe to PATH**.
* **Git:** скачайте с [git-scm.com](https://git-scm.com/download/win) (параметры по умолчанию).
* **FFmpeg:** см. раздел [Установка FFmpeg](#установка-ffmpeg).

**После установки закройте и откройте PowerShell заново**, затем проверьте доступность утилит:

```powershell
python --version
git --version
ffmpeg -version
```

#### Шаг 2. Установите YMD из GitHub

**Вариант A - через `pipx` (рекомендуется)**

`pipx` создает изолированное окружение и делает команду `ymd` доступной из любой папки.

```powershell
python -m pip install --user pipx
python -m pipx ensurepath
```

Перезапустите PowerShell и установите `ymd`:

```powershell
# Актуальная версия из ветки main
pipx install "git+[https://github.com/ytd-dev/ytd.git](https://github.com/ytd-dev/ytd.git)"

# Или конкретный релиз по тегу
pipx install "git+[https://github.com/ytd-dev/ytd.git@v0.0.4](https://github.com/ytd-dev/ytd.git@v0.0.4)"
```

Обновление и удаление при установке через `pipx`:

```powershell
pipx upgrade ymd                                                       # обновить до последней версии
pipx install --force "git+[https://github.com/ytd-dev/ytd.git@v0.0.4](https://github.com/ytd-dev/ytd.git@v0.0.4)"   # переключиться на конкретный тег
pipx uninstall ymd                                                     # удалить
```

**Вариант B - через `venv` и `pip`**

Подходит, если не хотите ставить `pipx` и предпочитаете хранить программу в отдельной папке (например, `C:\ymd`).

```powershell
mkdir C:\ymd
cd C:\ymd
python -m venv .venv

# Если PowerShell запрещает запуск скриптов активации, выполните:
# Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
python -m pip install "git+[https://github.com/ytd-dev/ytd.git](https://github.com/ytd-dev/ytd.git)"
```

Для установки с опциональной поддержкой `encraw` (extra `[crypto]`):

```powershell
python -m pip install "ymd[crypto] @ git+[https://github.com/ytd-dev/ytd.git](https://github.com/ytd-dev/ytd.git)"
```

Обновление в `venv`:

```powershell
python -m pip install --upgrade "git+[https://github.com/ytd-dev/ytd.git](https://github.com/ytd-dev/ytd.git)"
```

#### Шаг 3. Проверьте установку

```powershell
where.exe ymd
ymd --version
ymd --help
```

Команда `ymd --version` должна вывести `ymd 0.0.4`.

### Установка в Linux и macOS

**Через `pipx` (рекомендуется):**

```bash
python3 -m pip install --user pipx
python3 -m pipx ensurepath
# Откройте новый терминал
pipx install "git+[https://github.com/ytd-dev/ytd.git](https://github.com/ytd-dev/ytd.git)"
```

**Через `pip` в виртуальном окружении:**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
python -m pip install "git+[https://github.com/ytd-dev/ytd.git](https://github.com/ytd-dev/ytd.git)"
```

**Локальная установка из клонированного репозитория:**

```bash
git clone [https://github.com/ytd-dev/ytd.git](https://github.com/ytd-dev/ytd.git)
cd ytd
pipx install .              # или: pip install . (внутри venv)
pip install -e .            # режим разработки
```

**Варианты указания источника GitHub:**

| Что ставим | Команда |
|---|---|
| актуальная ветка `main` | `pip install "git+https://github.com/ytd-dev/ytd.git"` |
| конкретный релиз (тег) | `pip install "git+https://github.com/ytd-dev/ytd.git@v0.0.4"` |
| конкретный коммит | `pip install "git+https://github.com/ytd-dev/ytd.git@<sha>"` |
| с опциональным `[crypto]` | `pip install "ymd[crypto] @ git+https://github.com/ytd-dev/ytd.git"` |

### Установка FFmpeg

* **Windows:**
  ```powershell
  winget install Gyan.FFmpeg
  # или через Scoop:
  scoop install ffmpeg
  ```
  Вручную: скачайте `ffmpeg-release-essentials.zip` с [gyan.dev](https://www.gyan.dev/ffmpeg/builds/) или [BtbN](https://github.com/BtbN/FFmpeg-Builds/releases), распакуйте в `C:\ffmpeg` (чтобы существовал путь `C:\ffmpeg\bin\ffmpeg.exe`) и добавьте `C:\ffmpeg\bin` в переменную среды `Path`.
* **Linux (Ubuntu / Debian):**
  ```bash
  sudo apt update && sudo apt install -y ffmpeg
  ```
* **macOS:**
  ```bash
  brew install ffmpeg
  ```

### Запуск без установки

Выполняется из корня репозитория (где лежит каталог `ymd/`):

```bash
python -m pip install "yandex-music>=3.2.3" mutagen requests
python -m ymd --album-id 36526 -q 2
```

Если запускаете из другой директории, укажите путь к каталогу, содержащему папку `ymd/`, в переменной `PYTHONPATH`:

```powershell
# Windows PowerShell
$env:PYTHONPATH = "C:\path\to\ytd"; python -m ymd --album-id 36526 -q 2
```

```bash
# Linux / macOS
PYTHONPATH=/path/to/ytd python3 -m ymd --album-id 36526 -q 2
```

### Сборка в EXE для Windows

Если нужно запускать `ymd` на Windows без установленного Python, его можно собрать в автономный `.exe` с помощью **PyInstaller**. Сборку рекомендуется выполнять внутри чистого виртуального окружения, чтобы в файл не попали лишние пакеты.

#### 1. Подготовьте окружение и исходники

```powershell
git clone [https://github.com/ytd-dev/ytd.git](https://github.com/ytd-dev/ytd.git)
cd ytd
python -m venv .venv-build
.\.venv-build\Scripts\Activate.ps1

python -m pip install --upgrade pip
python -m pip install . pyinstaller
# Если нужна поддержка расшифровки encraw:
# python -m pip install ".[crypto]" pyinstaller
```

#### 2. Соберите исполняемый файл

**Вариант 1 - один файл (`dist\ymd.exe`, удобно переносить):**

```powershell
pyinstaller --onefile --console --name ymd `
  --collect-submodules ymd `
  --collect-submodules yandex_music `
  --collect-data certifi `
  ymd/__main__.py
```

**Вариант 2 - папка с файлами (`dist\ymd\ymd.exe`, быстрее запускается и реже вызывает ложные срабатывания антивирусов):**

```powershell
pyinstaller --onedir --console --name ymd `
  --collect-submodules ymd `
  --collect-submodules yandex_music `
  --collect-data certifi `
  ymd/__main__.py
```

#### 3. Проверьте сборку и настройте FFmpeg

```powershell
.\dist\ymd.exe --version
.\dist\ymd.exe --help
```

Нюансы работы с `ymd.exe`:
* **FFmpeg:** `ffmpeg.exe` не включается в сборку по умолчанию. Чтобы работала конвертация и ремукс (`-q 2`, `-q 192/256/320`, `--force-mp3`), установите FFmpeg в `PATH` либо просто положите `ffmpeg.exe` рядом с `ymd.exe`.
* **Настройки и токен:** `ymd.exe` использует те же пути, что и Python-версия (`%USERPROFILE%\.ymd\.env`, `%USERPROFILE%\.ymd\config.ini` и `./.env` в текущей папке запуска).
* **Очистка после сборки:** временные каталоги `build\`, `.venv-build\` и файл `ymd.spec` можно удалить, оставив только `dist\ymd.exe`.

---

## Авторизация и конфигурация

### Токен Яндекс ID и .env

Для доступа к API требуется OAuth-токен Яндекс ID. Для `-q 2` и загрузки FLAC нужен аккаунт с активной подпиской.

**Порядок поиска токена:**
1. Флаг `-t` / `--token`.
2. Переменная окружения `YANDEX_MUSIC_TOKEN`.
3. Файл `.env` в текущем рабочем каталоге (`./.env`), затем глобальный `~/.ymd/.env`.
4. Интерактивный **Device Flow**: программа покажет код и адреса подтверждения (`https://ya.ru/device` и `https://oauth.yandex.ru/device`). После входа в браузере токен автоматически сохранится в `~/.ymd/.env`.

**Формат файла `.env`:**

```ini
# ~/.ymd/.env или ./.env
YANDEX_MUSIC_TOKEN=0.yyy.xxxxx_xxxxxxxxxxxxxxxxxxxxxxxxxx
```

Особенности:
* Файл читается стандартной библиотекой (без `python-dotenv`), поддерживается UTF-8 с BOM (Блокнот и PowerShell 5.1). Программа всегда сохраняет файл без BOM.
* На Linux/macOS файлу `~/.ymd/.env` выставляются права `0600`. На Windows права наследуются от профиля пользователя; на общем ПК доступ можно ограничить командой:
  ```bat
  icacls "%USERPROFILE%\.ymd\.env" /inheritance:r /grant:r "%USERNAME%:F"
  ```
* Токен никогда не попадает в вывод консоли, логи, отчеты и `--debug` traceback.
* Если срок действия токена истек, удалите или обновите строку в `~/.ymd/.env` - при следующем запуске снова запустится Device Flow.

**Передача токена через переменную окружения:**

```powershell
# Windows PowerShell
$env:YANDEX_MUSIC_TOKEN = "<ВАШ_ТОКЕН>"
```

```bat
:: Windows cmd
set YANDEX_MUSIC_TOKEN=<ВАШ_ТОКЕН>
```

```bash
# Linux / macOS
export YANDEX_MUSIC_TOKEN="<ВАШ_ТОКЕН>"
```

### Конфиг по умолчанию config.ini

Постоянные настройки можно вынести в **`~/.ymd/config.ini`** (формат INI, секция `[ymd]`, имена ключей совпадают с флагами CLI, допускаются дефисы и подчеркивания):

```ini
[ymd]
quality = 320
dir = D:/Music
delay = 1
skip-existing = true
path-pattern = {artists}/{album}/{track_number_padded} - {title}
write-m3u = true
no-progress = false
```

* **Приоритет:** `флаги CLI > config.ini > значения по умолчанию`.
* **Управление конфигом:** `--config PATH` задает явный файл конфига; `--no-config` полностью отключает чтение `~/.ymd/config.ini`.
* **Булевы значения:** `true`/`1`/`yes`/`on` и `false`/`0`/`no`/`off` (без учета регистра).
* **Ограничения:** ключ `token` в `config.ini` запрещен (выводится `WARNING`, значение игнорируется и не печатается; храните токен в `.env`). Источники (`url`, `album-id` и т.д.), а также `--limit` и `--reverse` в конфиге не задаются. Неизвестный ключ или невалидное значение завершают запуск с кодом `2`.

---

## Использование

### Источники и форматы ссылок

Источник задается одним из взаимоисключающих флагов:

| Ключ | Назначение |
|---|---|
| `--url URL` | любая поддерживаемая ссылка `music.yandex.ru` |
| `--track-id ID` | ID трека (положительное целое) |
| `--album-id ID` | ID альбома (положительное целое) |
| `--artist-id ID` | ID артиста (вся дискография) |
| `--playlist-id ID` | `владелец/номер`, UUID, `lk.<uuid>` или `likes` ("Мне нравится") |
| `--batch-file FILE` | текстовый файл со списком ссылок (по одной на строку) |

**Поддерживаемые URL:**

```text
[https://music.yandex.ru/album/34454581](https://music.yandex.ru/album/34454581)                      альбом
[https://music.yandex.ru/album/34454581/track/134036245](https://music.yandex.ru/album/34454581/track/134036245)      трек внутри альбома
[https://music.yandex.ru/track/134036245](https://music.yandex.ru/track/134036245)                     трек
[https://music.yandex.ru/artist/23762456](https://music.yandex.ru/artist/23762456)                     дискография артиста
[https://music.yandex.ru/artist/23762456/tracks](https://music.yandex.ru/artist/23762456/tracks)              все треки артиста
[https://music.yandex.ru/artist/23762456/podcasts](https://music.yandex.ru/artist/23762456/podcasts)            подкасты артиста
[https://music.yandex.ru/playlists/](https://music.yandex.ru/playlists/)<uuid>                    публичный плейлист по UUID
[https://music.yandex.ru/playlists/lk](https://music.yandex.ru/playlists/lk).<uuid>                 "Мне нравится" (любой открытый аккаунт)
[https://music.yandex.ru/playlists/ar](https://music.yandex.ru/playlists/ar).<uuid>                 автоплейлист артиста
[https://music.yandex.ru/users/](https://music.yandex.ru/users/)<login>/playlists/<kind>      старый числовой формат (0/1/2/3/1000+)
[https://music.yandex.ru/users/](https://music.yandex.ru/users/)<login>/playlists/likes       "Мне нравится" (свой или чужой с фоллбэком)
```

Нюансы работы со ссылками:
* **Всегда берите ссылки с `?utm_...` в кавычки.** В `cmd`, PowerShell и `bash` неэкранированный символ `&` разбивает команду на части, из-за чего флаги после ссылки (например `-q 320`) не доходят до программы.
* **Чужой `likes`:** для ссылки `users/<login>/playlists/likes` чужого аккаунта программа автоматически пробует старый маршрут `.../playlists/3`; если доступ закрыт, выводится понятная ошибка с подсказкой использовать `lk.<uuid>`.
* **Подкасты артиста (`/artist/<id>/podcasts`):** собираются из релизов артиста с `meta_type == 'podcast'` с пагинацией.
* **Свой `likes` и `.../playlists/3`:** у одного и того же аккаунта состав треков по этим маршрутам может незначительно отличаться на стороне API.

### Качество звука

Режим задается флагом `-q` / `--quality`:

| Значение | Что запрашивается у API | Итоговый файл на диске |
|---|---|---|
| `0` (по умолчанию) | AAC 64 | `.m4a` без конвертации; для подкастов без AAC - честный `.mp3`. FLAC не опрашивается |
| `1` | AAC 192 | `.m4a` без конвертации (фактический VBR ниже 192 - норма кодека). FLAC не опрашивается |
| `2` | максимум (сначала lossless) | FLAC -> `.flac` (ремукс из MP4); если FLAC нет - обязательная конвертация в `.mp3` с битрейтом источника |
| `192` / `256` / `320` | lossless (FLAC) и MP3 | строго `.mp3`: если есть FLAC - перекодируется в CBR запрошенного битрейта; для lossy - `min(запрошенный, источник)` без апскейла |

Дополнительные флаги качества:
* `--force-mp3` - конвертирует AAC в MP3 (64 или 192 kbps CBR) при `-q 0` или `-q 1`. С режимами `2/192/256/320` не используется (код возврата `2`).
* `--compatibility-level 1` - никогда не запрашивает FLAC (ни при `-q 2`, ни при `-q 192/256/320`) и сохраняет MP3 с тегами **ID3v2.3** вместо ID3v2.4 для старых плееров и автомагнитол.
* Если источником уже является MP3 нужного битрейта, FFmpeg не вызывается - файл сохраняется напрямую.
* Фактический активный режим всегда печатается в шапке запуска (например, `Качество: -q 320 -> MP3 320kbps CBR (FLAC проверяется; без FLAC - не выше источника)`).

### Пути сохранения и шаблоны

* `--dir PATH` - корневая папка загрузки (по умолчанию текущий каталог).
* `--path-pattern PATTERN` - шаблон пути внутри `--dir`. Если не указан, выбирается автоматически по типу источника:

| Тип источника | Шаблон по умолчанию |
|---|---|
| Одиночный трек (`/track/...`, `--track-id`) | `{artists} - {title}` |
| Альбом (`/album/...`, `--album-id`) | `{artists} - {album}/{track_number_padded} {artists} - {title}` |
| Дискография артиста (`/artist/<id>`, `--artist-id`) | `{artists}/{album}/{track_number_padded} {artists} - {title}` |
| Треки/подкасты артиста, автоплейлист `ar.<uuid>` | `{artists}/{artists} - {title}` |
| Плейлист (`<uuid>`, `lk.<uuid>`, `likes`, старый формат) | `{playlist}/{artists} - {title}` |

**Доступные плейсхолдеры:**

| Плейсхолдер | Значение |
|---|---|
| `{id}`, `{title}` | ID трека / название |
| `{artists}`, `{artist}` | все артисты / первый артист |
| `{album}`, `{album_artist}` | название альбома / альбомный артист |
| `{playlist}` | название плейлиста (вне плейлистов - пусто) |
| `{track_number}`, `{track_number_padded}` | сквозной номер трека в релизе (`01..32`, решает многодисковые альбомы) |
| `{real_track_number}`, `{real_track_number_padded}` | номер трека внутри диска/тома |
| `{disc_number}` | номер диска |
| `{year}`, `{genre}` | год (`album.year` -> `release_date` -> `track.pub_date`) / жанр |
| `{duration}`, `{bitrate}` | длительность (сек) / битрейт |
| `{extension}`, `{extension_no_dot}` | расширение с точкой (`.mp3`) и без (`mp3`) |

Пустые плейсхолдеры и пустые сегменты пути автоматически схлопываются.

### Поведение при записи файлов

* **Защита от перезаписи:** по умолчанию существующие файлы не затираются - новому файлу добавляется суффикс ` (1)` и выводится предупреждение о совпадении имен.
* **`--skip-existing`:** пропускает треки, имя которых (без расширения) уже есть в целевой папке (`.mp3`, `.m4a`, `.flac`, `.mp4`). Если в шаблоне нет `{bitrate}`/`{extension}`, проверка идет до запроса `tracks_file_info` (0 сетевых запросов на пропущенный трек).
* **`--overwrite`:** разрешает перезапись существующих файлов (и при скачивании, и в FFmpeg). При совместном использовании `--skip-existing` имеет приоритет над `--overwrite`.
* **Атомарная запись:** данные пишутся потоково во временный `.part` и переименовываются в целевой файл только после завершения. При ошибке или `Ctrl+C` временные файлы удаляются.
* **`--unsafe-path`:** отключает санитайзер символов в именах (служебные разделители пути `/` и `\` по-прежнему вырезаются из значений плейсхолдеров).

### Метаданные: обложки, тексты, теги

**Обложки:**
* По умолчанию встраиваются в теги (`--embed-cover`); с `--no-embed-cover` сохраняются рядом в файл `cover.jpg`.
* `--cover-resolution original|N` (по умолчанию `600`, допустимы `100/200/300/600/1000` или `original`). Недостающий размер автоматически откатывается к ближайшему доступному (`запрошенный -> 1000 -> 600 -> 300 -> 200 -> 100`).
* Если родной размер обложки на CDN меньше запрошенного, программа определяет фактические размеры (PNG/JPEG) и один раз выводит предупреждение `у источника максимум WxH`.
* Тип картинки (JPEG/PNG) определяется по сигнатуре байтов. Кэш двухуровневый: в памяти (LRU на 12 записей) и на диске `~/.ymd/covers` (автоматический лимит 500 файлов / 100 МБ с вытеснением старых по `mtime`). Очистить кэш можно флагом `--clear-cache`.

**Тексты песен (`--lyrics-format`):**
* `NONE` (по умолчанию) - не запрашивать.
* `TEXT` - записать текст в теги (`USLT` / `©lyr` / `LYRICS`).
* `LRC` - сохранить синхронный текст рядом в `<имя>.lrc`; если синхронного текста нет, в теги записывается обычный текст.

**Теги по форматам:**
* **MP3:** ID3v2.4 (или ID3v2.3 при `--compatibility-level 1`): `TIT2 TALB TPE1 TPE2 TDRC TRCK TPOS TCON USLT APIC WOAF`. Старые кадры `USLT`/`APIC` очищаются перед записью.
* **M4A:** `©nam ©alb ©ART aART ©day trkn disk ©gen ©lyr covr ©cmt`.
* **FLAC:** Vorbis-комментарии (`TITLE ALBUM ARTIST ALBUMARTIST DATE TRACKNUMBER DISCNUMBER GENRE LYRICS COMMENT`) и `METADATA_BLOCK_PICTURE` без дублей.
* Ссылка `https://music.yandex.ru/track/<id>` всегда записывается в теги во всех форматах. Для подкастов и аудиокниг из листинга артиста недостающие `year`/`genre` автоматически догружаются из полных данных альбома.

### Фильтрация, пакетная работа и режимы

| Ключ | Назначение |
|---|---|
| `--stick-to-artist` | для источника "артист": только релизы, где артист указан основным |
| `--only-music` | для источника "артист": исключает подкасты и аудиокниги |
| `--limit N` | обработать не более `N` треков источника (применяется после `--reverse`) |
| `--reverse` | развернуть порядок треков источника (удобно с `--limit` для докачки новых треков с хвоста) |
| `--download-archive FILE` | файл с ID скачанных треков (в стиле `yt-dlp`); повторные запуски пропускают их до обращения к API, даже если файлы переименованы или перенесены |
| `--batch-file FILE` | последовательная обработка списка ссылок из файла (`#` - комментарий, пустые строки игнорируются) через один HTTP-клиент |
| `--write-m3u` | создает рядом с файлами плейлист `<Источник>.m3u8` (UTF-8, `#EXTM3U`/`#EXTINF`, относительные пути через `/`) |
| `--dry-run` | выводит план путей и пропусков без запросов `tracks_file_info` и без записи на диск |
| `--list-only` | сохраняет список треков в `tracks_list_<timestamp>.txt` без скачивания |
| `--save-unavailable` | сохраняет список недоступных треков в `unavailable_tracks_<timestamp>.txt` |
| `--recheck` | автономная проверка битрейтов всех аудиофайлов (`.mp3`, `.m4a`, `.mp4`, `.flac`) в `--dir` через `mutagen` (отчет `bitrate_report_<timestamp>.txt`); по умолчанию группирует lossy-битрейты к стандартной сетке |
| `--raw-bitrates` | модификатор `--recheck`: выводит точные неокругленные битрейты из `mutagen` |
| `--clear-cache` | очищает кэш обложек `~/.ymd/covers` (не затрагивая `.env` и `config.ini`); работает и автономно, и перед закачкой |

### Сеть, надежность и коды возврата

* **HTTP Keep-Alive:** все запросы (API, Device Flow, обложки, fallback) идут через единую `requests.Session` с учетом `--proxy`, `--timeout` и `--no-check-certificate`.
* **Ретраи и backoff на `429`:** сетевые обрывы, таймауты и `5xx` повторяются по `--tries` и `--retry-delay`. При `429 Too Many Requests` учитывается заголовок `Retry-After` (секунды или HTTP-дата), либо пауза растет экспоненциально с потолком `60` с. Ошибки `400/401/403/404` не повторяются.
* **Прогресс-бар:** отображается одной строкой (`МБ`, `%`, скорость) только в интерактивном терминале (TTY); отключается флагом `--no-progress`.
* **Коды возврата:**
  * `0` - успешное завершение (включая 0 треков после фильтрации).
  * `1` - ошибка API, авторизации, недоступного источника, сети после повторов или хотя бы одной ссылки в `--batch-file`.
  * `2` - ошибка аргументов CLI или невалидный `config.ini`.
  * `130` - прерывание по `Ctrl+C`.

---

## Примеры команд

**Один трек в максимальном качестве (FLAC или MP3):**
```bash
ymd --url "[https://music.yandex.ru/album/34454581/track/134036245](https://music.yandex.ru/album/34454581/track/134036245)" -q 2
```

**Регулярная синхронизация "Мне нравится" с архивом и плейлистом `.m3u8`:**
```bash
ymd --playlist-id likes -q 320 --dir D:\Music --download-archive D:\Music\archive.txt --write-m3u --delay 1
```

**Забрать 10 последних добавленных треков из плейлиста:**
```bash
ymd --url "[https://music.yandex.ru/playlists/lk](https://music.yandex.ru/playlists/lk).<uuid>" -q 2 --reverse --limit 10
```

**Пакетная загрузка нескольких ссылок из файла:**
```bash
ymd --batch-file links.txt -q 320 --dir D:\Music --skip-existing --delay 1
```

**Предпросмотр раскладки файлов без скачивания (`--dry-run`):**
```bash
ymd --album-id 36526 --path-pattern "{album_artist}/{year} - {album}/CD{disc_number}/{real_track_number_padded} - {title}" --dry-run
```

**Дискография артиста без подкастов и сторонних релизов:**
```bash
ymd --url "[https://music.yandex.ru/artist/25114406](https://music.yandex.ru/artist/25114406)" -q 320 --stick-to-artist --only-music --skip-existing
```

**Максимальная совместимость со старыми плеерами (без FLAC, ID3v2.3):**
```bash
ymd --album-id 36526 -q 2 --compatibility-level 1
```

**Обложка отдельным файлом и тексты в теги:**
```bash
ymd --album-id 30325160 --no-embed-cover --lyrics-format TEXT --cover-resolution original
```

**Проверка битрейтов скачанной библиотеки (без сети и токена):**
```bash
ymd --dir D:\Music --recheck
ymd --dir D:\Music --recheck --raw-bitrates
```

**Очистка кэша обложек:**
```bash
ymd --clear-cache
```

**Работа через SOCKS5-прокси:**
```bash
ymd --album-id 41097326 -q 2 --proxy socks5://127.0.0.1:1080 --delay 1 --tries 4 --retry-delay 3
```

---

## Полная справка по ключам CLI

```text
usage: ymd [-h] [-v] [--url URL | --track-id ID | --album-id ID |
           --artist-id ID | --playlist-id PLAYLIST | --batch-file FILE]
           [--clear-cache] [--recheck] [--raw-bitrates]
           [-q {0,1,2,192,256,320}] [--force-mp3] [--dir PATH]
           [--path-pattern PATTERN] [--compatibility-level {0,1}]
           [--overwrite] [--skip-existing] [--unsafe-path] [--list-only]
           [--download-archive FILE] [--write-m3u] [--limit N] [--reverse]
           [--dry-run] [--save-unavailable] [--stick-to-artist] [--only-music]
           [--embed-cover] [--no-embed-cover] [--cover-resolution original|N]
           [--lyrics-format {NONE,TEXT,LRC}] [-t TOKEN] [--tries N]
           [--retry-delay SEC] [--delay SEC] [--timeout SEC] [--proxy PROXY]
           [--no-check-certificate] [--no-progress] [--config PATH]
           [--no-config] [-d]
```

| Ключ | По умолчанию | Назначение |
|---|---|---|
| `-h, --help` | - | справка по CLI с примерами |
| `-v, --version` | - | вывести версию (`ymd 0.0.4`) и выйти |
| `--url` | - | ссылка на трек, альбом, артиста или плейлист |
| `--track-id` | - | ID трека |
| `--album-id` | - | ID альбома |
| `--artist-id` | - | ID артиста (дискография) |
| `--playlist-id` | - | `владелец/номер`, UUID, `lk.<uuid>` или `likes` |
| `--batch-file` | - | файл со ссылками (по одной на строку, `#` - комментарий) |
| `--clear-cache` | выкл | очистить `~/.ymd/covers` (автономно или перед закачкой) |
| `--recheck` | выкл | отчет по фактическим битрейтам файлов в `--dir` |
| `--raw-bitrates` | выкл | с `--recheck`: точные битрейты без округления к сетке |
| `-q, --quality` | `0` | качество: `0`, `1`, `2`, `192`, `256`, `320` |
| `--force-mp3` | выкл | конвертировать AAC в MP3 при `-q 0/1` |
| `--dir` | `.` | корневой каталог сохранения |
| `--path-pattern` | по типу источника | шаблон пути внутри `--dir` |
| `--compatibility-level` | `0` | `1` - без FLAC и с тегами ID3v2.3 |
| `--overwrite` | выкл | перезаписывать существующие файлы |
| `--skip-existing` | выкл | пропускать уже существующие в целевой папке файлы |
| `--unsafe-path` | выкл | отключить санитайзер имен файлов |
| `--list-only` | выкл | сохранить список треков без скачивания |
| `--download-archive` | - | файл архива ID скачанных треков |
| `--write-m3u` | выкл | создать `.m3u8` плейлист рядом со скачанными файлами |
| `--limit` | - | ограничить обработку первыми `N` треками |
| `--reverse` | выкл | развернуть порядок треков источника |
| `--dry-run` | выкл | показать план загрузки без сети и записи на диск |
| `--save-unavailable` | выкл | сохранить список недоступных треков в файл |
| `--stick-to-artist` | выкл | для артиста: только основные релизы |
| `--only-music` | выкл | для артиста: пропустить подкасты и аудиокниги |
| `--embed-cover` | вкл | встраивать обложку в теги |
| `--no-embed-cover` | - | сохранять обложку рядом как `cover.jpg` |
| `--cover-resolution` | `600` | размер обложки: `original` или число >= 100 |
| `--lyrics-format` | `NONE` | формат текстов: `NONE`, `TEXT`, `LRC` |
| `-t, --token` | env / `.env` / Device Flow | OAuth-токен Яндекс ID |
| `--tries` | `20` | количество повторов при сетевом сбое (>= 1) |
| `--retry-delay` | `5` | базовая пауза между повторами, сек (>= 0) |
| `--delay` | `0` | пауза между треками, сек (>= 0) |
| `--timeout` | `20` | таймаут запросов и скачивания, сек (>= 1) |
| `--proxy` | - | URL прокси (`http://...`, `socks5://...`) |
| `--no-check-certificate` | выкл | отключить проверку TLS-сертификатов |
| `--no-progress` | выкл | отключить прогресс-бар в терминале |
| `--config` | `~/.ymd/config.ini` | явный путь к INI-конфигу |
| `--no-config` | выкл | игнорировать конфиг по умолчанию |
| `-d, --debug` | выкл | подробный вывод и полный traceback ошибок |

---

## Структура проекта

```text
ytd/
├── .github/workflows/ci.yml   CI: ruff, mypy, pytest (Ubuntu + Windows, Python 3.10/3.12/3.14)
├── pyproject.toml             метаданные пакета, зависимости, точка входа ymd
├── README.md
├── tests/                     офлайн и интеграционные тесты (742 теста)
└── ymd/
    ├── __main__.py            точка входа (python -m ymd)
    ├── config.py              AppConfig, константы, плейсхолдеры путей
    ├── exceptions.py          иерархия исключений (API / resolve / download / metadata / fs)
    ├── api/
    │   ├── client.py          ConfiguredRequest, Keep-Alive, ретраи, 429 backoff, Device Flow
    │   └── resolver.py        разбор ссылок и ID в источники API
    ├── cli/
    │   ├── parser.py          парсер CLI, чтение .env и config.ini
    │   └── main.py            оркестратор прогона, batch-режим, отчеты
    ├── core/
    │   ├── archive.py         DownloadArchive (--download-archive)
    │   ├── quality.py         матрица качества, выбор потока и план конвертации
    │   ├── downloader.py      потоковая загрузка в .part, нумерация, коллизии, .m3u8, --recheck
    │   └── converter.py       FFmpeg: конвертация в MP3 и ремукс в FLAC
    ├── metadata/
    │   ├── tags.py            запись ID3v2.4/v2.3, MP4-атомов и Vorbis
    │   ├── covers.py          обложки, определение размеров PNG/JPEG, LRU и дисковый кэш
    │   └── lyrics.py          тексты песен (TEXT / LRC)
    └── filesystem/
        ├── naming.py          шаблоны путей, плейсхолдеры, санитайзер
        └── paths.py           безопасная запись, уникальные имена, контекстные шаблоны
```

---

## Известные ограничения

| Ограничение | Влияние | Как обойти / пояснение |
|---|---|---|
| `--recheck` читает битрейты через `mutagen`, без `ffprobe` | для части MP4/FLAC битрейт может не определяться | намеренное решение, чтобы режим работал без FFmpeg; такие файлы выводятся отдельной строкой |
| Отсутствие FFmpeg в режимах `-q 2`, `-q 192/256/320` и `--force-mp3` | файл сохраняется в нативном формате (например `.m4a`) с предупреждением | прогон не прерывается; установите FFmpeg, если нужен гарантированный MP3/FLAC |
| Расхождение состава между `.../playlists/3` и `likes` у одного аккаунта | два корректных маршрута могут отдавать слегка разный список | особенность API Яндекс Музыки |
| `--list-only` не применяет `--path-pattern` | в файл всегда пишется `Артист - Название` | для предпросмотра итоговых путей используйте `--dry-run` |
| MP3 по умолчанию сохраняется с ID3v2.4 | старые автомагнитолы и плееры могут не читать часть тегов | используйте `--compatibility-level 1` (ID3v2.3) |

---

## История изменений

### Версия 0.0.4

**Поддержка API и зависимостей**
* Обновлена минимальная версия библиотеки до `yandex-music>=3.2.3`: поддержаны актуальные модели API (`Album`, `Artist`, `Playlist`, `Track`, `TracksList`), необязательные поля (`Playlist.cover` и др.) и устранены предупреждения о неизвестных полях и опечатке `playlistAbsense`.
* Поддержка `socks5://` теперь работает из коробки (зависимость `PySocks` подтягивается автоматически через `requests[socks]`).
* Добавлен опциональный extra `[crypto]` (`cryptography>=41.0`) и понятная подсказка при попытке загрузки зашифрованных потоков `encraw`.

**Синхронизация и автоматизация**
* `--download-archive FILE` - текстовый архив скачанных ID треков с пропуском до обращения к API.
* `--batch-file FILE` - пакетная обработка файла со ссылками (поддержка UTF-8 BOM и `#`-комментариев) через единый HTTP-клиент и с общей статистикой.
* `--write-m3u` - автоматическое создание `.m3u8` плейлиста (UTF-8, `#EXTM3U`/`#EXTINF`, относительные пути через `/`).
* `~/.ymd/config.ini` (`--config`, `--no-config`) - конфиг по умолчанию на стандартном `configparser` с приоритетом `CLI > config.ini > defaults` и защитой от хранения токена в конфиге.
* `--limit N` и `--reverse` - выборка нужного количества треков в прямом или обратном порядке.

**UX, метаданные и надежность**
* `--dry-run` - предпросмотр итоговых путей, пропусков и недоступных треков без скачивания и создания папок.
* Компактный прогресс-бар в интерактивном терминале (`МБ`, `%`, скорость) с флагом `--no-progress`.
* Умный backoff на `429 Too Many Requests`: обработка заголовка `Retry-After` или экспоненциальная пауза до 60 с.
* Автоматическое ограничение дискового кэша обложек `~/.ymd/covers` (500 файлов / 100 МБ по `mtime`) и флаг `--clear-cache`.
* Обогащение метаданных (`year`, `genre`, альбом) для подкастов и аудиокниг из листинга артиста.
* Фоллбэк для чужого `users/<login>/playlists/likes` на маршрут `.../playlists/3`.
* Предупреждение о родном размере обложки (`у источника максимум WxH`) через разбор заголовков PNG/JPEG без Pillow.
* Округление lossy-битрейтов к стандартной сетке в `--recheck` и флаг `--raw-bitrates` для точных значений.
* Настроен GitHub Actions CI (`ruff`, `mypy`, `pytest` на Ubuntu и Windows для Python 3.10 / 3.12 / 3.14; 742 теста).

### Версия 0.0.3

**Исправления ошибок**
* Исправлено пакетное раскрытие коротких треков (`TrackShort`) в плейлистах и "Мне нравится": ID корректно сопоставляются по числовому ключу без лишних одиночных запросов.
* Исправлена совместимость с FFmpeg 8.x при записи в промежуточный `.part` (контейнер передается явно через `-f`).
* Исправлена конвертация MP3 в MP3 "на месте" (входной файл больше не удаляется вместо результата) и обработка коллизий имен при конвертации.
* Сетевые сбои и ошибки авторизации больше не маскируются под статус "трек недоступен".
* Временные `.part` и недописанные файлы гарантированно удаляются при ошибках ФС и прерывании по `Ctrl+C`.

**Производительность и сеть**
* Внедрен `ConfiguredRequest` с единой `requests.Session` (HTTP Keep-Alive), потоковой записью аудио чанками и применением `--proxy`/`--timeout`/`--no-check-certificate` ко всем запросам, включая Device Flow.
* Ускорен `--skip-existing`: кэширование списков каталогов и ранняя проверка до обращения к API.
* Внедрен LRU-кэш обложек в памяти (12 записей), права `0600` для `.env` и полное исключение токена из вывода.
* `--recheck` расширен на все поддерживаемые форматы (`.mp3`, `.m4a`, `.mp4`, `.flac`).

**CLI и разбор ссылок**
* Обновлена справка CLI: баннер с версией, выровненные колонки описаний и блок примеров; предупреждение об отсутствии FFmpeg выводится один раз в шапке запуска.
* Добавлена валидация ID и читаемые сообщения об ошибках для несуществующих треков, альбомов и артистов.
* Улучшен разбор ссылок (`/album/<id>/track/<id>`, `/track/from/...`, `ar.<uuid>`) и пагинация при отсутствии `pager.total`.
* Удален неиспользуемый модуль `core/formats.py`, добавлены интеграционные тесты с FFmpeg (всего 637 тестов).

### Версия 0.0.2

* **Переработана логика качества:** `-q 192/256/320` проверяют наличие FLAC и кодируют MP3 CBR из lossless (для lossy - без апскейла); `-q 2` без FLAC обязательно конвертирует поток в MP3 вместо `.m4a`; усилен `--compatibility-level 1`; фактический режим качества выводится в шапке запуска.
* **Контекстные шаблоны путей:** автоматический выбор `--path-pattern` по типу источника, добавлен плейсхолдер `{playlist}`, поддержаны маршруты `/artist/<id>/tracks`, `/artist/<id>/podcasts` и `ar.<uuid>`.
* **Установка:** добавлена и документирована установка напрямую из GitHub через `pip`/`pipx`.

### Версия 0.0.1

* Первый публичный релиз консольного загрузчика с поддержкой треков, альбомов, дискографий и плейлистов (`lk.<uuid>`, `ar.<uuid>`, UUID, `likes` и старый числовой формат).
* Безопасная запись через `.part`, защита от перезаписи (`--overwrite`, `--skip-existing`, уникальные суффиксы) и корректная обработка статусов FFmpeg.
* Device Flow с автосохранением токена в `~/.ymd/.env` (поддержка UTF-8 BOM, без внешних библиотек).
* Запись тегов ID3v2.4/v2.3, MP4 и FLAC без дублей кадров и обложек, определение MIME по байтам, ссылка на трек в тегах.
* Валидация параметров CLI и отказ от повторов при ошибках `400/401/403/404`.

---

## Отказ от ответственности

* Проект создан исключительно в ознакомительных, образовательных и исследовательских целях (Proof of Concept).
* Автор не преследует целей нарушения авторских прав, не извлекает коммерческой выгоды и не распространяет объекты интеллектуальной собственности. Все права на аудиоматериалы, обложки, метаданные и товарные знаки принадлежат их законным владельцам и сервису Яндекс Музыка.
* Программа использует стороннюю библиотеку API и стандартную авторизацию Яндекс ID (OAuth2 Device Flow), действуя от имени пользователя при наличии его персонального аккаунта и активной подписки.
* Пользователь несет единоличную ответственность за соблюдение законодательства об авторском праве и условий использования сервиса Яндекс Музыка.
* Программное обеспечение предоставляется "как есть" (AS IS), без каких-либо гарантий. Автор не несет ответственности за блокировки аккаунтов, потерю данных или любой сопутствующий ущерб.