import { useTranslation } from 'react-i18next'
import { interpolateDefault } from '../lib/i18n-defaults'
import { Button } from '../components/Button'
import { usePluginSections, usePluginText } from './PluginProvider'
import { PluginSlotBoundary, PluginSlotErrorRow } from './PluginSlotBoundary'

// One shared region/frame pair for every section host (object detail, schema
// settings, object type settings). With zero contributions the region renders
// nothing at all, so a host page stays pixel-identical when no plugin
// contributes (S1, D-01/D-02).
export function PluginSectionRegion({
  family,
  headingLevel = 'h3',
  gapClass = 'space-y-4',
  componentProps = {},
  presenceContext,
  entries,
}) {
  const { t } = useTranslation()
  // The hook stays unconditional (rules of hooks). A caller that already split
  // its entries per presentation passes the inline subset; the family is then
  // null so the family's presence predicates are not evaluated a second time —
  // a second evaluation would fire the same plugin request twice.
  const hookSections = usePluginSections(Array.isArray(entries) ? null : family, presenceContext)
  const sections = Array.isArray(entries) ? entries : hookSections

  if (sections.length === 0) return null

  return (
    <section
      aria-label={t('plugins.sections.region_label', 'Plugin extensions')}
      className={gapClass}
      data-testid={'plugin-section-region-' + family}
    >
      {sections.map((entry) => (
        <PluginSectionFrame
          key={`${entry.pluginName}:${entry.id}`}
          family={family}
          entry={entry}
          headingLevel={headingLevel}
          componentProps={componentProps}
        />
      ))}
    </section>
  )
}

// A plugin tab's content. The tab strip owns the label, the card and the
// heading, so this draws none of them; it only keeps a broken plugin from
// taking the page down with it. The host mounts it while the tab is active, so
// a closed tab starts no request.
export function PluginTabPanel({ entry, componentProps = {} }) {
  const slot = 'schemaSettingsSections:' + entry.id
  const Component = entry.component

  return (
    <PluginSlotBoundary
      key={entry.pluginName + ':' + entry.id}
      slot={slot}
      pluginName={entry.pluginName}
      fallback={<PluginSlotErrorRow slot={slot} />}
    >
      <Component {...componentProps} />
    </PluginSlotBoundary>
  )
}

function PluginSectionFrame({ family, entry, headingLevel, componentProps }) {
  const { t } = useTranslation()
  const pluginText = usePluginText()
  const Heading = headingLevel
  const slot = family + ':' + entry.id
  const Component = entry.component
  // User decision 2026-10-11: the schema settings region renders no attribution
  // line. The override is scoped to this family ONLY — every other section
  // family keeps its current frame and the shared provided_by key.
  const showAttribution = family !== 'schemaSettingsSections'

  return (
    <div
      className="rounded-lg border bg-card p-6 space-y-3"
      data-testid={'plugin-section-' + entry.pluginName + '-' + entry.id}
    >
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <Heading className="text-lg font-semibold break-words">
          {pluginText(entry.pluginName, entry.labelKey, entry.label)}
        </Heading>
        {showAttribution && (
          <p className="text-xs text-muted-foreground" data-testid="plugin-section-attribution">
            {interpolateDefault(
              t('plugins.sections.provided_by', 'Provided by plugin "{{plugin}}"'),
              { plugin: entry.pluginName }
            )}
          </p>
        )}
      </div>
      <PluginSlotBoundary
        key={entry.pluginName + ':' + entry.id}
        slot={slot}
        pluginName={entry.pluginName}
        fallback={<PluginSlotErrorRow slot={slot} />}
      >
        <Component {...componentProps} />
      </PluginSlotBoundary>
    </div>
  )
}

