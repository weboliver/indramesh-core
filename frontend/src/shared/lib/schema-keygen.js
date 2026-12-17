// Mirrors backend `schema_name_to_slug`: the key generator a schema gets when
// none is chosen at creation.
export function schemaNameToKeygen(name) {
  const slug = String(name ?? '')
    .toLowerCase()
    .replaceAll(' ', '-')
    .replace(/[^a-z0-9-]/g, '-')
    .replace(/^-+|-+$/g, '')
  return slug || 'schema'
}

// The request field: a trimmed chosen value, or undefined so the server derives it.
export function chosenKeygen(value) {
  const trimmed = String(value ?? '').trim()
  return trimmed ? trimmed : undefined
}
