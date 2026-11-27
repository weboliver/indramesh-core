import { useImportRecord, useExportRecord } from '../hooks/use-other-resources'
import { useFormatDate } from '../hooks/use-format-date'
import { Button } from './Button'
import TaskProgress from './TaskProgress'
import ImportReportPanel from './ImportReportPanel'
import { useTranslation } from 'react-i18next'
import { parseImportReport } from '../lib/import-report'

export default function TaskRunDetailsModal({ task, kind, onClose }) {
  const { t } = useTranslation()
  const formatDate = useFormatDate()
  const importQuery = useImportRecord(kind === 'import' ? task?.import_id : undefined)
  const exportQuery = useExportRecord(kind === 'export' ? task?.export_id : undefined)
  const { data: record, isLoading } = kind === 'import' ? importQuery : exportQuery

  if (!task) return null

  // `Import.error_message` holds the run report object, the pre-report bare
  // array or a plain-text message; the shared reader understands all three, so
  // this modal and the import list render the same thing. Export records keep
  // their plain-text error_message, which lands in `raw`.
  const report = parseImportReport(record?.error_message)

  // Phase 247 (D-12): prefer the durable Task projection (present on every
  // Task response since Plan 247-01) and fall back to the linked CSV
  // record's counters only where the Task itself has not observed any yet —
  // one shared progress presentation instead of reading record fields raw.
  const progressTask = {
    ...task,
    processed_objects: task.processed_objects ?? record?.processed_objects ?? null,
    total_objects: task.total_objects ?? record?.total_objects ?? null,
  }
  const hasProgress = progressTask.processed_objects !== null && progressTask.processed_objects !== undefined

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50" onClick={onClose}>
      <div
        className="rounded-lg border bg-card p-4 w-full max-w-2xl shadow-xl max-h-[80vh] overflow-y-auto"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between mb-3">
           <h2 className="text-lg font-semibold">{t('tasks.run_details', 'Run Details')}</h2>
           <Button type="button" variant="outline" size="sm" onClick={onClose}>{t('common.close', 'Close')}</Button>
        </div>

        <dl className="grid grid-cols-2 gap-x-4 gap-y-1 text-sm mb-4">
           <dt className="text-muted-foreground">{t('common.status', 'Status')}</dt>
          <dd>{task.current_status}</dd>
           <dt className="text-muted-foreground">{t('common.started', 'Started')}</dt>
          <dd>{formatDate(task.started_at)}</dd>
           <dt className="text-muted-foreground">{t('common.completed', 'Completed')}</dt>
          <dd>{formatDate(task.completed_at)}</dd>
          {hasProgress && (
            <>
               <dt className="text-muted-foreground">{t('tasks.objects_processed', 'Objects Processed')}</dt>
              <dd><TaskProgress task={progressTask} /></dd>
            </>
          )}
        </dl>

        {task.error_message && (
          <div className="mb-4">
             <h3 className="text-sm font-medium mb-1">{t('tasks.task_error', 'Task Error')}</h3>
            <p className="text-sm text-destructive whitespace-pre-wrap break-words">{task.error_message}</p>
          </div>
        )}

        {isLoading && (
           <p className="text-sm text-muted-foreground">{t('tasks.loading_run_details', 'Loading run details…')}</p>
        )}

        {report.raw ? (
          <div>
             <h3 className="text-sm font-medium mb-1">{t('common.error', 'Error')}</h3>
            <p className="text-sm text-destructive whitespace-pre-wrap break-words">{report.raw}</p>
          </div>
        ) : record?.error_message ? (
          <ImportReportPanel
            counts={report.counts}
            errors={report.errors}
            legacy={report.legacy}
            importId={record?.id}
            testIdPrefix="task-run-report"
          />
        ) : (
          !isLoading && !task.error_message && (
             <p className="text-sm text-muted-foreground">{t('tasks.no_errors_recorded', 'No errors recorded for this run.')}</p>
          )
        )}
      </div>
    </div>
  )
}
