import { describe, it, expect, vi, beforeEach } from 'vitest'
import { tokenClaims, lacksWorkspace, accountUrl, workspaceAction, RETURN_WINDOW_MS, _resetForTests } from './workspace.js'

const b64url = (obj) =>
  btoa(String.fromCharCode(...new TextEncoder().encode(JSON.stringify(obj))))
    .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
const jwt = (claims) => `h.${b64url(claims)}.s`

const CLAIM = 'custom:tenant_id'
const URL_ = 'https://account.example.com/dashboard'

function memStorage() {
  const m = new Map()
  return { getItem: (k) => m.get(k) ?? null, setItem: (k, v) => m.set(k, v), removeItem: (k) => m.delete(k) }
}

function setup({ token, refreshed, canRefresh = true, config = {} }) {
  let current = token
  const auth = {
    getToken: () => current,
    canRefresh: () => canRefresh,
    refresh: vi.fn(async () => { if (refreshed !== undefined) current = refreshed; return true }),
  }
  const cfg = { WORKSPACE_CLAIM: CLAIM, ACCOUNT_URL: URL_, ...config }
  return { auth, getConfig: (k) => cfg[k] ?? '', storage: memStorage() }
}

describe('tokenClaims', () => {
  it('decodes base64url payloads, including non-ASCII', () => {
    expect(tokenClaims(jwt({ name: 'Zoë ~?>' }))).toEqual({ name: 'Zoë ~?>' })
  })
  it.each([null, '', 'nodots', 'a.!!!.c', 'a.bnVsbA.c'])('returns null for %s', (t) => {
    expect(tokenClaims(t)).toBeNull()
  })
})

describe('lacksWorkspace', () => {
  it('is true only for a decodable token without a non-empty claim', () => {
    expect(lacksWorkspace(jwt({ sub: 'x' }), CLAIM)).toBe(true)
    expect(lacksWorkspace(jwt({ [CLAIM]: '  ' }), CLAIM)).toBe(true)
    expect(lacksWorkspace(jwt({ [CLAIM]: 't-1' }), CLAIM)).toBe(false)
    expect(lacksWorkspace('garbage', CLAIM)).toBe(false)
    expect(lacksWorkspace(jwt({ sub: 'x' }), '')).toBe(false)
  })
})

describe('accountUrl', () => {
  it('accepts only absolute https URLs', () => {
    expect(accountUrl(URL_)).toBe(URL_)
    expect(accountUrl('http://account.example.com')).toBeNull()
    expect(accountUrl('javascript:alert(1)')).toBeNull()
    expect(accountUrl('/dashboard')).toBeNull()
    expect(accountUrl('')).toBeNull()
  })
})

const NOW = 1_800_000_000_000
const OLD = { iat: NOW / 1000 - 3600 } // issued an hour ago
const FRESH = { iat: NOW / 1000 - 5 } // just issued (callback path)
const REDIRECT = { type: 'redirect', url: URL_ }

describe('workspaceAction', () => {
  beforeEach(() => _resetForTests())
  const run = (s, now = NOW) => workspaceAction({ ...s, now })

  it('does nothing unless both WORKSPACE_CLAIM and ACCOUNT_URL are set', async () => {
    for (const config of [{ WORKSPACE_CLAIM: '' }, { ACCOUNT_URL: '' }, { ACCOUNT_URL: 'http://x' }]) {
      const s = setup({ token: jwt({ sub: 'x', ...OLD }), config })
      expect(await run(s)).toBeNull()
      expect(s.auth.refresh).not.toHaveBeenCalled()
    }
  })

  it('stays in the app when the token names a workspace', async () => {
    const s = setup({ token: jwt({ [CLAIM]: 't-1', ...OLD }) })
    expect(await run(s)).toBeNull()
    expect(s.auth.refresh).not.toHaveBeenCalled()
  })

  it('refreshes an older token first: a workspace created since sign-in keeps the user in', async () => {
    const s = setup({ token: jwt({ sub: 'x', ...OLD }), refreshed: jwt({ [CLAIM]: 't-new', ...FRESH }) })
    expect(await run(s)).toBeNull()
    expect(s.auth.refresh).toHaveBeenCalledOnce()
  })

  it('does not refresh a token that was just issued', async () => {
    const s = setup({ token: jwt({ sub: 'x', ...FRESH }) })
    expect(await run(s)).toEqual(REDIRECT)
    expect(s.auth.refresh).not.toHaveBeenCalled()
  })

  it('sends a user with no workspace to the account site', async () => {
    expect(await run(setup({ token: jwt({ sub: 'x', ...OLD }) }))).toEqual(REDIRECT)
    expect(await run(setup({ token: jwt({ sub: 'x', ...OLD }), canRefresh: false }))).toEqual(REDIRECT)
  })

  it('back without a workspace: re-authenticate once, then let them in, never loop', async () => {
    const s = setup({ token: jwt({ sub: 'x', ...FRESH }) })
    expect(await run(s)).toEqual(REDIRECT)
    expect(await run(s, NOW + 1000)).toEqual({ type: 'relogin' })
    expect(await run(s, NOW + 2000)).toBeNull()
    // settled: later route changes don't refresh again
    expect(await run(s, NOW + 3600_000)).toBeNull()
    expect(s.auth.refresh).not.toHaveBeenCalled()
  })

  it('starts over after the window: reloads later redirect again instead of the empty app', async () => {
    const s = setup({ token: jwt({ sub: 'x', ...FRESH }) })
    await run(s); await run(s, NOW + 1000); await run(s, NOW + 2000)
    _resetForTests() // a reload
    expect(await run(s, NOW + RETURN_WINDOW_MS + 5000)).toEqual(REDIRECT)
  })

  it('clears the window once the user has a workspace', async () => {
    const s = setup({ token: jwt({ sub: 'x', ...FRESH }) })
    await run(s)
    const ok = setup({ token: jwt({ [CLAIM]: 't-1', ...FRESH }) })
    ok.storage = s.storage
    await run(ok, NOW + 1000)
    _resetForTests()
    expect(await run(s, NOW + 2000)).toEqual(REDIRECT)
  })
})
