"""The questions: only where the answer is not obvious from the machine or from the previous run."""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

from .detect import AgentLogin, Environment
from .i18n import CHOICES, QUESTION, Language, tr
from .layers import TEMPLATE, Layer, LayerStack, Renderer
from .mcp import McpCatalog
from .profile import AGENTS, SKIPPABLE_STEPS, Profile
from .prompter import Prompter

log = logging.getLogger("ml_setup")

AGENT_TITLES = {"claude": "Claude Code", "codex": "Codex"}
AGENT_NEEDS = {"claude": "подписка Claude Pro/Max/Team или API-ключ", "codex": "подписка ChatGPT или API-ключ"}
STEP_LABELS = {"plugins": "Плагины Claude Code (bg-watch, task-pane, LSP)",
               "statem": "StateM (нужен режиму classic; без него переключение на classic его поставит)",
               "logins": "Входы в аккаунты (в конце сетапа, через браузер)",
               "gh": "Установка GitHub CLI (без нее GitHub MCP не подключится)",
               "layer_commands": "Команды слоев (программы, которые слой ставит в конце)"}
MCP_LABELS = {"context7": "context7: свежая документация библиотек; запросы уходят на mcp.context7.com",
              "playwright": "playwright: управление браузером; скачивается из npm, а если нет Chrome, Edge или другого Chromium, то вместе с ним"}
SECTIONS = [
    ("agents", "Агенты (Claude Code / Codex)"),
    ("personal", "Имя, почты, обращение"),
    ("mcp", "MCP-серверы"),
    ("permissions", "Режим подтверждений"),
    ("review", "Ревью кода"),
    ("skills", "Редкие скиллы"),
    ("steps", "Необязательные шаги (плагины, StateM, входы, GitHub CLI)"),
    ("layers", "Дополнительные слои"),
]


