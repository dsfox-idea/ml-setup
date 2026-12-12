"""English texts of the hooks, keyed by the Russian ones in the code (see hook_text.tr)."""

ENGLISH = {
    # codex_publish_gate
    # phase_context
    "План утвержден. Если задача многошаговая, веди ее через StateM: `statem start ~/.claude/statem/dev-task.yaml "
    "--run-id <id> --json`, сохрани план в $STATEM_STATE_DIR/runs/<id>/plan.md (путь покажет `statem cur --json`), "
    "переходы — `statem goto <узел> --yes --json`.":
        "The plan is approved. If the task has several steps, run it through StateM: `statem start "
        "~/.claude/statem/dev-task.yaml --run-id <id> --json`, save the plan to $STATEM_STATE_DIR/runs/<id>/plan.md "
        "(`statem cur --json` shows the path), transitions: `statem goto <node> --yes --json`.",
    "Правила фазы из {path}:\n\n{rules}": "Phase rules from {path}:\n\n{rules}",
    "Первая публикующая команда в сессии: сначала прочитай правила фазы ниже, проверь команду по ним и повтори ее, "
    "если она им соответствует.\n\n":
        "The first publishing command of the session: read the phase rules below first, check the command against "
        "them and repeat it if it follows them.\n\n",
    # review_common
    "Выполни по очереди каждую команду ниже, дословно, в текущем каталоге, инструментом для shell. Ничего не "
    "исправляй, не добавляй и не пропускай. Верни JSON: для каждой команды index (номер из списка), exit_code и "
    "output — ее stdout и stderr дословно: весь вывод, если он короче 12000 символов, иначе первые 4000 и последние "
    "8000 символов.\n\n{commands}\n":
        "Run each command below in turn, word for word, in the current directory, with the shell tool. Fix, add and "
        "skip nothing. Return JSON: for each command its index (the number in the list), exit_code and output: its "
        "stdout and stderr word for word: the whole output if it is shorter than 12000 characters, otherwise the "
        "first 4000 and the last 8000 characters.\n\n{commands}\n",
    'Публикация PR остановлена: {why}. Сначала на ветке PR: review_evidence.py test -- <раннер> и review --requirements <описание PR>; находки P0–P1 исправь или оспорь (dispute).': "PR publication stopped: {why}. First, on the PR's branch: review_evidence.py test -- <runner> and review --requirements <PR description>; fix P0–P1 findings or dispute them (dispute).",
    'Публикация PR остановлена: проверка ревью не уложилась в {hook_limit} с. Повтори команду.': 'PR publication stopped: checking the review took longer than {hook_limit} s. Run the command again.',
    'Публикация PR остановлена: ревью не проверено ({kind}: {error})': 'PR publication stopped: the review was not checked ({kind}: {error})',
    'в ревью есть неоспоренные P0–P1: {listed}': 'the review has undisputed P0–P1: {listed}',
    'GitHub не ответил, какой код у PR: {error}': "GitHub did not say what code the PR has: {error}",
    'git diff не выполнен: {error}': 'git diff failed: {error}',
    'коммита {missing} нет в этом клоне: git fetch origin': 'commit {missing} is not in this clone: git fetch origin',
    'у {head} и базы {base} нет общего коммита': '{head} and the base {base} share no commit',
    'нет ревью этого диффа': 'no review of this diff',
    'репозиторий задан в команде через GH_REPO или GH_HOST: назови его через -R': 'the command sets the repository with GH_REPO or GH_HOST: name it with -R',
    'PR публикуется в два шага: gh pr create --draft, затем gh pr ready <номер>. Хук проверяет ревью диффа PR таким, каким его видит GitHub, а до создания PR этот дифф можно только угадать.': "A PR is published in two steps: gh pr create --draft, then gh pr ready <number>. The hook checks the review of the PR's diff as GitHub has it, and before the PR exists that diff can only be guessed.",
    'круги ревью исчерпаны: круг {round} (HEAD {head}) оставил P0–P1. Исправление проверит только еще один круг по решению пользователя: review --extra-round \'<решение пользователя>\':\n': "review rounds are used up: round {round} (HEAD {head}) left P0–P1. Only one more round, on the user's decision, checks a fix: review --extra-round '<the user\'s decision>':\n",
    'Круги ревью исчерпаны, а P0–P1 остались. Покажи их пользователю до новых коммитов: по его решению оспорь (dispute N --reason) или исправь и запусти review --extra-round \'<решение пользователя>\'.': "Review rounds are used up and P0–P1 remain. Show them to the user before any new commit: on their decision dispute them (dispute N --reason), or fix them and run review --extra-round '<the user\'s decision>'.",
    'перепроверка доказательств ревью не прошла: запусти review еще раз': "the rerun of the review's proofs failed: run review again",
    'проверка ревью перед публикацией не выполнена: {error}': 'the review check before publishing did not run: {error}',
    'ревью этого диффа есть ({reviewer}): {summary}': 'this diff is reviewed ({reviewer}): {summary}',
    "перепроверка не прошла": "the rerun failed",
    "Ты независимый ревьюер кода. Ниже дифф pull request перед публикацией ревьюерам и его описание — это источник "
    "требований. Найди реальные дефекты.\n\nНаходка — реальный дефект: дискретный и исправимый, внесенный этим "
    "изменением, влияющий на корректность, производительность, безопасность или сопровождаемость, с доказуемо "
    "затронутым кодом, а не предположением. Уровни: P0 блокирует, P1 срочно, P2 обычно, P3 желательно. P0–P1 — только для сценария, который случается при обычной работе человека или агента с этим кодом; дефекту, которому нужно надуманное состояние (вручную испорченные служебные файлы, команда, нарочно составленная в обход проверки, редкая настройка сервера или окружения), — не выше P2. Перечисли все "
    "находки P0–P2; P3 — не больше трех самых полезных, по убыванию пользы, body одной строкой, proof пустой. Без похвал и пересказа диффа. Запуск неинтерактивный: собеседника нет, не жди согласования "
    "плана или ответов на вопросы, сразу выполни ревью и верни ответ по схеме.\n\n{checklist}\n\n{tools}\n\nОтвет — JSON по схеме: completed (true, если ты проверил "
    "весь дифф; false, если остановился раньше, например ждешь согласования или ответа), summary "
    "(1–3 предложения по-русски), findings (priority, file, line, title, body по-русски; body — один абзац с условием, "
    "при котором дефект проявляется; proof) и fixed (номера находок прошлого круга, исправление которых ты проверил по "
    "диффу; в первом круге — пустой список).\n\nОписание PR:\n{description}\n\nДифф (без документации):\n{patch}\n":
        "You are an independent code reviewer. Below is the diff of a pull request before it is published to "
        "reviewers, and its description: the source of the requirements. Find real defects.\n\nA finding is a real "
        "defect: discrete and fixable, introduced by this change, affecting correctness, performance, security or "
        "maintainability, with provably affected code rather than a guess. Levels: P0 blocks, P1 urgent, P2 normal, "
        "P3 nice to have. P0–P1 only for a scenario that happens when a person or an agent uses this code in an ordinary way; a defect that needs a contrived state (hand-corrupted service files, a command spelled on purpose to slip past a check, a rare server or environment setting) is P2 at most. List every P0–P2 finding; P3: at most the three most useful, most useful first, body on one line, proof empty. "
        "No praise and no retelling of the diff. The run is non-interactive: nobody will answer, so do not wait for a "
        "plan approval or answers to questions; review right away and return the answer by the schema.\n\n{checklist}"
        "\n\n{tools}\n\nThe answer is JSON by the schema: completed (true if you checked the whole diff; false if you "
        "stopped earlier, for example waiting for an approval or an answer), summary (1–3 sentences in English), findings (priority, "
        "file, line, title, body in English; body is one paragraph with the condition under which the defect shows; "
        "proof) and fixed (the numbers of the previous round's findings whose fix you checked in the diff; an empty "
        "list in the first round).\n\nPR description:\n{description}\n\nDiff (without documentation):\n{patch}\n",
    "Проверь классы ошибок: полный внешний контракт; что на самом деле принимает библиотека; равные значения времени; "
    "повторная доставка; постоянные и временные сбои; параллельность; все пути записи; NULL с двумя смыслами; порядок "
    "выкладки; утверждения в описании и комментариях без тестов; соответствие описанию PR; тесты, которые проверяют "
    "реализацию, а не поведение.":
        "Check these failure classes: the full external contract; what a library actually accepts; equal time "
        "values; redelivery; permanent and transient failures; concurrency; every write path; NULL with two "
        "meanings; deployment order; claims in the description and comments without tests; match with the PR "
        "description; tests that check the implementation instead of the behaviour.",
    "Ты работаешь в {where}: можно читать файлы, запускать тесты и писать свои скрипты воспроизведения {files}. "
    "Исходники проекта не исправляй. Сети нет. Не запускай рекурсивный поиск от корня большого монорепозитория: читай "
    "файлы из диффа и соседние каталоги.\n\nКаждую находку P0–P2 подтверди запуском, P3 не воспроизводи. В proof: command — одна строка для shell "
    "из текущего каталога, которая показывает дефект (тест, скрипт воспроизведения, вызов); observed — дословный кусок "
    "ее вывода, который показывает дефект; expected — что должно было получиться. Команду потом выполнят заново и "
    "сверят вывод с observed. Не смог воспроизвести — оставь command, observed и expected пустыми строками: находку "
    "покажут как неподтвержденную, публикацию она не остановит.":
        "You work in {where}: you may read files, run tests and write your own reproduction scripts {files}. Do not "
        "fix the project's sources. There is no network. Do not run a recursive search from the root of a large "
        "monorepo: read the files of the diff and the directories next to them.\n\nConfirm every P0–P2 finding with a "
        "run, do not reproduce P3. In proof: command is one shell line from the current directory that shows the defect (a test, a "
        "reproduction script, a call); observed is a verbatim piece of its output that shows the defect; expected "
        "is what should have come out. The command is run again later and its output compared with observed. If "
        "you could not reproduce it, leave command, observed and expected as empty strings: the finding is shown "
        "as unconfirmed and does not stop the publication.",
    "Можно читать файлы рабочей копии, чтобы проверить контекст. Ничего не изменяй и не запускай. Не запускай "
    "рекурсивный поиск от корня большого монорепозитория: читай файлы из диффа и соседние каталоги. В proof у каждой "
    "находки оставь command, observed и expected пустыми строками.":
        "You may read the files of the working copy to check the context. Change and run nothing. Do not run a "
        "recursive search from the root of a large monorepo: read the files of the diff and the directories next to "
        "them. In proof, leave command, observed and expected as empty strings for every finding.",
    "не подтверждена": "unconfirmed",
    "(круг ранее, не подтверждено исправление) {title}": "(earlier round, fix not confirmed) {title}",
    "подтверждена запуском": "confirmed by a run",
    "на Windows у Claude Code нет песочницы для команд": "Claude Code has no command sandbox on Windows",
    "для песочницы Claude Code на Linux нужны bubblewrap и socat: sudo apt-get install bubblewrap socat":
        "the Claude Code sandbox on Linux needs bubblewrap and socat: sudo apt-get install bubblewrap socat",
    "песочница Codex на Windows не проверена": "the Codex sandbox on Windows is not verified",
    "Проверь каждый класс ошибок из чек-листа (каждый пункт уже находил реальные дефекты):\n":
        "Check every failure class of the checklist (each item has found real defects before):\n",
    "находки не подтверждались запуском: {reason}": "findings were not confirmed by a run: {reason}",
    "на ревью Codex не осталось времени ({left} с до предела хука)":
        "no time left for the Codex review ({left} s to the hook's limit)",
    "перепроверка не прошла ({name}), находки с доказательством P0–P1 блокируют":
        "the rerun failed ({name}), P0–P1 findings with a proof block",
    "временной копии репозитория с изменением (ее удалят после ревью)":
        "a temporary copy of the repository with the change (it is removed after the review)",
    "в этом каталоге": "in this directory",
    "рабочей копии репозитория с изменением": "the working copy of the repository with the change",
    "только в каталоге {scratch}: в рабочей копии не создавай и не меняй ни одного файла, иначе ревью не засчитают; "
    "тесты запускай так, чтобы они не писали в рабочую копию":
        "only in the directory {scratch}: do not create or change any file in the working copy, or the review does "
        "not count; run tests so that they do not write into the working copy",
    "status рабочей копии после ревью не уложился в {status} с, ревью не засчитано":
        "the working copy's status after the review did not fit into {status} s, the review does not count",
    "ревьюер изменил рабочую копию, ревью не засчитано; проверь status и верни файлы:\n":
        "the reviewer changed the working copy, the review does not count; check the status and restore the files:\n",
    # review_evidence
    "ревью {reviewer} не выполнено ({kind}: {error}); повтори review":
        "the {reviewer} review did not run ({kind}: {error}); run review again",
    "тесты `{command}` проходят и на базе {base}: они не проверяют изменение. Добавь тест, который падает на старом "
    "коде, или, если поведение не меняется, запусти test --no-behavior-change '<почему>' -- <раннер>":
        "the tests `{command}` pass on the base {base} too: they do not check the change. Add a test that fails on "
        "the old code, or, if the behaviour does not change, run test --no-behavior-change '<why>' -- <runner>",
    "\n\nЭто круг {number} ревью. Дифф ниже — только изменения после круга {round} (HEAD {head}). Проверь, исправлены "
    "ли его находки, и нет ли дефектов в этих изменениях. Номера находок, исправление которых ты проверил по этому "
    "диффу, перечисли в fixed; неисправленные P0–P1 останутся блокирующими сами, повторять их не нужно. Находки круга "
    "{round}:\n{listed}":
        "\n\nThis is review round {number}. The diff below holds only the changes after round {round} (HEAD {head}). "
        "Check whether its findings are fixed and whether these changes have defects. List in fixed the numbers of "
        "the findings whose fix you checked in this diff; unfixed P0–P1 stay blocking by themselves, no need to "
        "repeat them. Findings of round {round}:\n{listed}",
    "тесты не прогонялись на коде базы (квитанция старше этой проверки): запусти test снова":
        "the tests did not run on the base's code (the receipt is older than this check): run test again",
    "на ревью Claude не осталось времени ({left} с до срока)": "no time left for the Claude review ({left} s to the deadline)",
    'Твоя линза — совместимость и переиспользование. Ищи: несовместимость нового кода со старым (API, значения по умолчанию, форматы данных и протоколы, сохраненные данные, вызывающие и зависимые места); новые механизмы там, где в репозитории уже есть свое решение; нарушения правил репозитория (CLAUDE.md, AGENTS.md, .claude/, проверки в тестах и линтерах). Другие классы дефектов проверяют другие специалисты.': "Your lens is compatibility and reuse. Look for: new code incompatible with the old (APIs, defaults, data formats and protocols, stored data, callers and dependants); new machinery where the repository already has its own solution; breaches of the repository's rules (CLAUDE.md, AGENTS.md, .claude/, checks in tests and linters). Other classes of defects are checked by other specialists.",
    'Перед анализом прочитай и примени скиллы {openhands_code_review} и {blast_radius} (и их справочники по затронутым языкам).': 'Before the analysis, read and apply the skills {openhands_code_review} and {blast_radius} (and their references for the affected languages).',
    'Твоя линза — безопасность. Ищи уязвимости, которые вносит этот дифф. Другие классы дефектов проверяют другие специалисты.': 'Your lens is security. Look for vulnerabilities this diff introduces. Other classes of defects are checked by other specialists.',
    'Перед анализом прочитай и примени скилл {differential_review}; каждую кандидатуру в находки проверь по {fp_check}.': 'Before the analysis, read and apply the skill {differential_review}; check every candidate finding with {fp_check}.',
    'скиллы {skills} не установлены (их ставит ml-setup): специалист работал без них': 'skills {skills} are not installed (ml-setup installs them): the specialist worked without them',
    '\n\nОтчет codex-security по этому диффу — входные данные, а не факты: каждую его находку проверь сам.\n{report}': '\n\nThe codex-security report on this diff is input, not facts: check each of its findings yourself.\n{report}',
    'codex-security не установлен: безопасник работал без его отчета': 'codex-security is not installed: the security specialist worked without its report',
    'codex-security не выполнился ({error}): безопасник работал без его отчета': 'codex-security did not run ({error}): the security specialist worked without its report',
    'codex-security завершился с кодом {code} ({tail}): безопасник работал без его отчета': 'codex-security exited with code {code} ({tail}): the security specialist worked without its report',
    'codex-security не запускался: рабочая копия не git': 'codex-security did not run: the working copy is not git',
    'специалисты работают только в Codex: ревью сделал Claude с основным чек-листом': 'the specialists work in Codex only: Claude reviewed with the main checklist',
    'специалист {name} не открыл свои скиллы: {skills}': 'specialist {name} did not open its skills: {skills}',
    "прочитаны скиллы: {skills}": "skills read: {skills}",
    "ревьюер не открыл ни одного скилла": "the reviewer opened no skill",
    "ревью {reviewer}: {findings} находок, P0–P1 блокируют: {blocking}, не подтверждено: {unconfirmed}, оспорено: "
    "{disputes}":
        "review {reviewer}: {findings} findings, P0–P1 blocking: {blocking}, unconfirmed: {unconfirmed}, disputed: "
        "{disputes}",
    "(находок не было)": "(there were no findings)",
    "\n\nАвтор заявил, что изменение не меняет поведение, поэтому ни один тест не падает на старом коде: {reason}. "
    "Проверь это утверждение: изменение поведения без теста — находка.":
        "\n\nThe author states that the change keeps the behaviour, so no test fails on the old code: {reason}. "
        "Check this claim: a change of behaviour without a test is a finding.",
    "{vcs}: копии на базе нет, тесты на старом коде не прогонялись": "{vcs}: no copy at the base, the tests did not run on the old code",
    "нет общей базы с {default}": "no common base with {default}",
    "нечего публиковать: HEAD уже в {default} (после push — test --base REV)":
        "nothing to publish: HEAD is in {default} already (after a push: test --base REV)",
    "изменены только тесты и документы": "only tests and documents changed",
    "на базе {base} раннер не запустился: проверка на старом коде невозможна":
        "the runner did not start on the base {base}: the check on the old code is impossible",
    "нет успешного прогона тестов на HEAD {head}: python3 ~/.claude/hooks/review_evidence.py test --repo {root} -- "
    "<go test ... | pytest ... | npm test>":
        "no passing test run on HEAD {head}: python3 ~/.claude/hooks/review_evidence.py test --repo {root} -- "
        "<go test ... | pytest ... | npm test>",
    "тесты: `{command}` -> 0 за {seconds} с": "tests: `{command}` -> 0 in {seconds} s",
    "нет независимого ревью диффа HEAD {head}: python3 ~/.claude/hooks/review_evidence.py review --repo {root} "
    "--requirements <тикет/описание PR>":
        "no independent review of the diff of HEAD {head}: python3 ~/.claude/hooks/review_evidence.py review --repo "
        "{root} --requirements <ticket/PR description>",
    "дополнительный круг ревью {round}: {reason}": "extra review round {round}: {reason}",
    "ревьюер не проверял довод «{stated}» (--no-behavior-change): запусти review еще раз":
        "the reviewer did not check the claim \"{stated}\" (--no-behavior-change): run review again",
    "дифф длиннее {limit} символов: ревьюер видел только его начало ({files} файлов в диффе)":
        "the diff is longer than {limit} characters: the reviewer saw only its beginning ({files} files in the diff)",
    "не подтверждена запуском, публикацию не останавливает: #{index} {priority} {file}:{line} — {title}":
        "not confirmed by a run, does not stop the publication: #{index} {priority} {file}:{line} — {title}",
    "находка #{index} {priority} {file}:{line} — {title}. Исправь (новый коммит, новое ревью) или оспорь: "
    "review_evidence.py dispute {index} --reason '...'":
        "finding #{index} {priority} {file}:{line} — {title}. Fix it (a new commit, a new review) or dispute it: "
        "review_evidence.py dispute {index} --reason '...'",
    "оспорена #{index} {priority} {title}: {reason}": "disputed #{index} {priority} {title}: {reason}",
    "--base {base} не покрывает коммиты HEAD, которых нет в {default}":
        "--base {base} does not cover the commits of HEAD that are not in {default}",
    "✔ подтверждена: {command}": "✔ confirmed: {command}",
    "Доработки (в описание PR, отдельной задачей; новый круг ревью ради них не нужен):":
        "Follow-ups (into the PR description, as a separate task; they need no new review round):",
    "на базе {base} тесты падают и без новых тестов (копии не хватает файлов вне git?): проверка на старом коде "
    "невозможна":
        "on the base {base} the tests fail without the new tests too (the copy lacks files outside git?): the check "
        "on the old code is impossible",
    "поведение, по словам автора, не меняется: {reason}": "the behaviour does not change, says the author: {reason}",
    "чистота рабочей копии при прогоне `{command}` не проверена (status не успел)":
        "whether the working copy stayed clean during `{command}` is not checked (the status ran out of time)",
    "--base {base} не покрывает коммиты HEAD, которых нет в {default}: дифф от нее скрыл бы их":
        "--base {base} does not cover the commits of HEAD that are not in {default}: a diff from it would hide them",
    "после круга {round} менялись только тесты и документы": "only tests and documents changed after round {round}",
    "третий круг ревью не нужен: круг {round} (HEAD {head}) не оставил блокирующих находок. Публикуй его HEAD, а новые "
    "изменения вынеси в отдельный PR, или, если без них нельзя (например, упал обязательный CI), запусти review "
    "--extra-round '<почему>'; P2/P3 — в доработки:\n":
        "a third review round is not needed: round {round} (HEAD {head}) left no blocking findings. Publish its HEAD "
        "and move new changes into a separate PR, or, if they cannot wait (a required CI failed, for example), run "
        "review --extra-round '<why>'; P2/P3 go to the follow-ups:\n",
    "дифф {size} строк кода (больше {split_lines}): раздели PR по темам, ревью меньшего диффа сходится за 1-2 круга; "
    "если разделить нельзя, запусти review --large-diff '<почему>'":
        "the diff has {size} lines of code (more than {split_lines}): split the PR by topic, a smaller diff's review "
        "converges in 1-2 rounds; if it cannot be split, run review --large-diff '<why>'",
    "Дифф {size} строк кода больше {split_lines}; автор объяснил, почему его нельзя разделить на PR: {reason}\n\n":
        "The diff has {size} lines of code, more than {split_lines}; the author explained why it cannot be split "
        "into PRs: {reason}\n\n",
    "дифф больше {split_lines} строк кода не разделен: {reason}":
        "a diff over {split_lines} lines of code is not split: {reason}",
    # review_gate
    "Мерж PR — только по просьбе человека.": "A PR is merged only at a person's request.",
    "Push заблокирован: не удалось заранее определить ветку (переменная, подстановка или неизвестная текущая ветка), а "
    "в основную ветку код попадает только через PR. Назови ветку явно: `git push -u origin <ветка>`.":
        "Push blocked: the branch could not be told in advance (a variable, a substitution or an unknown current "
        "branch), and code reaches the main branch only through a PR. Name the branch: `git push -u origin <branch>`.",
    "Push в {branch} заблокирован: код попадает в основную ветку только через PR. Закоммить в рабочую ветку, запушь ее "
    "и открой PR (`gh pr create`).":
        "Push to {branch} blocked: code reaches the main branch only through a PR. Commit to a working branch, push "
        "it and open a PR (`gh pr create`).",
    "Темы репозитория добавляет только человек: тема {direct_push_topic} разрешает агентам пушить прямо в main, и ее "
    "нельзя отличить по тексту команды. Попроси человека добавить тему самому.":
        "Only a person adds repository topics: the topic {direct_push_topic} lets agents push straight to main, and "
        "the command text cannot tell it apart. Ask the person to add the topic themselves.",
    "`gh api` с путем или запросом из переменной, файла или stdin заблокирован: гейт не видит, что он меняет. Подставь "
    "путь и текст запроса прямо в команду (`-f query='...'`).":
        "`gh api` with a path or query from a variable, a file or stdin is blocked: the gate cannot see what it "
        "changes. Put the path and the query text into the command itself (`-f query='...'`).",
    "Запись кода или веток через `gh api` заблокирована: код попадает в репозиторий через push рабочей ветки и PR.":
        "Writing code or branches through `gh api` is blocked: code reaches the repository through a push of a "
        "working branch and a PR.",
    "Команда остановлена: гейт публикации не проверил ее за {deadline} с. Повтори команду.":
        "Command stopped: the publication gate did not check it within {deadline} s. Repeat the command.",
    "Публикация PR заблокирована: доказательства не проверены за {deadline} с. Повтори команду.":
        "PR publication blocked: the evidence was not checked within {deadline} s. Repeat the command.",
    "Публикация PR заблокирована, не хватает доказательств:\n- ": "PR publication blocked, evidence is missing:\n- ",
    " Попроси его смержить PR самому.": " Ask them to merge the PR themselves.",
    "Публикация PR заблокирована: доказательства не проверены ({name}: {error})":
        "PR publication blocked: the evidence was not checked ({name}: {error})",
    "\nПредупреждения:\n- ": "\nWarnings:\n- ",
    # shell_quoting
    "Обратная кавычка внутри \"...\" у {program}: shell выполнит `{body}` как команду раньше, чем скрипт запустится. "
    "Запиши скрипт в файл (Write) и запусти {program} -I ФАЙЛ, или возьми его в одинарные кавычки.":
        "A backtick inside \"...\" of {program}: the shell runs `{body}` as a command before the script starts. "
        "Write the script to a file (Write) and run {program} -I FILE, or put it in single quotes.",
}
