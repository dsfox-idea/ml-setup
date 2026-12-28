export type Texts = { opened: string; empty: string; minutes: string; hours: string }

/** Everything the plugin says to the person, by the plugin's option `language`; the setup sets it to its own. What
 *  Claude reads stays English, and so does the pane's name, Plan: the rules call it that. */
export const TEXTS: Record<'ru' | 'en', Texts> = {
  ru: { opened: 'Панель задачи открыта.', empty: 'Шагов пока нет.', minutes: 'м', hours: 'ч' },
  en: { opened: 'Task pane opened.', empty: 'No steps yet.', minutes: 'm', hours: 'h' },
}

export const textsFor = (language: unknown): Texts => (language === 'ru' ? TEXTS.ru : TEXTS.en)