// D-03: the launcher is drawn entirely by the host from the entry's label and
// permission. No plugin-supplied icon, status or hint; with zero on-demand
// entries the row renders nothing, so a 1.0.2-shaped surface is unchanged.
export function PluginSectionLaunchers({ entries, openSectionKey, onToggle }) {
  const { t } = useTranslation()
  const pluginText = usePluginText()

  if (!Array.isArray(entries) || entries.length === 0) return null

  return (
    <div
      role="group"
      aria-label={t('plugins.sections.launcher_group_label', 'Plugin sections')}
      className="flex flex-wrap items-center gap-2"
      data-testid="plugin-section-launchers"
    >
      {entries.map((entry) => {
        const key = entry.pluginName + ':' + entry.id
        const open = openSectionKey === key
        const launcherId = 'plugin-section-launcher-' + entry.pluginName + '-' + entry.id
        const panelId = 'plugin-section-panel-' + entry.pluginName + '-' + entry.id
        return (
          <Button
            key={key}
            id={launcherId}
            type="button"
            variant="outline"
            size="sm"
            leftIcon={open ? 'chevron-down' : 'chevron-right'}
            className={open ? 'bg-accent text-accent-foreground' : undefined}
            aria-expanded={open}
            aria-controls={open ? panelId : undefined}
            title={interpolateDefault(
              t('plugins.sections.provided_by', 'Provided by plugin "{{plugin}}"'),
              { plugin: entry.pluginName }
            )}
            data-testid={launcherId}
            data-open={open ? 'true' : 'false'}
            onClick={() => onToggle(key)}
          >
            <span className="block max-w-[16rem] truncate">
              {pluginText(entry.pluginName, entry.labelKey, entry.label)}
            </span>
          </Button>
        )
      })}
    </div>
  )
}

// The opened on-demand section: the familiar plugin section card plus a close
// button and an Escape handler. The component mounts only while open, so a
// closed section starts no request (D-03/D-11).
export function OnDemandSectionFrame({
  entry,
  headingLevel = 'h3',
  componentProps = {},
  onClose,
}) {
  const { t } = useTranslation()
  const pluginText = usePluginText()
  const Heading = headingLevel
  const panelId = 'plugin-section-panel-' + entry.pluginName + '-' + entry.id
  const headingId = panelId + '-heading'
  const label = pluginText(entry.pluginName, entry.labelKey, entry.label)
  const Component = entry.component

  // The close button and Escape both return focus to the launcher by its stable
  // DOM id before the section unmounts (Accessibility Contract).
  const closeAndRestoreFocus = () => {
    document
      .getElementById('plugin-section-launcher-' + entry.pluginName + '-' + entry.id)
      ?.focus()
    onClose?.()
  }

  // onKeyDown on the section, not window: an Escape already consumed by plugin
  // content (a select, a plugin-local overlay) must not close the section.
  const handleKeyDown = (event) => {
    if (event.key === 'Escape' && !event.defaultPrevented) closeAndRestoreFocus()
  }

  return (
    <section
      id={panelId}
      aria-labelledby={headingId}
      className="rounded-lg border bg-card p-6 space-y-3 animate-page-in min-w-0"
      data-testid={'plugin-section-' + entry.pluginName + '-' + entry.id}
      data-presentation="on-demand"
      onKeyDown={handleKeyDown}
    >
      <div className="flex items-start justify-between gap-4">
        <div className="min-w-0 flex flex-wrap items-baseline gap-x-4 gap-y-1">
          <Heading id={headingId} className="text-lg font-semibold break-words">
            {label}
          </Heading>
          <p className="text-xs text-muted-foreground" data-testid="plugin-section-attribution">
            {interpolateDefault(
              t('plugins.sections.provided_by', 'Provided by plugin "{{plugin}}"'),
              { plugin: entry.pluginName }
            )}
          </p>
        </div>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="h-8 w-8 shrink-0"
          leftIcon="x"
          aria-label={interpolateDefault(
            t('plugins.sections.close_named', 'Close {{label}}'),
            { label }
          )}
          data-testid={'plugin-section-close-' + entry.pluginName + '-' + entry.id}
          onClick={closeAndRestoreFocus}
        />
      </div>
      <div className="min-w-0">
        <PluginSlotBoundary
          key={entry.pluginName + ':' + entry.id}
          slot={'objectDetailSections:' + entry.id}
          pluginName={entry.pluginName}
          fallback={
            <p
              role="status"
              className="text-sm text-muted-foreground"
              data-testid={'plugin-slot-error-objectDetailSections:' + entry.id}
            >
              {interpolateDefault(
                t(
                  'plugins.sections.on_demand_failed',
                  '{{label}} could not be loaded. Close the section and open it again. If it keeps failing, an administrator can check the plugin under Plugins.'
                ),
                { label }
              )}
            </p>
          }
        >
          <Component {...componentProps} />
        </PluginSlotBoundary>
      </div>
    </section>
  )
}