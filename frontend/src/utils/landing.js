/**
 * Signed-out visitors on hosted deployments.
 *
 * With LANDING_URL (an https URL) in /config.json, a visitor who isn't signed
 * in -- and has no session to refresh -- is sent to that page (e.g. a
 * marketing / sign-up site) instead of straight to the sign-in screen. Unset
 * (the self-hosted default) keeps the old behaviour: go straight to sign-in.
 *
 * These still go straight to sign-in, so the landing page can link back here
 * without a loop and nobody signed in is thrown out:
 *   - a `signin` query parameter (the landing page's "Log in" link),
 *   - a sign-in already under way in this tab (the guard's attempt counter),
 *     e.g. coming back from the Hosted UI with an error,
 *   - an OAuth response in the hash (another SPA on this origin, e.g. /graph/,
 *     signed in with the implicit flow and returned to the root),
 *   - a refresh token still on hand (a refresh that failed transiently --
 *     the session isn't over, so don't eject the user to a marketing page),
 *   - a LANDING_URL on this app's own origin (it would reload forever).
 */
import { accountUrl as httpsUrl } from './workspace.js'

export const SIGNIN_PARAM = 'signin'

const OAUTH_HASH_RE = /(^#|&)(id_token|access_token|error)=/

/** True for an OAuth implicit-flow response hash (never worth keeping). */
export function isOAuthHash(hash) {
  return OAUTH_HASH_RE.test(hash || '')
}

export function wantsSignin(query = {}) {
  return Object.prototype.hasOwnProperty.call(query, SIGNIN_PARAM)
}

/** The landing URL to send a signed-out visitor to, or null to sign in. */
export function landingRedirect({ getConfig, query = {}, hash = '', attempts = 0, canRefresh = false, origin = '' }) {
  const target = httpsUrl(getConfig('LANDING_URL'))
  if (!target) return null
  if (wantsSignin(query) || attempts > 0 || canRefresh) return null
  if (isOAuthHash(hash)) return null
  if (origin && new URL(target).origin === origin) return null
  return target
}

/**
 * Where to return after sign-in. A bare `/` (the landing page's link) doesn't
 * overwrite a deeper destination saved when the visitor was sent away, so a
 * signed-out deep link survives the trip through the landing page.
 */
export function postLoginPath(fullPath, existing) {
  if (fullPath === '/' && existing && existing.startsWith('/') && !existing.startsWith('//')) return existing
  return fullPath
}

/** `query` without the sign-in marker (kept out of the post-login URL). */
export function withoutSignin(query = {}) {
  // eslint-disable-next-line no-unused-vars
  const { [SIGNIN_PARAM]: _, ...rest } = query
  return rest
}
