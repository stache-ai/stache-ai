<template>
  <div class="container">
    <div class="jobs-panel">
      <div class="panel-header">
        <h2>My Uploads</h2>
        <button @click="refresh" class="btn-icon" title="Refresh" :disabled="loading">
          ↻
        </button>
      </div>

      <div v-if="justUploaded" class="handoff" role="status">
        ⏳ {{ justUploaded }} file{{ justUploaded === 1 ? '' : 's' }} uploaded. They're processing now; this list updates as each one finishes.
      </div>

      <div v-if="!loading && jobs.length" class="counts" aria-live="polite">
        <span v-for="(count, status) in counts" :key="status" class="count" :class="statusClass(status)">
          {{ count }} {{ status }}
        </span>
        <span v-if="cursor" class="count-note">(newest {{ jobs.length }} shown)</span>
      </div>

      <div v-if="loading" class="loading">Loading jobs...</div>
      <div v-else-if="jobs.length === 0" class="empty">
        <div class="empty-icon">📭</div>
        <p>No upload jobs yet</p>
      </div>
      <div v-else class="table-wrapper">
        <table class="jobs-table">
          <thead>
            <tr>
              <th>Job</th>
              <th>Status</th>
              <th>File</th>
              <th>Namespace</th>
              <th>Created</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="job in jobs" :key="job.job_id">
              <td class="job-id" :title="job.job_id">{{ shortId(job.job_id) }}</td>
              <td>
                <span class="status-badge" :class="statusClass(displayStatus(job))"
                      :title="isStale(job, now) ? 'No progress for over 30 minutes' : ''">{{ displayStatus(job) }}</span>
              </td>
              <td class="job-file">
                {{ job.filename || '—' }}
                <div v-if="job.error_detail" class="job-error">{{ job.error_detail }}</div>
              </td>
              <td>{{ job.namespace || '—' }}</td>
              <td class="job-date">{{ formatDate(job.created_at) }}</td>
            </tr>
          </tbody>
        </table>
        <div v-if="cursor" class="more">
          <button class="btn-more" :disabled="loadingMore" @click="loadMore">
            {{ loadingMore ? 'Loading…' : 'Show older uploads' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { listJobs } from '../api/client.js'
import { HANDOFF_GRACE_MS, isStale, jobsSignature, nextRefreshDelay, statusCounts } from '../utils/jobsRefresh.js'

const PAGE_SIZE = 200
// A big hand-off can be more than one page; load enough to show all of it.
const MAX_AUTO_PAGES = 5

const route = useRoute()
const router = useRouter()
const loading = ref(true)
const loadingMore = ref(false)
const jobs = ref([])
const cursor = ref(null)
const now = ref(Date.now())
// Set by the upload page when it hands a batch off here. Read once, then
// dropped from the URL so a reload doesn't replay the hand-off.
const justUploaded = ref(Number(route.query.uploaded) || 0)
if (route.query.uploaded) {
  const { uploaded, ...rest } = route.query
  router.replace({ query: rest })
}
let pages = Math.min(MAX_AUTO_PAGES, Math.max(1, Math.ceil(justUploaded.value / PAGE_SIZE)))
const handoffUntil = justUploaded.value ? Date.now() + HANDOFF_GRACE_MS : 0

const counts = computed(() => statusCounts(jobs.value, now.value))

// One list refresh at a time, not a poller per job: a folder upload can queue
// hundreds of jobs at once.
let unmounted = false
let refreshTimer = null
let delay = 0
let lastSignature = ''
let lastChangeAt = Date.now()
// Each fetch takes a ticket; a response older than the last one applied is
// dropped, so a slow refresh can't overwrite a newer, longer list.
let requestSeq = 0
let appliedSeq = 0

const shortId = (id) => (id ? String(id).slice(0, 8) : '—')

const displayStatus = (job) => (isStale(job, now.value) ? 'stalled' : job.status)

const statusClass = (status) => {
  if (status === 'done' || status === 'skipped') return 'status-done'
  if (status === 'failed' || status === 'cancelled' || status === 'stalled') return 'status-failed'
  return 'status-pending'
}

const formatDate = (dateStr) => {
  if (!dateStr) return '—'
  const date = new Date(dateStr)
  return Number.isNaN(date.getTime()) ? dateStr : date.toLocaleString()
}

// The newest `pageCount` pages of jobs.
const fetchPages = async (pageCount) => {
  const seq = ++requestSeq
  const all = []
  let next = null
  for (let page = 0; page < pageCount; page++) {
    const response = await listJobs({ limit: PAGE_SIZE, ...(next ? { cursor: next } : {}) })
    all.push(...(response.jobs || []))
    next = response.cursor || null
    if (!next) break
  }
  return { all, next, seq }
}

// Returns whether the list changed; a stale response changes nothing.
const apply = ({ all, next, seq }) => {
  if (seq < appliedSeq) return false
  appliedSeq = seq
  jobs.value = all
  cursor.value = next
  now.value = Date.now()
  const signature = jobsSignature(all)
  const changed = signature !== lastSignature
  if (changed) lastChangeAt = now.value
  lastSignature = signature
  return changed
}

const scheduleRefresh = (changed) => {
  clearTimeout(refreshTimer)
  refreshTimer = null
  if (unmounted || document.hidden) return
  delay = nextRefreshDelay({ jobs: jobs.value, now: Date.now(), previousDelay: delay, changed, handoffUntil, lastChangeAt, pages })
  if (delay !== null) refreshTimer = setTimeout(backgroundRefresh, delay)
}

const backgroundRefresh = async () => {
  let changed = false
  try {
    const result = await fetchPages(pages)
    if (unmounted) return
    changed = apply(result)
  } catch {
    // Transient failure: keep the last known list and try again (backing off).
  }
  scheduleRefresh(changed)
}

const load = async () => {
  loading.value = true
  let changed = false
  try {
    changed = apply(await fetchPages(pages))
  } catch (error) {
    console.error('Failed to load jobs:', error)
    jobs.value = []
    cursor.value = null
  } finally {
    loading.value = false
  }
  delay = 0
  lastChangeAt = Date.now()
  scheduleRefresh(changed)
}

const loadMore = async () => {
  loadingMore.value = true
  try {
    pages++
    apply(await fetchPages(pages))
  } catch (error) {
    pages--
    console.error('Failed to load more jobs:', error)
  } finally {
    loadingMore.value = false
  }
}

const refresh = () => load()

// No refreshing in a background tab; catch up as soon as it is visible again.
const onVisibility = () => {
  if (document.hidden) {
    clearTimeout(refreshTimer)
    refreshTimer = null
  } else if (!loading.value) {
    delay = 0
    backgroundRefresh()
  }
}

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibility)
  load()
})

