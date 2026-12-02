import { createApp } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import App from './App.vue'
import Home from './pages/Home.vue'
import Capture from './pages/Capture.vue'
import Query from './pages/Query.vue'
import Documents from './pages/Documents.vue'
import Namespaces from './pages/Namespaces.vue'
import PendingQueue from './pages/PendingQueue.vue'
import Jobs from './pages/Jobs.vue'
import Trash from './pages/Trash.vue'
import Account from './pages/Account.vue'
import { loadConfig, getConfig } from './config.js'
import auth, { authProvider } from './api/auth.js'
import { workspaceAction } from './utils/workspace.js'
import { landingRedirect, withoutSignin, wantsSignin, postLoginPath, isOAuthHash } from './utils/landing.js'

const routes = [
  { path: '/', component: Home },
  { path: '/capture', component: Capture },
  { path: '/query', component: Query },
  { path: '/documents', component: Documents },
  { path: '/namespaces', component: Namespaces },
  { path: '/pending', component: PendingQueue },
  { path: '/jobs', component: Jobs },
  { path: '/trash', component: Trash },
  { path: '/account', component: Account },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
})

// After this many failed sign-in attempts we stop redirecting to the Hosted UI
// (a valid Cognito session cookie makes each /authorize return instantly, so a
// persistent exchange failure / ?error would otherwise be a redirect storm).
const MAX_AUTH_ATTEMPTS = 2

// Signed in but no workspace yet (hosted deployments only; see
// utils/workspace.js): go to the account site instead of an app whose every
// data call would be refused. Returns true when it navigated away -- the
// caller then leaves the navigation pending while the page unloads.
async function leaveForAccountSite() {
  if (authProvider !== 'cognito') return false
  const action = await workspaceAction({ auth, getConfig })
  if (action?.type === 'redirect') {
    // replace, not assign: Back from the account site shouldn't land on a
    // page that immediately redirects again.
    window.location.replace(action.url)
    return true
  }
  if (action?.type === 'relogin') return !!(await auth.login())
  return false
}

// Auth guard - only enforced when auth provider is configured (not 'none')
router.beforeEach(async (to, from, next) => {
  // OAuth callback: complete the code exchange (or capture an ?error), then
  // strip the oauth params from the URL THROUGH the router. Key off to.query,
  // not window.location: the router resolves `to` before guards run and would
  // otherwise re-insert ?code=... after next(), leaving the code in history
  // (a spurious state-mismatch on the next reload).
  if (authProvider === 'cognito' && (to.query.code || to.query.error)) {
    const ok = await auth.handleCallback()
    // eslint-disable-next-line no-unused-vars
    const { code, state, error, error_description, ...rest } = to.query
    if (ok) {
      sessionStorage.removeItem('stache_auth_attempts')
      if (await leaveForAccountSite()) return
      const dest = sessionStorage.getItem('stache_post_login')
      sessionStorage.removeItem('stache_post_login')
      return next(dest && dest !== to.fullPath ? dest : { path: to.path, query: rest, replace: true })
    }
    return next({ path: to.path, query: rest, replace: true })
  }

  // Skip auth check if provider is 'none' (local dev)
  if (authProvider === 'none') return next()

  if (auth.isAuthenticated()) {
    sessionStorage.removeItem('stache_auth_attempts')
    if (await leaveForAccountSite()) return
    return next()
  }

  // Session expired but a refresh token is on hand -> renew silently
  // (single-flight in auth.js) rather than full-redirecting to the Hosted UI.
  if (auth.canRefresh?.()) {
    await auth.refresh()
    if (auth.isAuthenticated()) {
      sessionStorage.removeItem('stache_auth_attempts')
      if (await leaveForAccountSite()) return
      return next()
    }
  }

  // Not authenticated. Circuit breaker: after repeated failures, render the app
  // unauthenticated instead of looping back to the Hosted UI. Resets on a
  // successful sign-in; the counter is in sessionStorage, so it survives a
  // reload but not closing the tab.
  const attempts = parseInt(sessionStorage.getItem('stache_auth_attempts') || '0', 10)

  // Where to come back to after sign-in (minus the ?signin marker). Saved
  // before any trip to the landing page so a deep link survives it.
  try {
    const hash = isOAuthHash(to.hash) ? '' : to.hash
    const path = router.resolve({ path: to.path, query: withoutSignin(to.query), hash }).fullPath
    sessionStorage.setItem('stache_post_login', postLoginPath(path, sessionStorage.getItem('stache_post_login')))
  } catch { /* ignore */ }

  // Hosted deployments with LANDING_URL: a signed-out visitor sees the landing
  // page, not a bare sign-in screen (utils/landing.js). replace, not assign, so
  // Back from the landing page doesn't bounce straight back to it.
  if (authProvider === 'cognito') {
    const landing = landingRedirect({
      getConfig,
      query: to.query,
      hash: window.location.hash,
      attempts,
      canRefresh: !!auth.canRefresh?.(),
      origin: window.location.origin,
    })
    if (landing) {
      window.location.replace(landing)
      return
    }
  }

  if (attempts >= MAX_AUTH_ATTEMPTS) {
    console.error('Sign-in failed repeatedly; not retrying. Use the Login button to try again.')
    return next()
  }
  sessionStorage.setItem('stache_auth_attempts', String(attempts + 1))
  // login() returns true when it initiated a redirect; if it bailed (not
  // configured, no crypto.subtle, prompt cancelled), render the app rather than
  // hang the never-settling navigation (a blank page under the deferred mount).
  // Arriving from the landing page's link: replace the /?signin=1 entry so Back from
  // the Hosted UI returns to the landing page rather than re-triggering sign-in.
  if (!(await auth.login({ replace: wantsSignin(to.query) }))) return next()
})

// Initialize app after runtime config is loaded (API_URL etc. come from
// /config.json via getConfig; auth config comes from build-time VITE_* env).
async function init() {
  await loadConfig()

  const app = createApp(App)

  // Global error handler to prevent blank screens
  app.config.errorHandler = (err, instance, info) => {
    console.error('Vue Error:', err)
    console.error('Component:', instance)
    console.error('Info:', info)
  }

  // Handle unhandled promise rejections
  window.addEventListener('unhandledrejection', (event) => {
    console.error('Unhandled Promise Rejection:', event.reason)
  })

  app.use(router)
  // Mount only after the initial navigation (and any code exchange) resolves, so
  // components outside <router-view> (the header AuthStatus) don't render in a
  // stale unauthenticated state right after login. If the guard triggers a login
  // redirect, isReady never resolves and the page is unloading anyway.
  await router.isReady()
  app.mount('#app')
}

init().catch(err => {
  console.error('Failed to initialize app:', err)
  // Show error to user
  document.getElementById('app').innerHTML = `
    <div style="padding: 20px; color: red;">
      <h2>Failed to initialize application</h2>
      <pre>${err.message}</pre>
    </div>
  `
})
