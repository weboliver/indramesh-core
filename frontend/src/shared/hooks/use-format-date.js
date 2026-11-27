import { useMemo } from 'react'
import { useTranslation } from 'react-i18next'
import { useSystemSettings } from './use-other-resources'
import { formatInLocale, resolveDateLocale } from './use-date-locale'

// Phase 333 (D-11, MT-14): every rendered timestamp follows the chosen interface
// language while the configured system timezone keeps deciding the clock. Each hook
// formats through `formatInLocale` — the same helper `node --test` exercises — so the
// tested code is the code all call sites execute. No hook builds a formatter of its
// own, and no call site can pick the browser locale by accident.
const DATE_TIME_OPTIONS = {
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
}

// Phase 300 (D-15): `HH:mm:ss` in the configured system timezone, for the log
// row time column.
const TIME_OPTIONS = {
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
}

// Phase 300: full date-time with seconds for the expanded line details
// (UI-SPEC §Expanded line details), same timezone source.
const DATE_TIME_SECONDS_OPTIONS = {
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
}

export function useFormatDate() {
  const { t, i18n } = useTranslation()
  const { data: settings = {} } = useSystemSettings()
  const tz = settings.default_timezone || 'UTC'
  // `resolveDateLocale` never returns undefined, so no call site can fall back to
  // the browser locale. `useUiLanguage()` is not used here on purpose: it is null
  // outside its provider and would throw in a plugin or an isolated test render.
  const locale = resolveDateLocale(i18n.resolvedLanguage || i18n.language)

  return useMemo(() => {
    return (dateStr) => {
      if (!dateStr) return t('common.date_unavailable', '-')
      return formatInLocale(locale, tz, dateStr, DATE_TIME_OPTIONS)
    }
  }, [t, tz, locale])
}

export function useFormatTime() {
  const { t, i18n } = useTranslation()
  const { data: settings = {} } = useSystemSettings()
  const tz = settings.default_timezone || 'UTC'
  const locale = resolveDateLocale(i18n.resolvedLanguage || i18n.language)

  return useMemo(() => {
    return (dateStr) => {
      if (!dateStr) return t('common.date_unavailable', '-')
      return formatInLocale(locale, tz, dateStr, TIME_OPTIONS)
    }
  }, [t, tz, locale])
}

export function useFormatDateTime() {
  const { t, i18n } = useTranslation()
  const { data: settings = {} } = useSystemSettings()
  const tz = settings.default_timezone || 'UTC'
  const locale = resolveDateLocale(i18n.resolvedLanguage || i18n.language)

  return useMemo(() => {
    return (dateStr) => {
      if (!dateStr) return t('common.date_unavailable', '-')
      return formatInLocale(locale, tz, dateStr, DATE_TIME_SECONDS_OPTIONS)
    }
  }, [t, tz, locale])
}
