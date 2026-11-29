import { describe, it, expect } from 'vitest'
import { normalizeNamespaceId, namespaceCreatePlan, isAlreadyExists } from './namespaces.js'

describe('normalizeNamespaceId', () => {
  it('collapses empty and padded segments', () => {
    expect(normalizeNamespaceId(' mba//finance/ ')).toBe('mba/finance')
    expect(normalizeNamespaceId('/')).toBe('')
  })
})

describe('namespaceCreatePlan', () => {
  it('creates missing parents first and skips existing ones', () => {
    expect(namespaceCreatePlan('mba/finance/corporate', ['mba'])).toEqual([
      { id: 'mba/finance', name: 'finance', parent_id: 'mba' },
      { id: 'mba/finance/corporate', name: 'corporate', parent_id: 'mba/finance' },
    ])
  })

  it('creates a top-level namespace with no parent', () => {
    expect(namespaceCreatePlan('MBA-Leadership', [])).toEqual([
      { id: 'MBA-Leadership', name: 'MBA-Leadership', parent_id: null },
    ])
  })

  it('reuses an existing parent regardless of case', () => {
    expect(namespaceCreatePlan('Work/new', ['work'])).toEqual([
      { id: 'work/new', name: 'new', parent_id: 'work' },
    ])
  })

  it('is empty when everything exists', () => {
    expect(namespaceCreatePlan('notes', ['notes'])).toEqual([])
  })
})

describe('isAlreadyExists', () => {
  it('matches only the registry duplicate error', () => {
    expect(isAlreadyExists({ response: { status: 400, data: { detail: 'Namespace already exists: a' } } })).toBe(true)
    expect(isAlreadyExists({ response: { status: 400, data: { detail: 'Parent namespace not found: a' } } })).toBe(false)
    expect(isAlreadyExists({ response: { status: 403 } })).toBe(false)
  })
})
