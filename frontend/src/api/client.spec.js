import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

// The account/usage route is served by the EXTENSION api, on a DIFFERENT host
// from API_URL. It was once fetched through the core client, which meant it
// 404'd for every user on every deployment -- the route existed and answered
// correctly, just not at the address the browser asked. No backend test can see
// that: only something that plays the role of the browser can. Hence this file.

const created = []
vi.mock('axios', () => {
  const make = (cfg) => {
    const inst = {
      defaults: cfg,
      get: vi.fn((url) => {
        if (typeof url === 'string' && url.includes('/original')) {
          return Promise.resolve({ data: { url: 'https://signed.example/download' } })
        }
        return Promise.resolve({ data: { plan: 'pro', usage: [] } })
      }),
      post: vi.fn(() => Promise.resolve({ data: {} })),
      patch: vi.fn(() => Promise.resolve({ data: {} })),
      delete: vi.fn(() => Promise.resolve({ data: {} })),
      interceptors: {
        request: { use: vi.fn() },
        response: { use: vi.fn() },
      },
    }
    created.push(inst)
    return inst
  }
  // `put` is the RAW axios call uploadViaPresign uses for the direct S3 PUT
  // (bypassing the created instance so no auth/baseURL applies).
  return { default: { create: vi.fn(make), put: vi.fn(() => Promise.resolve({ data: {} })) } }
})

vi.mock('./auth.js', () => ({
  getAuthHeader: () => ({ Authorization: 'Bearer test-token' }),
  authProvider: 'cognito',
  isAuthenticated: () => true,
  canRefresh: () => false,
  refresh: vi.fn(),
  login: vi.fn(),
}))

const config = {}
vi.mock('../config.js', () => ({
  getConfig: (key, fallback = '') => (key in config ? config[key] : fallback),
}))

const CORE = 'https://core.example.com/Prod'
const EXTENSION = 'https://extension.example.com/Prod'

describe('account usage client', () => {
  beforeEach(async () => {
    created.length = 0
    for (const k of Object.keys(config)) delete config[k]
    const client = await import('./client.js')
    client._resetClientsForTest()
  })

  it('sends /account/usage to the EXTENSION base url, not the core one', async () => {
    config.API_URL = CORE
    config.ENTERPRISE_API_URL = EXTENSION

    const { getAccountUsage } = await import('./client.js')
    await getAccountUsage()

    // Exactly one instance should have been asked for /account/usage, and its
    // baseURL must be the extension host. This is the regression: against the
    // old code the call went out on the CORE instance and 404'd in production.
    const callers = created.filter((i) => i.get.mock.calls.length > 0)
    expect(callers).toHaveLength(1)
    expect(callers[0].get).toHaveBeenCalledWith('/account/usage')
    expect(callers[0].defaults.baseURL).toBe(EXTENSION)
    expect(callers[0].defaults.baseURL).not.toBe(CORE)
  })

  it('attaches the auth interceptors to the extension client too', async () => {
    config.API_URL = CORE
    config.ENTERPRISE_API_URL = EXTENSION

    const { getAccountUsage } = await import('./client.js')
    await getAccountUsage()

    const caller = created.find((i) => i.get.mock.calls.length > 0)
    // Both request (JWT) and response (401 -> re-login) interceptors, exactly as
    // the core client gets -- the extension client must never drift from it.
    expect(caller.interceptors.request.use).toHaveBeenCalled()
    expect(caller.interceptors.response.use).toHaveBeenCalled()
  })

  it('degrades gracefully when the deployment has no extension api', async () => {
    config.API_URL = CORE
    // ENTERPRISE_API_URL deliberately absent -- a plain core-only install.

    const { getAccountUsage, hasExtensionApi } = await import('./client.js')
    expect(hasExtensionApi()).toBe(false)

    await expect(getAccountUsage()).rejects.toMatchObject({
      isExtensionUnavailable: true,
    })

    // Critically: it must NOT have fallen back to the core client and fired a
    // request that is guaranteed to 404.
    expect(created.every((i) => i.get.mock.calls.length === 0)).toBe(true)
  })

  it('reports the extension api as present when configured', async () => {
    config.API_URL = CORE
    config.ENTERPRISE_API_URL = EXTENSION
    const { hasExtensionApi } = await import('./client.js')
    expect(hasExtensionApi()).toBe(true)
  })
})

