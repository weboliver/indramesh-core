import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Button } from '../../shared/components/Button'
import { confirmDialog } from '../../shared/components/ConfirmDialog'
import { selectPluralKey } from '../../shared/lib/i18n'
import { interpolateDefault } from '../../shared/lib/i18n-defaults'
import { wrapKeyForDisplay } from './TranslationCatalogTable'

/**
 * Core-owned review overlay for the interface texts (D-02, AITR-07).
 *
 * Renders the neutral review projection the ai-translation plugin published as
 * source/target segments inside a native <dialog>. The dialog is always mounted
 * (so the plugin's portal container exists before any open) but its body only
 * renders while `open` is true: a closed dialog must never duplicate the
 * catalog table's review test ids. Core owns the frame, draft editing, discard
 * and closing; the plugin owns the toolbar zone (count, Apply, outcome).
 */
export default function TranslationReviewModal({
  open = false,
  review = null,
  session,
  editorLanguage = '',
  editorLanguageName = '',
  hasUpdate = false,
  zoneRef,
  onClosed,
}) {
  const { t } = useTranslation()
  const dialogRef = useRef(null)
  const titleRef = useRef(null)
  const inputRefs = useRef(new Map())
  const [discardState, setDiscardState] = useState({})

  useEffect(() => {
    const dialog = dialogRef.current
    if (!dialog) return
    if (open) {
      if (!dialog.open) dialog.showModal()
      titleRef.current?.focus()
    } else if (dialog.open) {
      dialog.close()
      // The platform restores focus to the element that opened the dialog. If
      // that element is gone (the plugin's Review button unmounted), fall back
      // to the page's actions container, else the page root (UI-SPEC §5).
      window.requestAnimationFrame(() => {
        const active = document.activeElement
        if (active && active !== document.body) return
        const fallback =
          document.querySelector('[data-testid="translation-admin-actions"]') ||
          document.querySelector('[data-testid="translation-admin-page"]')
        fallback?.focus?.()
      })
    }
  }, [open])

  const closeReview = useCallback(() => {
    session?.notifyClosed?.()
    onClosed?.()
  }, [session, onClosed])

  // One guarded close path for the header ×, the footer Close and Escape. With
  // zero edits it closes at once; with edits only "Close and lose edits" closes,
  // and "Keep reviewing" returns focus to the control that tried to close.
  const requestClose = useCallback(async (trigger = null) => {
    const dirtyCount = session?.getDirtyCount?.() ?? 0
    if (dirtyCount > 0) {
      const confirmed = await confirmDialog({
        danger: true,
        title: t('plugins.seams.translation.review_dirty_title', 'Close without applying?'),
        message: interpolateDefault(
          t(
            selectPluralKey('plugins.seams.translation.review_dirty_body', dirtyCount),
            'You edited {{count}} suggestions that are not applied yet. If you close now, the edits are lost. The suggestions stay open for review.'
          ),
          { count: dirtyCount }
        ),
        confirmLabel: t('plugins.seams.translation.review_dirty_confirm', 'Close and lose edits'),
        cancelLabel: t('plugins.seams.translation.review_dirty_cancel', 'Keep reviewing'),
      })
      if (confirmed !== true) {
        trigger?.focus?.()
        return
      }
    }
    closeReview()
  }, [closeReview, session, t])

  const handleCancel = (event) => {
    event.preventDefault()
    const focused = document.activeElement
    requestClose(focused instanceof HTMLElement ? focused : null)
  }

  const handleDiscard = useCallback(async (uiStringId) => {
    const ids = (review?.rows || []).map((row) => row.uiStringId)
    const index = ids.indexOf(uiStringId)
    setDiscardState((prev) => ({ ...prev, [uiStringId]: 'pending' }))
    const confirmed = await session?.discardRow?.(uiStringId)
    setDiscardState((prev) => {
      const next = { ...prev }
      if (confirmed === true) delete next[uiStringId]
      else next[uiStringId] = 'failed'
      return next
    })
    if (confirmed === true) {
      const nextId = ids[index + 1] ?? ids[index - 1] ?? null
      if (nextId !== null) inputRefs.current.get(nextId)?.focus()
      else titleRef.current?.focus()
    }
  }, [review, session])

  const rows = open && review ? review.rows : []
  const languageTag = (editorLanguage || '').toUpperCase()

  return (
    <dialog
      ref={dialogRef}
      className="translation-review-dialog"
      data-testid="translation-review-modal"
      aria-labelledby="translation-review-modal-title"
      aria-describedby="translation-review-modal-hint"
      onCancel={handleCancel}
    >
      <div className="border-b border-border px-6 pb-4 pt-6">
        <div className="flex items-start justify-between gap-4">
          <div className="space-y-1">
            <h2
              ref={titleRef}
              id="translation-review-modal-title"
              tabIndex={-1}
              className="text-lg font-semibold text-foreground"
            >
              {t('plugins.seams.translation.review_title', 'Review suggestions')}
            </h2>
            <p id="translation-review-modal-hint" className="text-sm text-muted-foreground">
              {t(
                'plugins.seams.translation.review_modal_hint',
                'Edit suggestions if needed, then apply them. Nothing is saved before that, and pressing Enter does not save.'
              )}
            </p>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-8 w-8 shrink-0"
            leftIcon="x"
            aria-label={t('plugins.seams.translation.review_close_label', 'Close review')}
            data-testid="translation-review-modal-close"
            onClick={(event) => requestClose(event.currentTarget)}
          />
        </div>
      </div>

      <div className="border-b border-border px-6 pb-4">
        <div ref={zoneRef} data-testid="translation-review-modal-zone" />
      </div>

      {open && (
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
          {rows.length === 0 ? (
            <div className="px-6 py-12 text-center" data-testid="translation-review-empty">
              <p className="text-sm font-semibold text-foreground">
                {t('plugins.seams.translation.review_empty_title', 'Nothing left to review')}
              </p>
              <p className="mt-1 text-sm text-muted-foreground">
                {t(
                  'plugins.seams.translation.review_empty_body',
                  'Every suggestion in this block is applied or discarded. Close this window to return to the translation table.'
                )}
              </p>
            </div>
          ) : (
            <>
              <div
                className="sticky top-0 z-10 grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-x-4 border-b border-border bg-popover px-6 py-2 text-xs font-semibold text-muted-foreground max-[751px]:hidden"
                data-testid="translation-review-column-heads"
              >
                <span>{t('translation_admin.table.code_default', 'Code default')}</span>
                <span>{editorLanguageName}</span>
              </div>
              <ul>
                {rows.map((row) => (
                  <li
                    key={row.uiStringId}
                    data-testid={`translation-review-row-${row.uiStringId}`}
                    className="grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-x-4 gap-y-2 border-b border-border px-6 py-4 max-[751px]:grid-cols-1"
                  >
                    <div className="min-w-0 break-words text-xs text-muted-foreground">
                      {row.namespace ?? t('translation_admin.namespace_uncategorized', 'Uncategorized')}
                      <span className="ml-2 font-mono text-foreground">{wrapKeyForDisplay(row.key)}</span>
                    </div>
                    <div className="text-right text-xs text-muted-foreground max-[751px]:text-left">
                      {row.edited ? t('plugins.seams.translation.review_edited', 'Edited') : null}
                    </div>
                    <div className="min-w-0 whitespace-pre-wrap break-words text-sm text-foreground">
                      {row.codeDefault}
                    </div>
                    <div className="min-w-0 space-y-1">
                      {hasUpdate && row.draft ? (
                        <div className="flex items-center gap-2">
                          <span className="min-w-[24px] text-xs font-semibold text-muted-foreground">
                            {languageTag}
                          </span>
                          <input
                            type="text"
                            ref={(element) => {
                              if (element) inputRefs.current.set(row.uiStringId, element)
                              else inputRefs.current.delete(row.uiStringId)
                            }}
                            data-testid={`translation-review-input-${row.uiStringId}`}
                            aria-label={`${row.key} (${editorLanguageName})`}
                            value={row.draft.value}
                            onChange={(e) => session?.editDraft?.(row.uiStringId, e.target.value)}
                            className="w-full rounded border px-2 py-1 text-sm bg-background border-input focus:outline-none focus:ring-1 focus:ring-primary"
                          />
                        </div>
                      ) : (
                        <span
                          data-testid={`translation-review-value-${row.uiStringId}`}
                          className="text-sm text-foreground"
                        >
                          {row.draft?.value ?? ''}
                        </span>
                      )}
                      {row.draft?.reasonText && (
                        <div
                          role="alert"
                          className="text-xs text-destructive"
                          data-testid={`translation-review-reason-${row.uiStringId}`}
                        >
                          {row.draft.reasonText}
                        </div>
                      )}
                    </div>
                    {hasUpdate && row.draft && (
                      <div className="col-start-2 flex justify-end gap-2 max-[751px]:col-start-1 max-[751px]:justify-start">
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          data-testid={`translation-review-discard-${row.uiStringId}`}
                          disabled={discardState[row.uiStringId] === 'pending'}
                          loading={discardState[row.uiStringId] === 'pending'}
                          onClick={() => handleDiscard(row.uiStringId)}
                        >
                          {t('plugins.seams.translation.discard_suggestion', 'Discard suggestion')}
                        </Button>
                        {discardState[row.uiStringId] === 'failed' && (
                          <div
                            role="alert"
                            className="text-xs text-destructive"
                            data-testid={`translation-review-discard-error-${row.uiStringId}`}
                          >
                            {t(
                              'plugins.seams.translation.discard_failed',
                              'The suggestion was not discarded. Try again.'
                            )}
                          </div>
                        )}
                      </div>
                    )}
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
      )}

      <div className="flex justify-end border-t border-border px-6 py-4">
        <Button
          type="button"
          variant="outline"
          size="sm"
          data-testid="translation-review-modal-footer-close"
          onClick={(event) => requestClose(event.currentTarget)}
        >
          {t('common.close', 'Close')}
        </Button>
      </div>
    </dialog>
  )
}
