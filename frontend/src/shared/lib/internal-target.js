// The per-endpoint waiver of the outbound address check (SESS-07). Only the
// JSON boolean `true` counts server-side, so the flag is written as `true` or
// removed, never as `false` or a string.
export const ALLOW_INTERNAL_TARGET_KEY = 'allow_internal_target'

export function readInternalTargetFlag(config) {
  return config?.[ALLOW_INTERNAL_TARGET_KEY] === true
}

export function withInternalTargetFlag(config, allow) {
  const next = { ...(config ?? {}) }
  if (allow) next[ALLOW_INTERNAL_TARGET_KEY] = true
  else delete next[ALLOW_INTERNAL_TARGET_KEY]
  return next
}

// Mirrors the server's endpoint comparison (Core endpoint_url, plugin
// normalize_url): scheme/host case, trailing slashes, blanks and the fragment
// are cosmetic and do not change the endpoint.
export function canonicalEndpointUrl(url) {
  const text = String(url ?? '').trim()
  if (!text) return ''
  try {
    const parsed = new URL(text)
    return `${parsed.protocol}//${parsed.host}${parsed.pathname.replace(/\/+$/, '')}${parsed.search}`
  } catch {
    return text
  }
}

// A stored waiver cannot be removed while the URL stays the same: the server
// re-checks that URL without the waiver and refuses an internal address. A
// blank draft URL is not sent, so the server keeps the stored one as well.
export function isInternalTargetLocked({ persistedConfig, persistedUrl, draftUrl } = {}) {
  if (!readInternalTargetFlag(persistedConfig)) return false
  const sent = canonicalEndpointUrl(draftUrl)
  return sent === '' || sent === canonicalEndpointUrl(persistedUrl)
}