onUnmounted(() => {
  unmounted = true
  clearTimeout(refreshTimer)
  document.removeEventListener('visibilitychange', onVisibility)
})
</script>

<style scoped>
.counts {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
  align-items: center;
  margin-bottom: 1rem;
}

.count {
  padding: 0.2rem 0.6rem;
  border-radius: 9999px;
  font-size: 0.8rem;
  font-weight: 600;
}

.count-note {
  color: #6b7280;
  font-size: 0.8rem;
}

.job-error {
  color: #991b1b;
  font-size: 0.8rem;
  font-weight: 400;
  margin-top: 0.25rem;
}

.more {
  text-align: center;
  padding-top: 1rem;
}

.btn-more {
  border: 1px solid #e5e7eb;
  background: white;
  border-radius: 6px;
  padding: 0.5rem 1rem;
  cursor: pointer;
}

.btn-more:disabled {
  opacity: 0.6;
  cursor: progress;
}

.handoff {
  background: #eef2ff;
  color: #3730a3;
  border-radius: 8px;
  padding: 0.75rem 1rem;
  margin-bottom: 1rem;
}

.container {
  max-width: 1200px;
  margin: 0 auto;
  padding: 0 2rem;
}

.jobs-panel {
  background: white;
  border-radius: 12px;
  box-shadow: 0 4px 6px rgba(0,0,0,0.1);
  padding: 2rem;
}

.panel-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 1.5rem;
}

.panel-header h2 {
  margin: 0;
  font-size: 1.5rem;
  color: #1f2937;
}

.table-wrapper {
  overflow-x: auto;
}

.jobs-table {
  width: 100%;
  border-collapse: collapse;
}

.jobs-table th {
  text-align: left;
  font-size: 0.8rem;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: #6b7280;
  padding: 0.75rem 1rem;
  border-bottom: 2px solid #e5e7eb;
}

.jobs-table td {
  padding: 0.75rem 1rem;
  border-bottom: 1px solid #e5e7eb;
  color: #374151;
  font-size: 0.9rem;
}

.jobs-table tbody tr:last-child td {
  border-bottom: none;
}

.jobs-table tbody tr:hover {
  background: #f9fafb;
}

.job-id {
  font-family: monospace;
  color: #6b7280;
}

.job-file {
  font-weight: 500;
  word-break: break-all;
}

.job-date {
  color: #9ca3af;
  white-space: nowrap;
}

.status-badge {
  display: inline-block;
  padding: 0.2rem 0.6rem;
  border-radius: 9999px;
  font-size: 0.75rem;
  font-weight: 600;
  text-transform: capitalize;
}

.status-done {
  background: #d1fae5;
  color: #065f46;
}

.status-failed {
  background: #fee2e2;
  color: #991b1b;
}

.status-pending {
  background: #dbeafe;
  color: #1e40af;
}

.btn-icon {
  width: 32px;
  height: 32px;
  border-radius: 6px;
  border: 1px solid #e5e7eb;
  background: white;
  font-size: 1.2rem;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
}

.btn-icon:hover:not(:disabled) {
  background: #f3f4f6;
}

.btn-icon:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.loading {
  text-align: center;
  padding: 2rem;
  color: #9ca3af;
}

.empty {
  text-align: center;
  padding: 3rem 2rem;
  color: #9ca3af;
}

.empty-icon {
  font-size: 3rem;
  margin-bottom: 1rem;
}

/* Mobile breakpoint */
@media (max-width: 768px) {
  .container {
    padding: 0 1rem;
  }

  .jobs-panel {
    padding: 1.25rem;
  }

  .panel-header h2 {
    font-size: 1.25rem;
  }

  .jobs-table th,
  .jobs-table td {
    padding: 0.5rem 0.6rem;
    font-size: 0.85rem;
  }
}
</style>
