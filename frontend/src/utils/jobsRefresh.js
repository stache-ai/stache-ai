// When the Uploads page should refresh its job list again.
//
// One list request covers every job, so the cost is per page, not per job.
// The page refreshes quickly while things are changing, backs off while they
// aren't, keeps watching briefly after an upload hand-off (a just-queued job
// can be a beat late to appear), and gives up on jobs that stopped moving.

export const ACTIVE_STATUSES = ['queued', 'uploading', 'processing']
export const REFRESH_MIN_MS = 3000
export const REFRESH_MAX_MS = 30000
export const HANDOFF_GRACE_MS = 20000
// An upload whose bytes never reached storage (the browser PUT failed or the
// tab closed) stays "uploading" until the server reaper fails it. After this
// long it is shown as stalled and no longer keeps the page refreshing. Queued
// and processing jobs are never called stalled here: a large batch can wait
// legitimately, and the server reaper owns that decision.
export const STALE_MS = 30 * 60 * 1000
// Several pages per refresh is several requests; don't do that every 3s.
export const MULTI_PAGE_MIN_MS = 10000
// Stop entirely once nothing on the page has changed for this long.
export const IDLE_STOP_MS = 15 * 60 * 1000

const lastTouched = (job) => Date.parse(job.updated_at || job.created_at || '')

export const isStale = (job, now) => {
  if (job.status !== 'uploading') return false
  const t = lastTouched(job)
  return !Number.isNaN(t) && now - t >= STALE_MS
}

export const isActive = (job, now) => ACTIVE_STATUSES.includes(job.status) && !isStale(job, now)

// What changed between two refreshes; progress counts as change.
export const jobsSignature = (jobs) =>
  jobs.map((j) => `${j.job_id}:${j.status}:${j.progress ?? ''}`).join('|')

// Delay before the next refresh, or null to stop.
export function nextRefreshDelay({ jobs, now, previousDelay, changed, handoffUntil = 0, lastChangeAt = now, pages = 1 }) {
  const inGrace = now < handoffUntil
  if (!inGrace && !jobs.some((job) => isActive(job, now))) return null
  if (!inGrace && now - lastChangeAt >= IDLE_STOP_MS) return null
  const floor = pages > 1 ? MULTI_PAGE_MIN_MS : REFRESH_MIN_MS
  if (changed || !previousDelay) return floor
  return Math.max(floor, Math.min(Math.round(previousDelay * 1.5), REFRESH_MAX_MS))
}

export function statusCounts(jobs, now) {
  const counts = {}
  for (const job of jobs) {
    const key = isStale(job, now) ? 'stalled' : job.status
    counts[key] = (counts[key] || 0) + 1
  }
  return counts
}
