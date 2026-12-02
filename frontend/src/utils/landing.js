/**
 * Signed-out visitors on hosted deployments.
 *
 * With LANDING_URL (an https URL) in /config.json, a visitor who isn't signed
 * in -- and has no session to refresh -- is sent to that page (e.g. a
 * marketing / sign-up site) instead of straight to the sign-in screen. Unset
 * (the self-hosted default) keeps the old behaviour: go straight to sign-in.
 *
 * Two things still go straight to sign-in, so the landing page can link back
 * here without a loop:
 *   - a `signin` query parameter (the landing page's "Open Stache" link), and
 *   - a sign-in already under way in this tab (the guard's attempt counter),
 *     e.g. coming back from the Hosted UI with an error.
 */
import { accountUrl as httpsUrl } from './workspace.js'

export const SIGNIN_PARAM = 'signin'

/** The landing URL to send a signed-out visitor to, or null to sign in. */
export function landingRedirect({ getConfig, query = {}, attempts = 0 }) {
  const target = httpsUrl(getConfig('LANDING_URL'))
  if (!target) return null
  if (Object.prototype.hasOwnProperty.call(query, SIGNIN_PARAM)) return null
  if (attempts > 0) return null
  return target
}

/** `query` without the sign-in marker (kept out of the post-login URL). */
export function withoutSignin(query = {}) {
  // eslint-disable-next-line no-unused-vars
  const { [SIGNIN_PARAM]: _, ...rest } = query
  return rest
}
