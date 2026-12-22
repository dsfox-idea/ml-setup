"""The questions: only where the answer is not obvious from the machine or from the previous run."""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

from .detect import AgentLogin, Environment
from .i18n import CHOICES, QUESTION, Language, tr
from .layers import TEMPLATE, Layer, Renderer
from .mcp import McpCatalog
from .profile import AGENTS, SKIPPABLE_STEPS, Profile
from .prompter import Prompter

log = logging.getLogger("ml_setup")

AGENT_TITLES = {"claude": "Claude Code", "codex": "Codex"}
AGENT_NEEDS = {"claude": "подписка Claude Pro/Max/Team или API-ключ", "codex": "подписка ChatGPT или API-ключ"}
STEP_LABELS = {"plugins": "Плагины Claude Code (bg-watch, task-pane, LSP)",
               "logins": "Входы в аккаунты (в конце сетапа, через браузер)",
               "gh": "Установка GitHub CLI (без нее GitHub MCP не подключится)",
               "layer_commands": "Команды слоев (программы, которые слой ставит в конце)"}
SECTIONS = [
    ("agents", "Агенты (Claude Code / Codex)"),
    ("personal", "Имя, почты, обращение"),
    ("mcp", "MCP-серверы"),
    ("permissions", "Режим подтверждений"),
    ("skills", "Редкие скиллы"),
    ("steps", "Необязательные шаги (плагины, входы, GitHub CLI)"),
    ("layers", "Дополнительные слои"),
]


