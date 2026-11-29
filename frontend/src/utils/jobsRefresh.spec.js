import { describe, it, expect } from 'vitest'
import {
  nextRefreshDelay, isStale, statusCounts, jobsSignature,
  REFRESH_MIN_MS, REFRESH_MAX_MS, STALE_MS, IDLE_STOP_MS, MULTI_PAGE_MIN_MS,
} from './jobsRefresh.js'

const NOW = Date.parse('2026-11-28T12:00:00Z')
const ago = (ms) => new Date(NOW - ms).toISOString()
const job = (status, age = 0, extra = {}) => ({ job_id: `${status}-${age}`, status, updated_at: ago(age), ...extra })

describe('nextRefreshDelay', () => {
  it('refreshes fast while jobs are changing', () => {
    expect(nextRefreshDelay({ jobs: [job('processing')], now: NOW, previousDelay: 9000, changed: true })).toBe(REFRESH_MIN_MS)
  })

  it('backs off while nothing changes, up to a cap', () => {
    const jobs = [job('processing')]
    expect(nextRefreshDelay({ jobs, now: NOW, previousDelay: 3000, changed: false })).toBe(4500)
    expect(nextRefreshDelay({ jobs, now: NOW, previousDelay: 29000, changed: false })).toBe(REFRESH_MAX_MS)
  })

  it('stops when every job is finished', () => {
    expect(nextRefreshDelay({ jobs: [job('done'), job('failed')], now: NOW, previousDelay: 3000, changed: true })).toBeNull()
  })

  it('keeps watching after a hand-off even if the list is still empty', () => {
    expect(nextRefreshDelay({ jobs: [], now: NOW, previousDelay: 0, changed: false, handoffUntil: NOW + 5000 })).toBe(REFRESH_MIN_MS)
    expect(nextRefreshDelay({ jobs: [], now: NOW, previousDelay: 0, changed: false, handoffUntil: NOW - 1 })).toBeNull()
  })

  it('refreshes several pages less often', () => {
    expect(nextRefreshDelay({ jobs: [job('processing')], now: NOW, previousDelay: 3000, changed: true, pages: 3 })).toBe(MULTI_PAGE_MIN_MS)
  })

  it('never calls a queued or processing job stalled', () => {
    expect(isStale(job('queued', STALE_MS * 4), NOW)).toBe(false)
    expect(isStale(job('processing', STALE_MS * 4), NOW)).toBe(false)
  })

  it('ignores stuck uploads', () => {
    expect(nextRefreshDelay({ jobs: [job('uploading', STALE_MS + 1)], now: NOW, previousDelay: 3000, changed: false })).toBeNull()
  })

  it('stops after a long time with no change', () => {
    expect(nextRefreshDelay({ jobs: [job('processing')], now: NOW, previousDelay: 30000, changed: false, lastChangeAt: NOW - IDLE_STOP_MS })).toBeNull()
  })
})

describe('statusCounts', () => {
  it('counts stuck jobs as stalled', () => {
    const jobs = [job('done'), job('done'), job('failed'), job('uploading', STALE_MS + 1), job('queued', STALE_MS + 1)]
    expect(statusCounts(jobs, NOW)).toEqual({ done: 2, failed: 1, stalled: 1, queued: 1 })
  })

  it('treats a job with no timestamp as live', () => {
    expect(isStale({ status: 'queued' }, NOW)).toBe(false)
  })
})

describe('jobsSignature', () => {
  it('changes on progress', () => {
    expect(jobsSignature([{ job_id: 'a', status: 'processing', progress: 10 }]))
      .not.toBe(jobsSignature([{ job_id: 'a', status: 'processing', progress: 40 }]))
  })
})