class Wizard:
    def __init__(self, environment: Environment, prompter: Prompter, previous: Profile | None):
        self.environment, self.prompter, self.previous = environment, prompter, previous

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
            *([tr("  не подключен: {agents} (добавить: раздел «{section}»)", section=tr(dict(SECTIONS)["agents"]),
                  agents=", ".join(AGENT_TITLES[agent] for agent in AGENTS if not profile.uses(agent)))]
              if set(AGENTS) - set(profile.agents) else []),
            tr("  имя: {name}, почта: {email}", name=profile.name, email=profile.personal_email)
            + (tr(", рабочая: {email}", email=profile.work_email) if profile.work_email else ""),
            tr("  GitHub MCP: {github}",
               github=tr("подключается") if profile.github_mcp else tr("не подключается")),
            *([tr("  без MCP-серверов: {servers}", servers=", ".join(profile.skipped_mcp))] if profile.skipped_mcp else []),
            tr("  режим подтверждений: {mode}", mode=profile.permission_mode),
            *([tr("  ревью: только свой вендор")] if profile.other_vendor_review is False else []),
            *([tr("  ревью у другого вендора: еще не спрашивали, спросит setup")]
              if profile.other_vendor_review is None and self._both_vendors(profile) else []),
            *([tr("  режим Codex: {mode}", mode=profile.codex_mode)] if profile.uses("codex") else []),
            *([tr("  режим Claude Code: {mode}", mode=profile.mode)] if profile.uses("claude") else []),
            *([tr("  скиллы без вызовов 30 дней: {state}",
                  state=tr("только имя") if profile.compact_skills else tr("с описанием"))]
              if profile.uses("claude") else []),
            tr("  слои: {layers}", layers=", ".join(profile.layers) or tr("только ядро")),
            tr("  пропускаются: {steps}",
               steps=", ".join(tr(STEP_LABELS[key]) for key in profile.skipped_steps) or tr("ничего")),
        ])

    def _both_vendors(self, profile: Profile) -> bool:
        return all(profile.uses(agent) or self.environment.has(agent) for agent in AGENTS)

    def _login(self, agent: str) -> AgentLogin:
        return getattr(self.environment, agent)

    def build(self, sections: set[str], extra_layers: list[Path]) -> Profile:
        profile = replace(self.previous) if self.previous else Profile()
        profile.language = Language.current
        answer_for = getattr(self.prompter, "answer_for", lambda key: None)
        if self.previous is None:
            # The wizard asks no mode (native on a first run); an answers file may name one.
            for key in ("mode", "codex_mode"):
                if answer_for(key) is not None:
                    setattr(profile, key, answer_for(key))
        if "agents" in sections:
            profile.agents = self.agents(always_ask=self.previous is not None)
        if "personal" in sections:
            self.personal(profile)
        if "permissions" in sections:
            profile.permission_mode = self.prompter.choose(
                "permission_mode",
                tr("Как подтверждать действия агента? auto — классификатор сам пропускает безопасное и спрашивает о рискованном."),
                [("auto", tr("auto (рекомендуется)")), ("default", tr("Спрашивать подтверждение как обычно"))],
                profile.permission_mode or "auto",
            )
        # Asked on the first run that finds both vendors: the second one may come later, also without the setup. And when
        # the person adds an agent: a setup of one agent may hold a yes that nobody gave (saved before "not asked" was
        # a value). An answers file that says it is always heard.
        added = self.previous is not None and not set(profile.agents) <= set(self.previous.agents)
        asks_review = "review" in sections or profile.other_vendor_review is None or added
        chosen = "review" in sections and self.previous is not None  # the person came for this very question
        if (asks_review and self._both_vendors(profile)) or chosen or answer_for("other_vendor_review") is not None:
            profile.other_vendor_review = self.prompter.choose(
                "other_vendor_review",
                tr("Можно ли отдавать код на ревью другому вендору? Написанное в Claude Code тогда проверяет Codex (OpenAI), "
                   "написанное в Codex — Claude (Anthropic): так находится больше ошибок, но дифф и файлы вокруг него уходят к нему."),
                [("yes", tr("Да (рекомендуется)")), ("no", tr("Нет, код проверяет только тот вендор, у которого он написан"))],
                "no" if profile.other_vendor_review is False else "yes",
            ) == "yes"
        if "skills" in sections and profile.uses("claude"):
            profile.compact_skills = self.prompter.choose(
                "compact_skills",
                tr("Показывать Claude только имя скиллов, которые не вызывались 30 дней? Описание каждого скилла иначе "
                   "занимает место в каждом запросе; по имени Claude вызовет скилл, когда он понадобится, и после этого "
                   "сетап вернет ему описание."),
                [("yes", tr("Да, только имя (рекомендуется)")), ("no", tr("Нет, все скиллы с описанием"))],
                "yes" if profile.compact_skills else "no",
            ) == "yes"
        if "layers" in sections and profile.layers:
            keep = self.prompter.choose_many("layers", tr("Какие подключенные слои оставить?"),
                                             [(path, path) for path in profile.layers], list(profile.layers))
            profile.layers = keep
        for path in extra_layers:
            resolved = str(path.expanduser().resolve())
            if resolved not in profile.layers:
                profile.layers = [*profile.layers, resolved]  # the list of the previous profile stays as it was
        # After the layers: a layer brings servers of its own, and so may an update of one.
        if "mcp" in sections or not self._layer_servers(profile) <= set(profile.asked_mcp):
            self.mcp_servers(profile)
        if "mcp" in sections:
            self.github_mcp(profile)
        if "steps" in sections:
            profile.skipped_steps = self.optional_steps(profile)
        profile.validate()
        return profile

    def optional_steps(self, profile: Profile) -> list[str]:
        """The optional steps to skip: the person unticks them; the choice stays for later runs."""
        commands = LayerStack([Layer.load(Path(path)) for path in profile.layers], profile.language).commands(profile.agents)
        offered = [key for key in SKIPPABLE_STEPS
                   if (key != "plugins" or profile.uses("claude")) and (key != "gh" or profile.github_mcp)
                   and (key != "layer_commands" or commands) and (key != "statem" or not profile.needs_statem)]
        chosen = self.prompter.choose_many(
            "optional_steps",
            tr("Какие необязательные шаги выполнить? Снятые будут пропущены, поменять можно при следующем запуске."),
            [(key, tr(STEP_LABELS[key])) for key in offered], [key for key in offered if key not in profile.skipped_steps])
        # A step not offered this time (its agent or layer is gone for now) keeps an earlier "skip".
        return [key for key in offered if key not in chosen] + [key for key in profile.skipped_steps if key not in offered]

    def agents(self, always_ask: bool = False) -> list[str]:
        """Both agents signed in on a first run: both, without a question. Otherwise, or when the person chose to
        change the agents on a later run, they pick. A first run ticks both: the setup installs a missing one."""
        logins = {agent: self._login(agent) for agent in AGENTS}
        if all(login.logged_in for login in logins.values()) and not always_ask:
            return list(AGENTS)
        defaults = list(self.previous.agents) if always_ask and self.previous else list(AGENTS)
        options = [(agent, tr("{title}: {login}; нужна {needs}", title=AGENT_TITLES[agent], needs=tr(AGENT_NEEDS[agent]),
                              login=login.describe() if login.installed else tr("не установлен, сетап поставит")))
                   for agent, login in logins.items()]
        while True:
            chosen = self.prompter.choose_many("agents", tr("Какие агенты нужны? Выбранных сетап настроит, а недостающих сначала поставит."), options, defaults)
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

    @staticmethod
    def _layer_servers(profile: Profile) -> set[str]:
        return {server.name for path in profile.layers for server in Layer.load(Path(path)).mcp_servers if server.choice == "offered"}

    def mcp_servers(self, profile: Profile) -> None:
        added = LayerStack([Layer.load(Path(path)) for path in profile.layers], profile.language).mcp_servers()
        offered = McpCatalog(added).offered()
        chosen = self.prompter.choose_many(
            "mcp_servers", tr("Какие MCP-серверы подключить агентам?"),
            [(name, label or tr(MCP_LABELS.get(name, name))) for name, label in offered.items()], [name for name in offered if name not in profile.skipped_mcp])
        profile.skipped_mcp = [name for name in offered if name not in chosen]
        profile.asked_mcp = sorted(self._layer_servers(profile))

    def github_mcp(self, profile: Profile) -> None:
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
