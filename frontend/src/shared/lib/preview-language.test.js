import { describe, it } from 'node:test'
import assert from 'node:assert/strict'

import { decidePreviewMode } from './preview-language.js'

// A schema that has English as default and German as an active target.
const languages = [
  { code: 'en', is_active: true },
  { code: 'de', is_active: true },
]

describe('decidePreviewMode', () => {
  it('returns default/none when no preview language is set', () => {
    const decision = decidePreviewMode({ previewLang: null, defaultLanguageCode: 'en', schemaLanguages: languages })
    assert.deepEqual(decision, { state: 'default', reason: 'none' })
  })

  it('treats an empty-string preview as no preview', () => {
    const decision = decidePreviewMode({ previewLang: '', defaultLanguageCode: 'en', schemaLanguages: languages })
    assert.deepEqual(decision, { state: 'default', reason: 'none' })
  })

  it('returns default/became_default when the preview code is the current default', () => {
    const decision = decidePreviewMode({ previewLang: 'de', defaultLanguageCode: 'de', schemaLanguages: languages })
    assert.deepEqual(decision, { state: 'default', reason: 'became_default' })
  })

  it('returns default/unknown for a code that belongs to no schema language', () => {
    const decision = decidePreviewMode({ previewLang: 'zz', defaultLanguageCode: 'en', schemaLanguages: languages })
    assert.deepEqual(decision, { state: 'default', reason: 'unknown' })
  })

  it('returns default/inactive for a member entry that is not active', () => {
    const decision = decidePreviewMode({
      previewLang: 'de',
      defaultLanguageCode: 'en',
      schemaLanguages: [
        { code: 'en', is_active: true },
        { code: 'de', is_active: false },
      ],
    })
    assert.deepEqual(decision, { state: 'default', reason: 'inactive' })
  })

  it('returns preview for an active, non-default target', () => {
    const decision = decidePreviewMode({ previewLang: 'de', defaultLanguageCode: 'en', schemaLanguages: languages })
    assert.deepEqual(decision, { state: 'preview', reason: null })
  })

  it('returns pending/languages_loading while the language list is empty', () => {
    const decision = decidePreviewMode({ previewLang: 'de', defaultLanguageCode: 'en', schemaLanguages: [] })
    assert.deepEqual(decision, { state: 'pending', reason: 'languages_loading' })
  })

  it('returns pending/languages_loading for a non-array language list', () => {
    const decision = decidePreviewMode({ previewLang: 'de', defaultLanguageCode: 'en', schemaLanguages: undefined })
    assert.deepEqual(decision, { state: 'pending', reason: 'languages_loading' })
  })

  it('returns pending/default_language_unknown while the default code is missing', () => {
    const decision = decidePreviewMode({ previewLang: 'de', defaultLanguageCode: null, schemaLanguages: languages })
    assert.deepEqual(decision, { state: 'pending', reason: 'default_language_unknown' })
  })

  it('returns pending/default_language_unknown for an empty default code', () => {
    const decision = decidePreviewMode({ previewLang: 'de', defaultLanguageCode: '', schemaLanguages: languages })
    assert.deepEqual(decision, { state: 'pending', reason: 'default_language_unknown' })
  })

  it('does not treat an inactive-only list as inactive while it is the loading shape', () => {
    // All entries inactive => the active list is empty => pending, never a reset.
    const decision = decidePreviewMode({
      previewLang: 'de',
      defaultLanguageCode: 'en',
      schemaLanguages: [{ code: 'de', is_active: false }],
    })
    assert.deepEqual(decision, { state: 'pending', reason: 'languages_loading' })
  })
})
