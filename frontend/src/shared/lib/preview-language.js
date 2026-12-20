// Preview-language mode decision (I18N-07, D-15/D-16).
//
// `previewLang` is Layout-level client state: it survives in-app navigation and
// may therefore point at a language that has just become the schema's default or
// was deactivated in the meantime. This pure predicate answers one question —
// which editing mode does the current pair (preview value, fresh schema data)
// allow? — so the Sidebar reset effect and the browse page read the same truth.
//
// States:
// - `default`: preview mode is off. Editable. `reason` says why the value was
//   dropped: `none` (no preview set), `unknown` (code not in the schema's
//   languages at all), `inactive` (entry exists but is not active) or
//   `became_default` (the preview code is the schema's current default).
// - `pending`: the inputs needed for the decision are not loaded yet. Consumers
//   fail closed (stay locked), never reset, and re-evaluate when data arrives.
//   `reason` is `languages_loading` or `default_language_unknown`.
// - `preview`: the code is an active, non-default target of this schema.
//   `reason` is null.
//
// React-free and dependency-free so `node --test` runs it without a bundler.

export function decidePreviewMode({ previewLang, defaultLanguageCode, schemaLanguages } = {}) {
  if (!previewLang) return { state: 'default', reason: 'none' }

  // A non-array input counts as an empty list: the languages are still loading.
  const raw = Array.isArray(schemaLanguages) ? schemaLanguages : []
  const active = raw.filter((language) => language && language.is_active === true)
  if (active.length === 0) return { state: 'pending', reason: 'languages_loading' }

  const entry = raw.find((language) => language && language.code === previewLang)
  // The code is a member of the schema's languages but no longer active.
  if (entry && entry.is_active !== true) return { state: 'default', reason: 'inactive' }
  // The code belongs to no language of this schema.
  if (!entry) return { state: 'default', reason: 'unknown' }

  if (!defaultLanguageCode) return { state: 'pending', reason: 'default_language_unknown' }
  if (previewLang === defaultLanguageCode) return { state: 'default', reason: 'became_default' }

  return { state: 'preview', reason: null }
}