describe('getDocumentOriginalUrl', () => {
  beforeEach(async () => {
    created.length = 0
    for (const k of Object.keys(config)) delete config[k]
    const client = await import('./client.js')
    client._resetClientsForTest()
  })

  it('hits the core /original path and returns the presigned url', async () => {
    config.API_URL = CORE
    const { getDocumentOriginalUrl } = await import('./client.js')
    const url = await getDocumentOriginalUrl('doc-1', 'ns-a')

    const caller = created.find((i) => i.get.mock.calls.length > 0)
    expect(caller.defaults.baseURL).toBe(CORE)   // the CORE client, not the extension one
    const [path, cfg] = caller.get.mock.calls[0]
    expect(path).toBe('/api/documents/doc-1/original')
    expect(cfg).toEqual({ params: { namespace: 'ns-a' } })
    expect(url).toBe('https://signed.example/download')
  })

  it('returns null (no broken link) when the original is gone (404)', async () => {
    config.API_URL = CORE
    const { getDocumentOriginalUrl } = await import('./client.js')
    // Make the next GET 404.
    const client = await import('./client.js')
    const inst = created.find(Boolean) || null
    // Force a fresh client whose get rejects with a 404-shaped error.
    client._resetClientsForTest()
    created.length = 0
    const axios = (await import('axios')).default
    axios.create.mockImplementationOnce((cfg) => {
      const i = {
        defaults: cfg,
        get: vi.fn(() => Promise.reject(Object.assign(new Error('nf'), { status: 404 }))),
        post: vi.fn(), interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
      }
      created.push(i); return i
    })
    const url = await getDocumentOriginalUrl('missing', null)
    expect(url).toBeNull()
  })
})

