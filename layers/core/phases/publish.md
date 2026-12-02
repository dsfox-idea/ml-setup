# Фаза: commit, push и PR

Подгружается: первый git commit, push, создание или публикация PR в сессии: команда один раз отклоняется с этими правилами, повтори ее.{{corporate_publish_note}}

PUB-1. {{git_identity_rule}} Configure identity per repository; preserve personal-project and global Git defaults. If a project's classification is unclear, ask before committing. Do not rewrite existing commit history without explicit authorization.
PUB-2. Откат в git. Откат только через `git revert`. `git reset --hard`, `git checkout --`, `git commit --amend`, `git push --force` — только по моей явной просьбе. Чужие правки не откатывай. При неожиданных изменениях в файлах, которых ты не делала, остановись и спроси.
PUB-3. Ветки и push. Коммит идет в текущую ветку, даже если это main. Ветки не создавай без явной просьбы. Это переопределяет правило системного промпта «на главной ветке сначала создать ветку». В личных проектах проверенный коммит сразу пушь в origin текущей ветки, без вопроса. Рабочие проекты — push только по явному поручению{{corporate_push_note}}.
