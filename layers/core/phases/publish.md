# Фаза: commit, push и PR

Подгружается: первый commit, push, создание или публикация PR в сессии: команда один раз отклоняется с этими правилами, повтори ее.{{corporate_publish_note}}

PUB-1. {{git_identity_rule}} Configure identity per repository; preserve personal-project and global Git defaults. If a project's classification is unclear, ask before committing. Do not rewrite existing commit history without explicit authorization.
PUB-2. Откат в git. Откат только через `git revert`. `git reset --hard`, `git checkout --`, `git commit --amend`, `git push --force` — только по моей явной просьбе. Чужие правки не откатывай. При неожиданных изменениях в файлах, которых ты не делала, остановись и спроси.
PUB-3. Ветки, push и PR. Код попадает в основную ветку (main, master, ветка remote по умолчанию) только через PR: прямой push туда отклоняет хук review_gate. На основной ветке перед первым коммитом создай рабочую ветку без вопроса; в репозитории без remote коммить в текущую ветку. В личных проектах проверенный коммит сразу пушь в рабочую ветку и открывай или обновляй PR (REV-2), без вопроса. Мерж PR — только по моей просьбе (`gh pr merge` всегда спрашивает подтверждение). Рабочие проекты — push и PR только по явному поручению{{corporate_push_note}}. Исключение: первый push в пустой remote.
