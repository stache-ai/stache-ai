import { describe, it, expect } from 'vitest'
import { landingRedirect, withoutSignin, postLoginPath, isOAuthHash } from './landing.js'

const LANDING = 'https://www.example.com/'
const cfg = (c) => (k) => c[k] ?? ''

describe('landingRedirect', () => {
  it('sends a signed-out first visit to LANDING_URL', () => {
    expect(landingRedirect({ getConfig: cfg({ LANDING_URL: LANDING }) })).toBe(LANDING)
  })

  it('is off when LANDING_URL is unset or not https (self-hosted default)', () => {
    expect(landingRedirect({ getConfig: cfg({}) })).toBeNull()
    expect(landingRedirect({ getConfig: cfg({ LANDING_URL: 'http://www.example.com/' }) })).toBeNull()
    expect(landingRedirect({ getConfig: cfg({ LANDING_URL: 'javascript:alert(1)' }) })).toBeNull()
    expect(landingRedirect({ getConfig: cfg({ LANDING_URL: '/home' }) })).toBeNull()
  })

  it.each([{ signin: '1' }, { signin: '' }, { signin: null }])('goes to sign-in when asked (%o)', (query) => {
    expect(landingRedirect({ getConfig: cfg({ LANDING_URL: LANDING }), query })).toBeNull()
  })

  it('goes to sign-in when one is already under way in this tab (no loop)', () => {
    expect(landingRedirect({ getConfig: cfg({ LANDING_URL: LANDING }), attempts: 1 })).toBeNull()
  })

  it('ignores unrelated query parameters', () => {
    expect(landingRedirect({ getConfig: cfg({ LANDING_URL: LANDING }), query: { q: 'x' } })).toBe(LANDING)
  })
})

describe('withoutSignin', () => {
  it('drops only the sign-in marker', () => {
    expect(withoutSignin({ signin: '1', q: 'x' })).toEqual({ q: 'x' })
    expect(withoutSignin({})).toEqual({})
  })
})

describe('landingRedirect (review cases)', () => {
  const getConfig = cfg({ LANDING_URL: LANDING })
  it('keeps a user with a refresh token on hand (transient refresh failure)', () => {
    expect(landingRedirect({ getConfig, canRefresh: true })).toBeNull()
  })
  it.each(['#id_token=a&access_token=b', '#access_token=b', '#error=access_denied', '#x=1&id_token=a'])(
    'signs in when an OAuth response is in the hash (%s)', (hash) => {
      expect(landingRedirect({ getConfig, hash })).toBeNull()
    })
  it('ignores an ordinary hash', () => {
    expect(landingRedirect({ getConfig, hash: '#section' })).toBe(LANDING)
  })
  it('never redirects to its own origin (would reload forever)', () => {
    expect(landingRedirect({ getConfig, origin: 'https://www.example.com' })).toBeNull()
    expect(landingRedirect({ getConfig, origin: 'https://app.example.com' })).toBe(LANDING)
  })
})

describe('postLoginPath', () => {
  it('keeps a deep link saved before the landing-page trip', () => {
    expect(postLoginPath('/', '/query?q=x')).toBe('/query?q=x')
  })
  it('uses the current path otherwise', () => {
    expect(postLoginPath('/documents', '/query?q=x')).toBe('/documents')
    expect(postLoginPath('/', null)).toBe('/')
  })
  it('never keeps a protocol-relative value', () => {
    expect(postLoginPath('/', '//evil.example.com')).toBe('/')
    expect(postLoginPath('/', 'https://evil.example.com')).toBe('/')
  })
})

describe('isOAuthHash', () => {
  it('spots implicit-flow responses only', () => {
    expect(isOAuthHash('#id_token=a')).toBe(true)
    expect(isOAuthHash('#section')).toBe(false)
    expect(isOAuthHash('')).toBe(false)
  })
})