describe('pollJob transient-failure tolerance', () => {
  // getJob reads the shared `client` (an axios instance created via
  // axios.create). We drive pollJob by scripting that instance's .get():
  // reject a few times (a transient blip during the ~10s ingest), then
  // resolve to a terminal job. pollJob must ride out the blips and RETURN the
  // successful job rather than throwing, since the upload actually succeeded.
  beforeEach(async () => {
    created.length = 0
    for (const k of Object.keys(config)) delete config[k]
    const client = await import('./client.js')
    client._resetClientsForTest()
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('tolerates a few consecutive poll failures then returns the done job', async () => {
    config.API_URL = CORE
    const axios = (await import('axios')).default
    let calls = 0
    axios.create.mockImplementationOnce((cfg) => {
      const i = {
        defaults: cfg,
        get: vi.fn(() => {
          calls += 1
          // Two transient failures, then a terminal success.
          if (calls <= 2) return Promise.reject(Object.assign(new Error('blip'), { status: 502 }))
          return Promise.resolve({ data: { job_id: 'j-1', status: 'done' } })
        }),
        post: vi.fn(),
        interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
      }
      created.push(i)
      return i
    })

    const { pollJob } = await import('./client.js')
    // Kick off the poll, then flush the backoff sleeps (fake timers) so the
    // scripted failures + success all play out.
    const p = pollJob('j-1', { interval: 10, maxInterval: 20 })
    await vi.runAllTimersAsync()
    const job = await p
    expect(job).toEqual({ job_id: 'j-1', status: 'done' })
    expect(calls).toBe(3)
  })

  it('throws once failures exceed maxConsecutiveErrors', async () => {
    config.API_URL = CORE
    const axios = (await import('axios')).default
    axios.create.mockImplementationOnce((cfg) => {
      const i = {
        defaults: cfg,
        get: vi.fn(() => Promise.reject(Object.assign(new Error('down'), { status: 503 }))),
        post: vi.fn(),
        interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
      }
      created.push(i)
      return i
    })

    const { pollJob } = await import('./client.js')
    // maxConsecutiveErrors: 1 -> the 2nd consecutive failure (exceeds 1) rethrows.
    const p = pollJob('j-1', { interval: 10, maxInterval: 20, maxConsecutiveErrors: 1 })
    const assertion = expect(p).rejects.toThrow('down')
    await vi.runAllTimersAsync()
    await assertion
  })
})

describe('uploadViaPresign progress reporting', () => {
  // Two phases feed one onProgress callback: the browser-side S3 transfer emits
  // {phase:'uploading', percent} from axios' onUploadProgress, then each job
  // poll emits {phase:'processing', percent: job.progress, status}. The presign
  // ticket (client.post) and the polls (client.get) share the created instance;
  // the direct S3 PUT is the RAW axios.put.
  beforeEach(async () => {
    created.length = 0
    for (const k of Object.keys(config)) delete config[k]
    const client = await import('./client.js')
    client._resetClientsForTest()
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('forwards S3 transfer bytes as uploading %, and job.progress as processing %', async () => {
    config.API_URL = CORE
    const axios = (await import('axios')).default

    let getCalls = 0
    axios.create.mockImplementationOnce((cfg) => {
      const i = {
        defaults: cfg,
        // submitIngest -> the presign ticket
        post: vi.fn(() => Promise.resolve({ data: {
          job_id: 'j-9',
          upload_url: 'https://s3.example/put',
          required_headers: { 'Content-Type': 'application/pdf' },
        } })),
        // getJob -> processing (progress 80), then terminal done (100)
        get: vi.fn(() => {
          getCalls += 1
          if (getCalls === 1) return Promise.resolve({ data: { status: 'processing', progress: 80 } })
          return Promise.resolve({ data: { status: 'done', progress: 100 } })
        }),
        interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
      }
      created.push(i)
      return i
    })

    // Drive axios' onUploadProgress with a byte event during the S3 PUT.
    axios.put.mockImplementationOnce((url, file, cfg) => {
      cfg.onUploadProgress?.({ loaded: 45, total: 100 })
      return Promise.resolve({})
    })

    const events = []
    const { uploadViaPresign } = await import('./client.js')
    const p = uploadViaPresign(new Blob(['x']), { onProgress: (e) => events.push(e) })
    await vi.runAllTimersAsync()
    const job = await p

    expect(job).toEqual({ status: 'done', progress: 100 })
    expect(events).toContainEqual({ phase: 'uploading', percent: 45 })
    expect(events).toContainEqual({ phase: 'processing', percent: 80, status: 'processing' })
    expect(events).toContainEqual({ phase: 'processing', percent: 100, status: 'done' })
  })

  it('does not emit an uploading event when the transfer total is unknown (guards divide-by-zero)', async () => {
    config.API_URL = CORE
    const axios = (await import('axios')).default

    axios.create.mockImplementationOnce((cfg) => {
      const i = {
        defaults: cfg,
        post: vi.fn(() => Promise.resolve({ data: {
          job_id: 'j-10', upload_url: 'https://s3.example/put', required_headers: {},
        } })),
        get: vi.fn(() => Promise.resolve({ data: { status: 'done', progress: 100 } })),
        interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
      }
      created.push(i)
      return i
    })

    axios.put.mockImplementationOnce((url, file, cfg) => {
      cfg.onUploadProgress?.({ loaded: 10, total: 0 })
      return Promise.resolve({})
    })

    const events = []
    const { uploadViaPresign } = await import('./client.js')
    const p = uploadViaPresign(new Blob(['x']), { onProgress: (e) => events.push(e) })
    await vi.runAllTimersAsync()
    await p

    expect(events.some((e) => e.phase === 'uploading')).toBe(false)
    expect(events).toContainEqual({ phase: 'processing', percent: 100, status: 'done' })
  })

  it('poll: false returns the queued job once the file is in S3, without polling', async () => {
    config.API_URL = CORE
    const axios = (await import('axios')).default
    const get = vi.fn()

    axios.create.mockImplementationOnce((cfg) => {
      const i = {
        defaults: cfg,
        post: vi.fn(() => Promise.resolve({ data: {
          job_id: 'j-11', upload_url: 'https://s3.example/put', required_headers: {},
        } })),
        get,
        interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
      }
      created.push(i)
      return i
    })
    axios.put.mockImplementationOnce(() => Promise.resolve({}))

    const { uploadViaPresign } = await import('./client.js')
    const job = await uploadViaPresign(new Blob(['x']), { poll: false })

    expect(job).toEqual({ job_id: 'j-11', status: 'queued' })
    expect(get).not.toHaveBeenCalled()
  })
})

describe('401 re-login circuit breaker', () => {
  beforeEach(async () => {
    created.length = 0
    for (const k of Object.keys(config)) delete config[k]
    sessionStorage.clear()
    const client = await import('./client.js')
    client._resetClientsForTest()
    const auth = await import('./auth.js')
    auth.login.mockClear()
  })

  it('allows one re-login, then refuses another within the window', async () => {
    const { shouldReloginOn401 } = await import('./client.js')
    const t = 1_000_000
    expect(shouldReloginOn401(t)).toBe(true)
    expect(shouldReloginOn401(t + 5_000)).toBe(false)
    // Window elapsed: a genuinely expired session can re-login again
    expect(shouldReloginOn401(t + 61_000)).toBe(true)
  })

  it('does not redirect on a 401 that follows a 401-triggered re-login', async () => {
    config.API_URL = CORE
    const client = await import('./client.js')
    const auth = await import('./auth.js')
    await client.checkHealth().catch(() => {})
    const onError = created[0].interceptors.response.use.mock.calls[0][1]
    const err401 = { response: { status: 401, data: { detail: 'token verification failed' } } }

    await onError(err401).catch(() => {})
    expect(auth.login).toHaveBeenCalledTimes(1)

    // Simulate the page coming back from the Hosted UI: fresh module state,
    // but sessionStorage remembers the re-login we just did.
    client._resetClientsForTest()
    created.length = 0
    await client.checkHealth().catch(() => {})
    const onError2 = created[0].interceptors.response.use.mock.calls[0][1]
    await onError2(err401).catch(() => {})
    expect(auth.login).toHaveBeenCalledTimes(1)
  })
})

describe('path-segment encoding of ids', () => {
  beforeEach(async () => {
    created.length = 0
    for (const k of Object.keys(config)) delete config[k]
    const client = await import('./client.js')
    client._resetClientsForTest()
  })

  // getDocumentById is fed straight from the ?doc= deep link: an unencoded
  // `../x` would resolve to a different API route.
  it('encodes a traversal-looking doc id in getDocumentById', async () => {
    config.API_URL = CORE
    const { getDocumentById } = await import('./client.js')
    await getDocumentById('../x', 'ns-a')
    const caller = created.find((i) => i.get.mock.calls.length > 0)
    expect(caller.get.mock.calls[0][0]).toBe('/api/documents/id/..%2Fx')
  })

  it('encodes ids in the other document/pending/job paths too', async () => {
    config.API_URL = CORE
    const client = await import('./client.js')
    await client.updateDocumentMetadata('a/b', 'ns', {})
    await client.deleteDocumentById('a/b', 'ns')
    await client.getPending('a/b')
    await client.getJob('a/b')
    const inst = created[0]
    expect(inst.patch.mock.calls[0][0]).toBe('/api/documents/a%2Fb')
    expect(inst.delete.mock.calls[0][0]).toBe('/api/documents/id/a%2Fb')
    expect(inst.get.mock.calls.map((c) => c[0])).toEqual(['/api/pending/a%2Fb', '/api/jobs/a%2Fb'])
    expect(client.getPendingThumbnailUrl('a/b')).toBe('/api/pending/a%2Fb/thumbnail')
  })
})
