import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { Button } from './Button'
import { interpolateDefault } from '../lib/i18n-defaults'
import { REPORT_ERROR_PAGE_SIZE, reportAsJson, visibleErrors } from '../lib/import-report'

// The four counters of a run report, in report order.
const COUNTERS = ['created', 'updated', 'unchanged', 'failed']

const COUNTER_DEFAULTS = {
  created: 'Created',
  updated: 'Updated',
  unchanged: 'Unchanged',
  failed: 'Failed',
}

/**
 * Presentational run report: the four counters plus a collapsible error list.
 *
 * The list is bounded for display only — `visibleErrors` slices it to
 * REPORT_ERROR_PAGE_SIZE and the remainder is summarised as "N more", while the
 * download and the copy action always carry every entry.
 *
 * `counts === null` marks a run stored in the older bare-array format: no
 * counters exist, so only the error list and a hint are rendered.
 */
export default function ImportReportPanel({
  counts,
  errors,
  legacy = false,
  importId = null,
  testIdPrefix = 'import-report',
}) {
  const { t } = useTranslation()
  const [errorsOpen, setErrorsOpen] = useState(true)
  const [copied, setCopied] = useState(false)

  const errorList = Array.isArray(errors) ? errors : []
  const { shown, remaining } = visibleErrors(errorList, REPORT_ERROR_PAGE_SIZE)
  const payload = reportAsJson(counts, errorList)

  useEffect(() => {
    if (!copied) return undefined
    const timer = setTimeout(() => setCopied(false), 2000)
    return () => clearTimeout(timer)
  }, [copied])

  const handleCopy = async () => {
    try {
      if (!navigator.clipboard?.writeText) return
      await navigator.clipboard.writeText(JSON.stringify(payload, null, 2))
      setCopied(true)
    } catch {
      setCopied(false)
    }
  }

  const handleDownload = () => {
    // JSON, never CSV: a spreadsheet would evaluate a cell starting with =, +,
    // - or @ from a CSV error row as a formula.
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `import-report-${importId || 'run'}.json`
    anchor.click()
    URL.revokeObjectURL(url)
  }

  return (
    <div className="space-y-3 text-sm" data-testid={`${testIdPrefix}-panel`}>
      {counts ? (
        <dl className="grid grid-cols-2 gap-2 sm:grid-cols-4" data-testid={`${testIdPrefix}-counts`}>
          {COUNTERS.map((name) => (
            <div key={name} className="rounded-md border px-2 py-1">
              <dt className="text-xs text-muted-foreground">
                {t(`settings.import.report.counts.${name}`, COUNTER_DEFAULTS[name])}
              </dt>
              <dd className="font-medium" data-testid={`${testIdPrefix}-count-${name}`}>
                {counts[name] ?? 0}
              </dd>
            </div>
          ))}
        </dl>
      ) : (
        legacy && (
          <p className="text-xs text-muted-foreground" data-testid={`${testIdPrefix}-legacy`}>
            {t('settings.import.report.legacy.raw', 'This run reported its errors in an older format.')}
          </p>
        )
      )}

      {counts === null && errorList.length === 0 ? null : (
        <details
          open={errorsOpen}
          onToggle={(event) => setErrorsOpen(event.currentTarget.open)}
          data-testid={`${testIdPrefix}-errors`}
        >
          <summary className="cursor-pointer select-none text-xs font-medium">
            {errorsOpen
              ? t('settings.import.report.errors.hide', 'Hide errors')
              : t('settings.import.report.errors.show', 'Show errors')}
          </summary>

          {errorList.length === 0 ? (
            <p className="mt-2 text-xs text-muted-foreground" data-testid={`${testIdPrefix}-errors-empty`}>
              {t('settings.import.report.errors.empty', 'No errors recorded for this run.')}
            </p>
          ) : (
            <div className="mt-2 space-y-2">
              <p className="text-xs font-medium" data-testid={`${testIdPrefix}-errors-title`}>
                {t('settings.import.report.errors.title', 'Errors')} ({errorList.length})
              </p>
              <ol className="space-y-1 max-h-64 overflow-y-auto">
                {shown.map((entry, index) => (
                  <li key={index} className="text-xs" data-testid={`${testIdPrefix}-entry-${index}`}>
                    <span className="text-muted-foreground">#{entry?.row_number ?? '-'}</span>{' '}
                    <span className="text-destructive break-words">{entry?.reason}</span>
                  </li>
                ))}
              </ol>
              {remaining > 0 && (
                <p className="text-xs text-muted-foreground" data-testid={`${testIdPrefix}-errors-more`}>
                  {interpolateDefault(
                    t('settings.import.report.errors.more', '{{count}} more'),
                    { count: remaining }
                  )}
                </p>
              )}
              <div className="flex items-center gap-2">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={handleCopy}
                  data-testid={`${testIdPrefix}-copy`}
                >
                  {copied
                    ? t('settings.import.report.errors.copied', 'Copied')
                    : t('settings.import.report.errors.copy', 'Copy')}
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={handleDownload}
                  data-testid={`${testIdPrefix}-download`}
                >
                  {t('settings.import.report.errors.download', 'Download')}
                </Button>
              </div>
            </div>
          )}
        </details>
      )}
    </div>
  )
}
