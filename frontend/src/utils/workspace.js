/**
 * "Signed in but no workspace yet" handling for hosted deployments.
 *
 * A hosted deployment can stamp the user's workspace into the id token (e.g.
 * `custom:tenant_id`) and run a separate account site where new users request
 * access and create a workspace. When both are configured in /config.json:
 *
 *   WORKSPACE_CLAIM  id-token claim that names the user's workspace
 *   ACCOUNT_URL      https URL of the account site
 *
 * a signed-in user whose token lacks the claim is sent to ACCOUNT_URL instead
 * of an app whose every data call would be refused. Either key unset (the
 * self-hosted default) disables this entirely.
 */

/** Decode a JWT payload (base64url). Returns null if it isn't one. */
export function tokenClaims(token) {
  if (typeof token !== 'string') return null
  const part = token.split('.')[1]
  if (!part) return null
  try {
    const b64 = part.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(part.length / 4) * 4, '=')
    const json = decodeURIComponent(
      Array.from(atob(b64), (c) => '%' + c.charCodeAt(0).toString(16).padStart(2, '0')).join(''),
    )
    const claims = JSON.parse(json)
    return claims && typeof claims === 'object' ? claims : null
  } catch {
    return null
  }
}

/** True when `token` decodes and has no non-empty string `claim`. */
export function lacksWorkspace(token, claim) {
  if (!claim) return false
  const claims = tokenClaims(token)
  if (!claims) return false // can't tell -> don't redirect
  const value = claims[claim]
  return !(typeof value === 'string' && value.trim())
}

/** ACCOUNT_URL if it is an absolute https URL, else null. */
export function accountUrl(value) {
  if (typeof value !== 'string' || !value.trim()) return null
  try {
    const url = new URL(value.trim())
    return url.protocol === 'https:' ? url.toString() : null
  } catch {
    return null
  }
}

// Back on the app this soon after being sent to the account site still with
// no workspace = "came back without finishing". sessionStorage survives the
// cross-site round trip in the same tab.
const REDIRECT_KEY = 'stache_workspace_redirect_at'
const RELOGIN_KEY = 'stache_workspace_relogin_at'
export const RETURN_WINDOW_MS = 2 * 60 * 1000
// A token issued this recently already reflects current memberships.
const FRESH_MS = 60 * 1000

// The token last judged "let them in anyway" -- so a user who gave up at the
// account site isn't charged a refresh on every route change.
let settledToken = null
export function _resetForTests() { settledToken = null }

const readTs = (storage, key) => {
  try { return parseInt(storage.getItem(key) || '0', 10) || 0 } catch { return 0 }
}
const writeTs = (storage, key, value) => {
  try { storage.setItem(key, String(value)) } catch { /* ignore */ }
}
const clearTs = (storage) => {
  try { storage.removeItem(REDIRECT_KEY); storage.removeItem(RELOGIN_KEY) } catch { /* ignore */ }
}

/**
 * Decide what a signed-in user without a workspace should do next:
 *
 *   null                       carry on into the app
 *   { type: 'redirect', url }  go to the account site (location.replace)
 *   { type: 'relogin' }        start a fresh sign-in (auth.login())
 *
 * 1. Token names a workspace -> null.
 * 2. Token older than a minute -> refresh once first: a workspace created on
 *    the account site since sign-in shows up in the refreshed token.
 * 3. Not sent to the account site in the last two minutes -> redirect.
 * 4. Back within two minutes and still no workspace: the account site may be
 *    signed in as a different account (it can't clear this site's tokens), so
 *    re-authenticate once -- the Hosted UI session then hands over whichever
 *    account is signed in there. Again within the window -> give up (null)
 *    rather than loop; the next attempt after the window starts over.
 */
export async function workspaceAction({ auth, getConfig, storage = sessionStorage, now = Date.now() }) {
  const claim = (getConfig('WORKSPACE_CLAIM') || '').trim()
  const target = accountUrl(getConfig('ACCOUNT_URL'))
  if (!claim || !target) return null

  let token = auth.getToken()
  if (!lacksWorkspace(token, claim)) { clearTs(storage); return null }
  if (token === settledToken) return null

  const iat = Number(tokenClaims(token)?.iat) * 1000
  const fresh = Number.isFinite(iat) && now - iat < FRESH_MS
  if (!fresh && auth.canRefresh?.()) {
    await auth.refresh()
    token = auth.getToken()
    if (!lacksWorkspace(token, claim)) { clearTs(storage); return null }
  }

  if (now - readTs(storage, REDIRECT_KEY) >= RETURN_WINDOW_MS) {
    writeTs(storage, REDIRECT_KEY, now)
    return { type: 'redirect', url: target }
  }
  if (now - readTs(storage, RELOGIN_KEY) >= RETURN_WINDOW_MS) {
    writeTs(storage, RELOGIN_KEY, now)
    return { type: 'relogin' }
  }
  settledToken = token
  return null
}