class Wizard:
    def __init__(self, environment: Environment, prompter: Prompter, catalog: McpCatalog, previous: Profile | None):
        self.environment, self.prompter, self.catalog, self.previous = environment, prompter, catalog, previous

    def language(self) -> str:
        """The first question of every run: the language of the wizard and of the rules it installs."""
        chosen = self.prompter.choose("language", QUESTION, CHOICES, Language.current)
        Language.use(chosen)
        return chosen

    def sections(self) -> set[str]:
        """Everything on the first run; on a later run only what the person wants to change."""
        if self.previous is None:
            return {key for key, _label in SECTIONS}
        self.prompter.show(self.summary(self.previous))
        chosen = self.prompter.choose_many("change", tr("Что поменять? (ничего — просто обновить сетап)"),
                                           [(key, tr(label)) for key, label in SECTIONS], [])
        return set(chosen)

    def summary(self, profile: Profile) -> str:
        agents = ", ".join(f"{AGENT_TITLES[agent]} — {self._login(agent).describe()}" for agent in profile.agents)
        return "\n".join([
            tr("Текущий сетап:"),
            tr("  язык: {language}", language=dict(CHOICES)[profile.language]),
            tr("  агенты: {agents}", agents=agents),
            tr("  имя: {name}, почта: {email}", name=profile.name, email=profile.personal_email)
            + (tr(", рабочая: {email}", email=profile.work_email) if profile.work_email else ""),
            tr("  дополнительные MCP: {servers}; GitHub MCP: {github}",
               servers=", ".join(profile.optional_mcp) or tr("нет"),
               github=tr("подключается") if profile.github_mcp else tr("не подключается")),
            tr("  режим подтверждений: {mode}", mode=profile.permission_mode),
            *([tr("  режим Codex: {mode}", mode=profile.codex_mode)] if profile.uses("codex") else []),
            *([tr("  режим Claude Code: {mode}", mode=profile.mode)] if profile.uses("claude") else []),
            *([tr("  скиллы без вызовов 30 дней: {state}",
                  state=tr("только имя") if profile.compact_skills else tr("с описанием"))]
              if profile.uses("claude") else []),
            tr("  слои: {layers}", layers=", ".join(profile.layers) or tr("только ядро")),
            tr("  пропускаются: {steps}",
               steps=", ".join(tr(STEP_LABELS[key]) for key in profile.skipped_steps) or tr("ничего")),
        ])

    def _login(self, agent: str) -> AgentLogin:
        return getattr(self.environment, agent)

    def build(self, sections: set[str], extra_layers: list[Path]) -> Profile:
        profile = replace(self.previous) if self.previous else Profile()
        profile.language = Language.current
        if self.previous is None:
            # The wizard asks no mode (native on a first run); an answers file may name one.
            answer_for = getattr(self.prompter, "answer_for", lambda key: None)
            for key in ("mode", "codex_mode"):
                if answer_for(key) is not None:
                    setattr(profile, key, answer_for(key))
        if "agents" in sections:
            profile.agents = self.agents(always_ask=self.previous is not None)
        if "personal" in sections:
            self.personal(profile)
        if "mcp" in sections:
            self.mcp(profile)
        if "permissions" in sections:
            profile.permission_mode = self.prompter.choose(
                "permission_mode",
                tr("Как подтверждать действия агента? auto — классификатор сам пропускает безопасное и спрашивает о рискованном."),
                [("auto", tr("auto (рекомендуется)")), ("default", tr("Спрашивать подтверждение как обычно"))],
                profile.permission_mode or "auto",
            )
        if "skills" in sections and profile.uses("claude"):
            profile.compact_skills = self.prompter.choose(
                "compact_skills",
                tr("Показывать Claude только имя скиллов, которые не вызывались 30 дней? Описание каждого скилла иначе "
                   "занимает место в каждом запросе; по имени Claude вызовет скилл, когда он понадобится, и после этого "
                   "сетап вернет ему описание."),
                [("yes", tr("Да, только имя (рекомендуется)")), ("no", tr("Нет, все скиллы с описанием"))],
                "yes" if profile.compact_skills else "no",
            ) == "yes"
        if "steps" in sections:
            profile.skipped_steps = self.optional_steps(profile)
        if "layers" in sections and profile.layers:
            keep = self.prompter.choose_many("layers", tr("Какие подключенные слои оставить?"),
                                             [(path, path) for path in profile.layers], list(profile.layers))
            profile.layers = keep
        for path in extra_layers:
            resolved = str(path.expanduser().resolve())
            if resolved not in profile.layers:
                profile.layers.append(resolved)
        profile.validate()
        return profile

    def optional_steps(self, profile: Profile) -> list[str]:
        """The optional steps to skip: the person unticks them; the choice stays for later runs."""
        offered = [key for key in SKIPPABLE_STEPS
                   if (key != "plugins" or profile.uses("claude")) and (key != "gh" or profile.github_mcp)
                   and (key != "layer_commands" or profile.layers)]
        chosen = self.prompter.choose_many(
            "optional_steps",
            tr("Какие необязательные шаги выполнить? Снятые будут пропущены, поменять можно при следующем запуске."),
            [(key, tr(STEP_LABELS[key])) for key in offered], [key for key in offered if key not in profile.skipped_steps])
        return [key for key in offered if key not in chosen]

    def agents(self, always_ask: bool = False) -> list[str]:
        """Both agents signed in on a first run: both, without a question. Otherwise, or when the person chose to
        change the agents on a later run, they pick."""
        logins = {agent: self._login(agent) for agent in AGENTS}
        if all(login.logged_in for login in logins.values()) and not always_ask:
            return list(AGENTS)
        if always_ask and self.previous:
            defaults = list(self.previous.agents)
        else:
            defaults = [agent for agent, login in logins.items() if login.logged_in] or ["claude"]
        options = [(agent, tr("{title}: {login}; нужна {needs}", title=AGENT_TITLES[agent], login=logins[agent].describe(),
                              needs=tr(AGENT_NEEDS[agent]))) for agent in AGENTS]
        while True:
            chosen = self.prompter.choose_many("agents", tr("Какими агентами пользуешься? Сетап настроит выбранные."), options, defaults)
            if chosen:
                return chosen
            self.prompter.show(tr("Нужен хотя бы один агент."))

    def personal(self, profile: Profile) -> None:
        profile.name = self.prompter.ask_text("name", tr("Имя для git и правил (как в коммитах)"),
                                              profile.name or self.environment.git_name)
        profile.personal_email = self.prompter.ask_text("personal_email", tr("Почта для личных проектов"),
                                                        profile.personal_email or self.environment.git_email)
        profile.work_email = self.prompter.ask_text("work_email", tr("Рабочая почта для рабочих проектов (пусто — нет)"),
                                                    profile.work_email, required=False)
        if profile.language != "ru":
            return  # the grammatical gender of the address is a question of Russian only
        profile.address_form = self.prompter.choose(
            "address_form", tr("Как агенту обращаться к тебе по-русски?"),
            [("male", tr("В мужском роде («ты сделал»)")), ("female", tr("В женском роде («ты сделала»)")),
             ("neutral", tr("Не указывать"))],
            profile.address_form or "neutral",
        )

    def mcp(self, profile: Profile) -> None:
        optional = self.catalog.optional()
        defaults = profile.optional_mcp if self.previous else [entry["name"] for entry in optional if entry.get("default")]
        profile.optional_mcp = self.prompter.choose_many(
            "optional_mcp", tr("Какие дополнительные MCP-серверы подключить? (context7, playwright, chrome-devtools ставятся всегда)"),
            [(entry["name"], tr(entry["label"])) for entry in optional], defaults,
        )
        if self.environment.gh_logged_in:
            profile.github_mcp = True
            return
        choice = self.prompter.choose(
            "github", tr("Подключить GitHub MCP? Ему нужен вход в GitHub CLI (gh): сетап предложит войти в конце."),
            [("login", tr("Подключить, войти в GitHub в конце сетапа")), ("skip", tr("Без GitHub MCP"))],
            "login" if profile.github_mcp else "skip",
        )
        profile.github_mcp = choice == "login"

    def layer_answers(self, profile: Profile, layers: list[Layer], sections: set[str]) -> None:
        """A layer's own questions: asked when unanswered, or again when the person changes the layers."""
        for layer in layers:
            stored = profile.layer_answers.setdefault(layer.name, {})
            lists = {question.key for question in layer.questions if question.many}

            def earlier(match, stored=stored, lists=lists):
                """An earlier answer in a default; a list answer gives its first value, as in text."""
                name = match.group(1)
                if name not in stored:
                    return match.group(0)
                return next(iter(Renderer.split(stored[name])), "") if name in lists else stored[name]

            for question in layer.questions:
                if question.key in stored and "layers" not in sections:
                    continue
                default = stored.get(question.key) or TEMPLATE.sub(earlier, question.default)
                # A list may be empty: its items in hook_config then simply vanish.
                stored[question.key] = self.prompter.ask_text(f"{layer.name}.{question.key}", question.text, default,
                                                              required=not question.many)
