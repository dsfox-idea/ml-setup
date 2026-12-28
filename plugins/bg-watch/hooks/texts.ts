export type Texts = {
  title: string
  opened: string
  empty: string
  failed: string
  failedNotice: string
  status: string
  seconds: string
  minutes: string
  hours: string
}

/** Everything the plugin says to the person, by the plugin's option `language`; the setup sets it to its own. */
export const TEXTS: Record<'ru' | 'en', Texts> = {
  ru: {
    title: 'Фоновые задачи',
    opened: 'Панель фоновых задач открыта.',
    empty: 'Фоновых задач нет.',
    failed: '✗ Фоновая задача упала: ',
    failedNotice: 'Упала: ',
    status: 'фон',
    seconds: 'с',
    minutes: 'м',
    hours: 'ч',
  },
  en: {
    title: 'Background tasks',
    opened: 'The background tasks pane is open.',
    empty: 'No background tasks.',
    failed: '✗ A background task failed: ',
    failedNotice: 'Failed: ',
    status: 'bg',
    seconds: 's',
    minutes: 'm',
    hours: 'h',
  },
}

export const textsFor = (language: unknown): Texts => (language === 'ru' ? TEXTS.ru : TEXTS.en)
