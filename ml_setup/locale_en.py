"""English texts of the wizard, keyed by the Russian ones in the code (see i18n.tr). tests/test_i18n.py keeps
every Russian text of ml_setup here, with the same {fields}."""

ENGLISH = {
    # cli
    "После нажатия клавиши откроется Claude Code с /doctor": "Claude Code opens with /doctor once you press a key",
    "Агент не запустился; запусти сам: {command}": "The agent did not start; run it yourself: {command}",
    "Сетап убран.": "The setup is removed.",
    " на шаге «{step}»": " at the step \"{step}\"",
    "Прошлый запуск не дошел до конца{where}: сделанное сохранено, продолжаю. Ничего не меняй — Enter.":
        "The last run did not finish{where}: what it did is kept, continuing. To change nothing, press Enter.",
    "Ничего не изменено.": "Nothing changed.",
    "Сетап на этой машине еще не ставился.": "The setup has not been installed on this machine yet.",
    "Режим {mode} вступит в силу в новой сессии {agent}.": "The {mode} mode takes effect in a new {agent} session.",
    "Агент {agent} не выбран при установке.": "{agent} was not selected during installation.",
    "В {path} есть свои правила. Перенеси их в отдельный файл .rules и повтори команду.":
        "Custom rules in {path}. Move them to a separate .rules file and retry.",
    "Переключение не завершено. Повтори команду mode {mode} --agent {agent}.":
        "The switch is incomplete. Retry mode {mode} --agent {agent}.",
    "  режим Codex: {mode}": "  Codex mode: {mode}",
    "План переключения (--dry-run, ничего не изменено):": "Switch plan (--dry-run, nothing changed):",
    "Режим {mode}:": "The {mode} mode:",
    "Пакет обновлен после последней установки: сначала запусти setup.sh, потом mode.":
        "The package changed after the last install: run setup.sh first, then mode.",
    "Пакет сетапа обновился во время установки, файлы могли остаться от прежней версии: запусти setup снова. "
    "До этого mode режим не переключит":
        "The setup's package changed during the install, the files may be of the version before: run setup again. "
        "Until then mode will not switch",
    "Режим {mode} уже стоит, ничего не изменено.": "The {mode} mode is already on, nothing changed.",
    "Укажи режим: setup.sh rules classic|native|fast": "Name the mode: setup.sh rules classic|native|fast",
    "Укажи режим: setup.sh mode classic|native|fast": "Name the mode: setup.sh mode classic|native|fast",
    "Режим указывают только команды mode и rules: setup.sh mode|rules classic|native|fast":
        "Only the mode and rules commands take a mode: setup.sh mode|rules classic|native|fast",
    "Файлов сетапа: {count}; MCP: ": "Setup files: {count}; MCP: ",
    "Сетап вручную не менялся.": "Nobody changed the setup by hand.",
    "План удаления (--dry-run, ничего не изменено):": "Removal plan (--dry-run, nothing changed):",
    "Обрати внимание:": "Note:",
    "Остановлено: {error}": "Stopped: {error}",
    "\nПрервано; уже сделанное останется, повторный запуск продолжит.":
        "\nInterrupted; what is done stays, the next run continues.",
    "\nОстановлено: вопрос без ответа, ввод закрыт. Запусти setup в терминале или с --answers ФАЙЛ.":
        "\nStopped: a question got no answer, the input is closed. Run setup in a terminal or with --answers FILE.",
    " Сделанное сохранено.": " What was done is kept.",
    "Внутренняя ошибка сетапа: {kind}: {error}.{saved} Лог: {log}": "Internal error of the setup: {kind}: {error}.{saved} Log: {log}",
    "Применить?": "Apply?",
    ": разовая проверка установки и чистка лишнего (неиспользуемые MCP, плагины, скиллы, дубли в инструкциях)":
        ": a one-time check of the installation and cleanup of what is not needed (unused MCP servers, plugins, "
        "skills, duplicates in the instructions)",
    "Ручные правки сетапа:\n  ": "Changes made to the setup by hand:\n  ",
    "Убрать сетап: правила, хуки, настройки, MCP и плагины, которые ставил визард? Твои файлы и правки останутся.":
        "Remove the setup: the rules, hooks, settings, MCP servers and plugins the wizard installed? "
        "Your own files and edits stay.",
    "Запусти Claude Code и набери /doctor": "Start Claude Code and type /doctor",
    "нет": "none",
    # detect
    "не установлен": "not installed",
    "установлен, вход не выполнен": "installed, not signed in",
    "вход выполнен ({details})": "signed in ({details})",
    "вход выполнен": "signed in",
    "ключ в переменных окружения": "key in the environment variables",
    "API-ключ": "API key",
    # files
    "{what} отличается от версии сетапа. Что сделать?": "{what} differs from the setup's version. What to do?",
    "сейчас": "now",
    "сетап": "setup",
    "обновлен: {path}": "updated: {path}",
    "создан: {path}": "created: {path}",
    "Заменить, старое сохранить в бэкап": "Replace it, keep the old one in a backup",
    "Оставить мое": "Keep mine",
    "Показать разницу": "Show the difference",
    "Файл {path}": "File {path}",
    "оставлен как есть: {path}": "left as it is: {path}",
    "возвращен твой файл из бэкапа: {path}": "your file restored from the backup: {path}",
    "удален (больше не входит в сетап): {path}": "removed (no longer part of the setup): {path}",
    "оставлен, есть твои правки: {path}": "kept, it has your edits: {path}",
    # installer
    "все уже стояли": "all were installed already",
    "уже стоит": "installed already",
    "уже есть": "exists already",
    "создан": "created",
    "{file_count} на месте, без изменений": "{file_count} in place, unchanged",
    "изменено {changed}, без изменений {unchanged}": "changed {changed}, unchanged {unchanged}",
    "уже актуальны": "up to date already",
    "уже подключены": "connected already",
    "уже подключен": "connected already",
    "уже стоят": "installed already",
    "настройки Claude Code": "Claude Code settings",
    "настройки сетапа убраны из Claude Code": "the setup's settings removed from Claude Code",
    "Программы": "Programs",
    "Python для хуков": "Python for hooks",
    "Файлы, хуки и скиллы": "Files, hooks and skills",
    "Правила": "Rules",
    "Настройки агентов": "Agent settings",
    "MCP-серверы": "MCP servers",
    "Плагины Claude": "Claude plugins",
    "Команды слоев": "Layer commands",
    "не удались: {failures}": "failed: {failures}",
    "Команда слоя «{title}» не удалась: {reason}": "The layer command \"{title}\" failed: {reason}",
    "Команды слоев (программы, которые слой ставит в конце)": "Layer commands (programs a layer installs at the end)",
    "запусти setup снова: команды слоя повторяются при каждой установке": "run setup again: layer commands run on every install",
    "Входы": "Sign-ins",
    "не выбран": "not chosen",
    "нет GitHub CLI": "no GitHub CLI",
    "ждет входа в GitHub": "waits for a GitHub sign-in",
    "Claude Code не выбран": "Claude Code not chosen",
    "все входы уже выполнены": "all signed in already",
    "В {path} после сетапа появился другой текст, поэтому прежний файл не возвращен поверх него: он лежит в {backup}":
        "{path} got other text after the setup, so the earlier file was not put back over it: it is in {backup}",
    "хуки Codex": "Codex hooks",
    "Пока хук main_push.py не подтвержден в Codex (/hooks), push в основную ветку ничто не проверяет":
        "Until the hook main_push.py is trusted in Codex (/hooks), nothing checks a push to the main branch",
    "Codex спросит подтверждение для новых хуков при первом запуске: это его защита, так и задумано":
        "Codex asks to confirm new hooks on its first start: that is its protection, as intended",
    "хуки сетапа убраны из Codex": "the setup's hooks removed from Codex",
    "поставь недостающую программу сам (или открой новый терминал) и запусти setup снова":
        "install the missing program yourself (or open a new terminal) and run setup again",
    "исправь или убери файл из сообщения и запусти setup снова": "fix or remove the file from the message and run setup again",
    "поставлен {tool}": "installed {tool}",
    "uv не найден: запускай визард через setup.sh / setup.ps1, они его ставят":
        "uv not found: start the wizard with setup.sh / setup.ps1, they install it",
    "поставь GitHub CLI (https://cli.github.com) и запусти setup снова: GitHub MCP подключится":
        "install GitHub CLI (https://cli.github.com) and run setup again: GitHub MCP gets connected",
    "войди в GitHub ({gh}) и запусти setup снова: GitHub MCP подключится":
        "sign in to GitHub ({gh}) and run setup again: GitHub MCP gets connected",
    "\n{title}: вход пропущен, продолжаю.": "\n{title}: sign-in skipped, continuing.",
    "создан Python для хуков: {venv}": "created Python for hooks: {venv}",
    "Блок правил сетапа в {path} (ты его правил)": "The setup's rules block in {path} (you edited it)",
    "Блок правил сетапа в {path} удален тобой; вернуть его": "The setup's rules block in {path} was removed by you; put it back",
    "правила обновлены: {path}": "rules updated: {path}",
    "Твой {name} будет сохранен в {backup}, а файл получит правила сетапа; вернуть его можно будет через setup uninstall":
        "Your {name} will be kept in {backup}, and the file gets the setup's rules; setup uninstall brings it back",
    "Твой прежний {name} сохранен в {backup}: правила сетапа заменили его. Вернуть: setup uninstall. Вручную: {command} "
    "(тогда следующий запуск setup снова заменит файл)":
        "Your earlier {name} is kept in {backup}: the setup's rules replaced it. To bring it back: setup uninstall. "
        "By hand: {command} (then the next setup run replaces the file again)",
    "твой прежний {name} возвращен из {backup}": "your earlier {name} restored from {backup}",
    "правила сетапа убраны из {name}": "the setup's rules removed from {name}",
    "удалено созданное сетапом: {path}": "removed what the setup created: {path}",
    "удален: {path}": "removed: {path}",
    "блок правил удален: {name}": "rules block removed: {name}",
    "хук удален или изменен вручную: {event} {script} в {path}": "hook removed or changed by hand: {event} {script} in {path}",
    "настройка изменена вручную: {key} в {path}": "setting changed by hand: {key} in {path}",
    "поставь GitHub CLI (https://cli.github.com) и запусти setup снова":
        "install GitHub CLI (https://cli.github.com) and run setup again",
    "войди позже: ": "sign in later: ",
    "Node.js обновлен до {major}.{minor}": "Node.js updated to {major}.{minor}",
    "{title}: вход не выполнен. Войти сейчас? Откроется браузер; Ctrl+C — пропустить вход":
        "{title}: not signed in. Sign in now? A browser opens; Ctrl+C skips the sign-in",
    "\n{title}: вход пропущен.": "\n{title}: sign-in skipped.",
    "блок правил оставлен с твоими правками: {path}": "rules block kept with your edits: {path}",
    "блок правил не возвращен: {path}": "rules block not put back: {path}",
    "удален файл, созданный сетапом: {path}": "removed a file the setup created: {path}",
    "изменен вручную: {path}": "changed by hand: {path}",
    "блок правил изменен вручную: {name}": "rules block changed by hand: {name}",
    "не читается: {path}": "cannot be read: {path}",
    "правила сетапа убраны из {path}": "the setup's rules removed from {path}",
    "твои правила сохранены: {backup}": "your rules kept: {backup}",
    "Войти сейчас": "Sign in now",
    "Позже": "Later",
    # mcp
    "{path} не разбирается как TOML ({error}): исправь его или убери и запусти setup снова":
        "{path} does not parse as TOML ({error}): fix or remove it and run setup again",
    "{agent}: MCP {names} не удалены: список серверов не прочитан. Следующий запуск повторит":
        "{agent}: MCP {names} not removed: the server list could not be read. The next run tries again",
    "{agent}: MCP {name} не удален: {reason}. Следующий запуск повторит, или удали сам: {command}":
        "{agent}: MCP {name} not removed: {reason}. The next run tries again, or remove it yourself: {command}",
    "{agent}: MCP {name} удален": "{agent}: MCP {name} removed",
    "{agent}: MCP {name} обновлен": "{agent}: MCP {name} updated",
    "{agent}: MCP {name} добавлен": "{agent}: MCP {name} added",
    "У {agent} уже есть свой MCP-сервер {name} ({shown}). Заменить версией сетапа? При удалении сетапа твой вариант "
    "не вернется.":
        "{agent} already has its own MCP server {name} ({shown}). Replace it with the setup's version? Removing the "
        "setup will not bring yours back.",
    "{agent}: MCP {name} оставлен твой": "{agent}: MCP {name} kept as yours",
    # plugins
    "не удалось {what}; сделай это вручную, если нужно": "could not {what}; do it by hand if needed",
    "плагины не поставлены ({error}); повтори mode classic или запусти setup.sh": "the plugins are not installed ({error}); run mode classic again or setup.sh",
    "маркетплейс плагинов {marketplace} подключен": "plugin marketplace {marketplace} connected",
    "маркетплейс плагинов {marketplace} подключен из новой папки: прежней больше нет":
        "plugin marketplace {marketplace} connected from its new folder: the former one is gone",
    "плагины не поставлены: {plugins}. Маркетплейс {marketplace} не подключился; проверь сеть и запусти setup снова":
        "plugins not installed: {plugins}. The marketplace {marketplace} did not connect; check the network and run setup again",
    "плагины не поставлены: {plugins}. Их маркетплейс {marketplace} отключен переменной {variable}":
        "plugins not installed: {plugins}. Their marketplace {marketplace} is turned off by the variable {variable}",
    "удалить плагин {plugin}": "remove plugin {plugin}",
    "убрать маркетплейс {marketplace}": "remove marketplace {marketplace}",
    "плагин {name} уже стоит из другого источника ({source}), оставлен он":
        "plugin {name} is installed from another source already ({source}), that one is kept",
    "установить плагин {plugin}": "install plugin {plugin}",
    "плагин {plugin} установлен": "plugin {plugin} installed",
    "обновить плагин {plugin}": "update the plugin {plugin}",
    "плагин {name} обновлен до {version}": "plugin {name} updated to {version}",
    "плагин {name} остался в версии {installed}, а в этом репозитории {version}: маркетплейс {marketplace} подключен из другой копии":
        "plugin {name} stayed at version {installed} while this repository has {version}: the {marketplace} marketplace is added from another copy",
    "плагин {plugin} удален": "plugin {plugin} removed",
    "плагин {plugin} выключен: он показывает план в своей панели вместо формы утверждения Claude Code. "
    "В уже открытых окнах он работает до /reload-plugins или перезапуска":
        "plugin {plugin} turned off: it shows the plan in a pane of its own instead of Claude Code's approval form. "
        "In windows already open it works until /reload-plugins or a restart",
    # prompter
    " (по умолчанию)": " (default)",
    "Номер варианта [Enter — по умолчанию]: ": "Option number [Enter for the default]: ",
    "Нужен номер из списка.\n": "A number from the list is needed.\n",
    "Номера через пробел, 0 — ничего [Enter — отмеченные]: ": "Numbers separated by spaces, 0 for none [Enter for the marked ones]: ",
    "Нужны номера из списка.\n": "Numbers from the list are needed.\n",
    "Ответ обязателен.\n": "An answer is required.\n",
    "Да": "Yes",
    "Нет": "No",
    # report
    "добавит": "will add",
    "обновит": "will update",
    "уберет": "will remove",
    "вернет": "will restore",
    "оставит как есть": "will leave as is",
    "программа": "program",
    "программы": "programs",
    "программ": "programs",
    "файл": "file",
    "файла": "files",
    "файлов": "files",
    "плагин": "plugin",
    "плагина": "plugins",
    "плагинов": "plugins",
    "План (--dry-run, ничего не изменено):": "Plan (--dry-run, nothing changed):",
    "✖ Сетап {how} на шаге «{title}»: сделанное сохранено, повторный запуск продолжит":
        "✖ The setup {how} at the step \"{title}\": what was done is kept, the next run continues",
    "⚠ Сетап установлен частично: {passed} из {total} шагов; не удалось: {failed}":
        "⚠ The setup is installed in part: {passed} of {total} steps; failed: {failed}",
    "✔ Сетап установлен: {passed} из {total} шагов": "✔ The setup is installed: {passed} of {total} steps",
    "Изменено: ": "Changed: ",
    "\nОсновная часть готова: {passed} из {total} шагов. {changed}\nДальше — входы в аккаунты; полный итог — после них.":
        "\nThe main part is done: {passed} of {total} steps. {changed}\nNext come the sign-ins; the full report "
        "follows them.",
    "Лог: {log_path}": "Log: {log_path}",
    "прерван": "was interrupted",
    "остановлен": "stopped",
    ", пропущено: {skipped}": ", skipped: {skipped}",
    "Изменится: ": "Will change: ",
    "ничего, все уже было настроено": "nothing, everything was set up already",
    "Сделай вручную:": "Do by hand:",
    "Команды, которые выполнит сетап:": "Commands the setup will run:",
    "ничего, все уже настроено": "nothing, everything is set up already",
    " (список — в логе)": " (the list is in the log)",
    "не запускался": "did not run",
    # runner
    "(вывод скрыт)": "(output hidden)",
    "{shown} завершилась с кодом {returncode}: {tail}": "{shown} exited with code {returncode}: {tail}",
    "код {returncode}: {tail}": "code {returncode}: {tail}",
    "код {returncode}": "code {returncode}",
    "не ответила за {timeout} с, остановлена": "did not answer within {timeout} s, stopped",
    "  еще идет: {command}, {elapsed} с": "  still running: {command}, {elapsed} s",
    # statem
    "StateM нужен только режиму classic: проверь сеть и запусти setup снова или сними этот шаг":
        "Only the classic mode needs StateM: check the network and run setup again, or untick this step",
    "в пути из {variable} есть знак, который меняет команды хуков ({signs}): «{value}»; выбери другую папку":
        "the path in {variable} has a character that changes the hooks' commands ({signs}): \"{value}\"; choose another folder",
    "Ревью кода": "Code review",
    "  ревью: только свой вендор": "  review: the same vendor only",
    "  ревью у другого вендора: еще не спрашивали, спросит setup": "  review by the other vendor: not asked yet, setup will ask",
    "Можно ли отдавать код на ревью другому вендору? Написанное в Claude Code тогда проверяет Codex (OpenAI), "
    "написанное в Codex — Claude (Anthropic): так находится больше ошибок, но дифф и файлы вокруг него уходят к нему.":
        "May your code go to another vendor for a review? What is written in Claude Code is then reviewed by Codex (OpenAI), "
        "what is written in Codex by Claude (Anthropic): that finds more mistakes, but the diff and the files around it go there.",
    "Да (рекомендуется)": "Yes (recommended)",
    "Нет, код проверяет только тот вендор, у которого он написан": "No, only the vendor the code was written with reviews it",
    "Прежний сетап мог зарегистрировать {names} в {folder}: там ничего не удалено, проверь claude mcp list и claude plugin list":
        "The setup before may have registered {names} in {folder}: nothing was removed there, look at claude mcp list and claude plugin list",
    "{agent} сейчас берет настройки из {asked}, а сетап стоит в {installed}":
        "{agent} now takes its settings from {asked}, and the setup is in {installed}",
    "запусти с {variable}={value}": "run it with {variable}={value}",
    "запусти без переменной {variable}": "run it without the variable {variable}",
    "чтобы оставить сетап там, {first}; чтобы перенести его, выполни setup.sh uninstall и поставь заново":
        "to keep the setup there, {first}; to move it, run setup.sh uninstall and install again",
    "в {variable} нужен полный путь к папке, а там «{value}»": "{variable} needs the full path of a folder, and it says “{value}”",
    "в NVM_NODEJS_ORG_MIRROR имя и пароль не поддерживаются: убери их из адреса":
        "a name and password in NVM_NODEJS_ORG_MIRROR are not supported: take them out of the address",
    "режим не переключен: classic работает через StateM, а он не поставлен: {error}":
        "the mode is not switched: classic works through StateM, which could not be installed: {error}",
    "Скилл {name} не скачан, следующий запуск setup повторит: {reason}":
        "The skill {name} was not downloaded, the next run of setup tries again: {reason}",
    "StateM скачан: {source}": "StateM downloaded: {source}",
    "StateM переключен на {commit}": "StateM switched to {commit}",
    "StateM установлен в {statem_venv}": "StateM installed in {statem_venv}",
    # steps
    "проверь сеть и запусти setup снова: сделанное сохранится, сетап продолжит":
        "check the network and run setup again: what is done stays, the setup continues",
    "Остановить сетап (сделанное сохранится, повторный запуск продолжит)":
        "Stop the setup (what is done stays, the next run continues)",
    "Шаг «{title}» не удался: {reason}\nЧто делать?": "The step \"{title}\" failed: {reason}\nWhat to do?",
    "не удался, пропущен: {reason}": "failed, skipped: {reason}",
    "Повторить": "Retry",
    "Пропустить этот шаг (он необязательный)": "Skip this step (it is optional)",
    "пропущен тобой": "skipped by you",
    "прерван (Ctrl+C)": "interrupted (Ctrl+C)",
    # toolchain
    "Node.js {major}.{minor} все еще первый на PATH (другой источник, например nvm): переключи его на {shown}+, иначе "
    "MCP-серверы через npx не запустятся":
        "Node.js {major}.{minor} is still first on PATH (another source, nvm for example): switch it to {shown}+, "
        "or MCP servers run through npx will not start",
    "Node.js {major}.{minor} на PATH старше {shown} и поставлен не системным установщиком (nvm или вручную): обнови его "
    "сам (например, nvm install 22), иначе MCP-серверы через npx не запустятся":
        "Node.js {major}.{minor} on PATH is older than {shown} and was not installed by the system installer (nvm or by "
        "hand): update it yourself (nvm install 22, for example), or MCP servers run through npx will not start",
    "Ставлю {tool}…": "Installing {tool}…",
    "нет сборки Claude Code для {machine}": "no Claude Code build for {machine}",
    "Ставлю Node.js {shown}+…": "Installing Node.js {shown}+…",
    "Node.js {major} устарел, обновляю…": "Node.js {major} is outdated, updating…",
    "Node.js установлен, но не найден в PATH; открой новый терминал и запусти setup еще раз":
        "Node.js is installed but not found on PATH; open a new terminal and run setup again",
    "{tool} установлен, но не найден в PATH; открой новый терминал и запусти setup еще раз":
        "{tool} is installed but not found on PATH; open a new terminal and run setup again",
    "Для установки программ на macOS нужен Homebrew. Поставить его сейчас (спросит пароль)?":
        "Installing programs on macOS needs Homebrew. Install it now (it asks for your password)?",
    "без Homebrew не поставить недостающие программы": "without Homebrew the missing programs cannot be installed",
    "нужен winget (App Installer из Microsoft Store), чтобы поставить недостающие программы":
        "winget (App Installer from the Microsoft Store) is needed to install the missing programs",
    "нет сборки github-mcp-server для {machine}": "no github-mcp-server build for {machine}",
    "релиз {github_mcp_repo} не дал {asset} и контрольные суммы; файл не установлен":
        "the {github_mcp_repo} release did not give {asset} and its checksums; the file is not installed",
    "контрольная сумма {asset} не совпала с опубликованной; файл не установлен":
        "the checksum of {asset} did not match the published one; the file is not installed",
    "вход в {agent} не выполнен: {error}": "sign-in to {agent} failed: {error}",
    "в пакете Claude из npm-реестра нет {name}": "the Claude package from the npm registry has no {name}",
    "нет сборки Node.js для {machine}": "there is no Node.js build for {machine}",
    "контрольная сумма Node.js не совпала с опубликованной; Node.js не установлен":
        "the checksum of Node.js does not match the published one; Node.js is not installed",
    "Node.js {major}.{minor} старше {shown}, а обновить его не удалось, MCP-серверы через npx не запустятся: {error}":
        "Node.js {major}.{minor} is older than {shown} and could not be upgraded, MCP servers through npx will not start: {error}",
    "Node.js не установлен: {error}": "Node.js is not installed: {error}",
    "Песочница для команд агентов не работает, не поставлены {tools}: {error}":
        "The agents' command sandbox does not work, {tools} not installed: {error}",
    "Песочница для команд агентов не запускается, система запрещает bubblewrap: {error}. Что сделать: {help}":
        "The agents' command sandbox does not start, the system forbids bubblewrap: {error}. What to do: {help}",
    "нужны права администратора, а sudo нет. Попроси администратора выполнить: {command} - и запусти setup еще раз":
        "administrator rights are needed and there is no sudo. Ask the administrator to run: {command} - and run setup again",
    "{tool} нет в этом дистрибутиве, подключаю репозиторий самой программы…":
        "This distribution has no {tool}, adding the program's own repository…",
    "эту папку выбирал не сетап": "the setup did not choose this folder",
    "Команды в новом терминале": "Commands in a new terminal",
    "не удалось спросить оболочку {shell}, профиль не тронут": "could not ask the shell {shell}, its profile is untouched",
    "новый терминал находит все": "a new terminal finds everything",
    "профиль не тронут": "the profile is untouched",
    "реестр не тронут": "the registry is untouched",
    "блок ml-setup из этого файла удален, сетап его не возвращает":
        "the ml-setup block was deleted from this file, the setup does not put it back",
    "блок ml-setup в этом файле есть, но не действует": "the ml-setup block is in this file but has no effect",
    "PATH для новых терминалов: {path}": "PATH for new terminals: {path}",
    "блок PATH убран из {path}": "PATH block removed from {path}",
    "Блок ml-setup не убран из {path}: {error}. Удали его сам": "The ml-setup block was not removed from {path}: {error}. Delete it yourself",
    "Новый терминал не найдет {programs} ({path}: {reason}). Добавь в профиль оболочки сам: {line}":
        "A new terminal will not find {programs} ({path}: {reason}). Add to the shell profile yourself: {line}",
    "Новый терминал не найдет программы из {folders}. Добавь папку в PATH командой PowerShell: {line}":
        "A new terminal will not find the programs in {folders}. Add the folder to PATH with this PowerShell command: {line}",
    "Официальный установщик Claude не сработал, ставлю Claude из npm-реестра…":
        "The official Claude installer did not work, installing Claude from the npm registry…",
    "Официальный установщик Codex не сработал, ставлю Codex через {manager}…":
        "The official Codex installer did not work, installing Codex with {manager}…",
    "не умею ставить {tool} на этом Linux: нет ни одного из {managers}. Поставь его сам и запусти setup еще раз":
        "cannot install {tool} on this Linux: it has none of {managers}. Install it yourself and run setup again",
    "в {asset} нет {name}": "{asset} has no {name}",
    "Claude не установлен: официальный установщик ({official}) и npm-реестр ({error}) недоступны":
        "Claude not installed: neither the official installer ({official}) nor the npm registry ({error}) is available",
    # wizard
    "подписка Claude Pro/Max/Team или API-ключ": "a Claude Pro/Max/Team subscription or an API key",
    "подписка ChatGPT или API-ключ": "a ChatGPT subscription or an API key",
    "Плагины Claude Code (bg-watch, task-pane, LSP)": "Claude Code plugins (bg-watch, task-pane, LSP)",
    "Входы в аккаунты (в конце сетапа, через браузер)": "Sign-ins to the accounts (at the end of the setup, in a browser)",
    "Установка GitHub CLI (без нее GitHub MCP не подключится)": "GitHub CLI installation (GitHub MCP needs it)",
    "Агенты (Claude Code / Codex)": "Agents (Claude Code / Codex)",
    "Имя, почты, обращение": "Name, emails, form of address",
    "Режим подтверждений": "Confirmation mode",
    "Необязательные шаги (плагины, StateM, входы, GitHub CLI)": "Optional steps (plugins, StateM, sign-ins, GitHub CLI)",
    "StateM (нужен режиму classic; без него переключение на classic его поставит)":
        "StateM (the classic mode needs it; without it a switch to classic installs it)",
    "Дополнительные слои": "Extra layers",
    "Что поменять? (ничего — просто обновить сетап)": "What to change? (nothing: just update the setup)",
    "Какие необязательные шаги выполнить? Снятые будут пропущены, поменять можно при следующем запуске.":
        "Which optional steps to run? Unticked ones are skipped; you can change this on the next run.",
    "Имя для git и правил (как в коммитах)": "Name for git and the rules (as in your commits)",
    "Почта для личных проектов": "Email for personal projects",
    "Рабочая почта для рабочих проектов (пусто — нет)": "Work email for work projects (empty: none)",
    "Как агенту обращаться к тебе по-русски?": "How should the agent address you in Russian?",
    "Какие MCP-серверы подключить агентам?": "Which MCP servers to connect to the agents?",
    "context7: свежая документация библиотек; запросы уходят на mcp.context7.com":
        "context7: current documentation of libraries; the queries go to mcp.context7.com",
    "playwright: управление браузером; скачивается из npm, а если нет Chrome, Edge или другого Chromium, то вместе с ним":
        "playwright: drives a browser; downloaded from npm, together with Chromium when there is no Chrome, Edge or another Chromium",
    "Браузера на основе Chromium нет, скачиваю его для playwright…":
        "No browser built on Chromium here, downloading one for playwright…",
    "скачан Chromium для playwright": "Chromium downloaded for playwright",
    "Браузер для playwright не готов, страницы не откроются: {error}. Поставь Chrome и запусти setup снова, "
    "или сними playwright в разделе «MCP-серверы»":
        "The browser for playwright is not ready, no page will open: {error}. Install Chrome and run setup again, "
        "or untick playwright in the section \"MCP servers\"",
    "  без MCP-серверов: {servers}": "  without the MCP servers: {servers}",
    "Подключить GitHub MCP? Ему нужен вход в GitHub CLI (gh): сетап предложит войти в конце.":
        "Connect GitHub MCP? It needs a GitHub CLI (gh) sign-in: the setup offers it at the end.",
    "Текущий сетап:": "Current setup:",
    "  язык: {language}": "  language: {language}",
    "  агенты: {agents}": "  agents: {agents}",
    "  режим подтверждений: {mode}": "  confirmation mode: {mode}",
    "  режим Claude Code: {mode}": "  Claude Code mode: {mode}",
    "  слои: {layers}": "  layers: {layers}",
    "  пропускаются: {steps}": "  skipped: {steps}",
    "Как подтверждать действия агента? auto — классификатор сам пропускает безопасное и спрашивает о рискованном.":
        "How to confirm the agent's actions? auto: a classifier lets safe actions through and asks about risky ones.",
    "Какие подключенные слои оставить?": "Which connected layers to keep?",
    "{title}: {login}; нужна {needs}": "{title}: {login}; needs {needs}",
    "Какие агенты нужны? Выбранных сетап настроит, а недостающих сначала поставит.":
        "Which agents do you need? The setup configures the chosen ones and installs a missing one first.",
    "не установлен, сетап поставит": "not installed, the setup installs it",
    "  не подключен: {agents} (добавить: раздел «{section}»)": "  not set up: {agents} (to add: the section \"{section}\")",
    "Нужен хотя бы один агент.": "At least one agent is needed.",
    "  имя: {name}, почта: {email}": "  name: {name}, email: {email}",
    "В мужском роде («ты сделал»)": "Masculine (\"ты сделал\")",
    "В женском роде («ты сделала»)": "Feminine (\"ты сделала\")",
    "Не указывать": "Do not specify",
    "Подключить, войти в GitHub в конце сетапа": "Connect it, sign in to GitHub at the end of the setup",
    "Без GitHub MCP": "Without GitHub MCP",
    ", рабочая: {email}": ", work: {email}",
    "auto (рекомендуется)": "auto (recommended)",
    "Спрашивать подтверждение как обычно": "Ask for confirmation as usual",
    "подключается": "connected",
    "не подключается": "not connected",
    "только ядро": "the core only",
    "ничего": "nothing",
    # skills
    "Редкие скиллы": "Rarely used skills",
    "свернуто до имени: {collapsed}, возвращено описание: {restored}":
        "collapsed to the name: {collapsed}, description given back: {restored}",
    "без изменений ({count} свернуто)": "no changes ({count} collapsed)",
    "счетчики вызовов Claude Code не читаются, скиллы не тронуты":
        "Claude Code's call counters cannot be read, the skills are left as they are",
    "  скиллы без вызовов 30 дней: {state}": "  skills not called for 30 days: {state}",
    "только имя": "name only",
    "с описанием": "with the description",
    "Показывать Claude только имя скиллов, которые не вызывались 30 дней? Описание каждого скилла иначе занимает место "
    "в каждом запросе; по имени Claude вызовет скилл, когда он понадобится, и после этого сетап вернет ему описание.":
        "Show Claude only the name of skills not called for 30 days? Otherwise every skill's description takes room in "
        "every request; by its name Claude calls a skill when it needs it, and after that the setup gives the "
        "description back.",
    "Да, только имя (рекомендуется)": "Yes, the name only (recommended)",
    "Нет, все скиллы с описанием": "No, every skill with its description",
    "не ответил за {timeout} с": "no answer in {timeout} s",
    "Проверка готовности": "Readiness check",
    "Проверка готовности прервана. Повтори ее, когда удобно: {command}":
        "The readiness check was interrupted. Repeat it at any time: {command}",
    "после установки: пробный прогон проверять не может": "after the install: a dry run has nothing to check",
    "осталось: {left}": "left: {left}",
    "все работает": "everything works",
    "запусти setup": "run setup",
    "✔ Готово к работе": "✔ Ready to work",
    "⚠ Осталось: {left}": "⚠ Left: {left}",
    "Новый терминал": "New terminal",
    "Хуки": "Hooks",
    "Песочница": "Sandbox",
    "Установка": "Install",
    "завершена": "finished",
    "  еще проверяю: {titles}": "  still checking: {titles}",
    "установка не дошла до конца": "the install did not reach its end",
    "Пакет сетапа новее установленного: {fix}": "The setup's package is newer than the installed one: {fix}",
    "переключение режима {agent} не завершено": "the mode switch of {agent} is not finished",
    "нет {tool}": "no {tool}",
    "{tool} не запускается": "{tool} does not start",
    "Node.js {version} старше {shown}": "Node.js {version} is older than {shown}",
    "обнови Node.js до {shown} или новее (nvm install 22) и запусти setup":
        "update Node.js to {shown} or newer (nvm install 22) and run setup",
    "удали или переустанови {path} и запусти setup": "remove or reinstall {path} and run setup",
    "Python для хуков не запускается": "the hooks' Python does not start",
    "удали {path} и запусти setup": "remove {path} and run setup",
    "новый терминал не находит {programs}": "a new terminal does not find {programs}",
    "добавь в профиль оболочки: {line}": "add to the shell profile: {line}",
    "выполни в PowerShell: {line}": "run in PowerShell: {line}",
    "вход в {title}": "the sign-in to {title}",
    "пропущены тобой": "skipped by you",
    "пропал": "gone",
    "хук {script} ({events}): {reason}": "the hook {script} ({events}): {reason}",
    "на месте {count}, запущено {tried}": "{count} in place, {tried} started",
    "список MCP у {agent} не читается": "the MCP list of {agent} cannot be read",
    "MCP {name} не подключен к {agent}": "MCP {name} is not connected to {agent}",
    "проверь сеть и повтори проверку; не поможет — запусти setup":
        "check the network and repeat the check; if that does not help, run setup",
    "проверь сеть и повтори проверку; не поможет — поставь Chrome или Chromium и запусти setup":
        "check the network and repeat the check; if that does not help, install Chrome or Chromium and run setup",
    "браузер не запускается, в системе нет библиотеки {library}": "the browser does not start, the system has no library {library}",
    "браузер не запускается, система не дает работать его песочнице": "the browser does not start, the system does not let its sandbox work",
    " или сними {name} в разделе «MCP-серверы»": " or untick {name} in the section \"MCP servers\"",
    "MCP {name} выключен в {agent}": "MCP {name} is turned off in {agent}",
    "в {path} уже есть [mcp_servers.{name}] с другими настройками, а codex mcp list его не показал: проверь codex mcp list и запусти setup снова":
        "{path} already has [mcp_servers.{name}] with other settings, and codex mcp list did not name it: look at codex mcp list and run setup again",
    "MCP {name}: не задана переменная {variable} с токеном": "MCP {name}: the variable {variable} with its token is not set",
    "задай {variable} там, откуда запускаешь агента, и повтори проверку":
        "set {variable} where you start the agent from and repeat the check",
    "включи его в {agent}: {name}": "turn it on in {agent}: {name}",
    "ответ не по протоколу MCP": "the answer is not one of the MCP protocol",
    "список плагинов Claude не читается": "the list of Claude plugins cannot be read",
    "нет плагина {plugin}": "no plugin {plugin}",
    "плагин {plugin}: {reason}": "the plugin {plugin}: {reason}",
    "плагин {plugin} выключен": "the plugin {plugin} is off",
    "нет {tools}; это не мешает": "no {tools}, which blocks nothing",
    "не работает, это не мешает": "does not work, which blocks nothing",
    "запускается": "starts",
}
