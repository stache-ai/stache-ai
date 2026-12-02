import { describe, it, expect } from 'vitest'
import { landingRedirect, withoutSignin } from './landing.js'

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
