// Turning a typed "Create <name>" into registry writes.

// "a//b/ " -> "a/b": the registry and document ids must agree on one spelling.
export const normalizeNamespaceId = (raw) =>
  String(raw || '').split('/').map((part) => part.trim()).filter(Boolean).join('/')

// The typed id, with each leading segment spelled the way an existing
// namespace spells it: "Work/new" under an existing "work" is "work/new", not
// a second "Work" root.
export function canonicalId(raw, existingIds) {
  const byLower = new Map(existingIds.map((id) => [id.toLowerCase(), id]))
  const parts = normalizeNamespaceId(raw).split('/').filter(Boolean)
  let prefix = ''
  for (const part of parts) {
    const candidate = prefix ? `${prefix}/${part}` : part
    prefix = byLower.get(candidate.toLowerCase()) || candidate
  }
  return prefix
}

// The namespaces to create, parents first, skipping ones that already exist.
// Each entry is the payload for POST /api/namespaces.
export function namespaceCreatePlan(raw, existingIds) {
  const parts = canonicalId(raw, existingIds).split('/').filter(Boolean)
  const existing = new Set(existingIds)
  const plan = []
  for (let i = 0; i < parts.length; i++) {
    const id = parts.slice(0, i + 1).join('/')
    if (existing.has(id)) continue
    plan.push({ id, name: parts[i], parent_id: i ? parts.slice(0, i).join('/') : null })
  }
  return plan
}

// A concurrent create (another tab, a double click) is not a failure.
export const isAlreadyExists = (err) =>
  err?.response?.status === 400 && /already exists/i.test(String(err.response?.data?.detail || ''))
