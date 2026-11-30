<template>
  <div class="container">
    <div class="capture-form">
      <!-- Text Input -->
      <div class="form-group">
        <label for="thought">Text</label>
        <textarea
          id="thought"
          v-model="text"
          placeholder="Enter your thought, note, or idea here..."
          rows="6"
          @keydown.meta.enter="handleSubmit"
          @keydown.ctrl.enter="handleSubmit"
        ></textarea>
        <div class="hint">Tip: Press Cmd/Ctrl + Enter to save</div>
      </div>

      <!-- File Upload (Optional) - Now supports multiple files -->
      <div class="form-group">
        <label>Or Upload Files (optional)</label>
        <div
          class="dropzone"
          :class="{ 'drag-over': dragOver, 'has-file': files.length > 0 }"
          @dragover.prevent="dragOver = true"
          @dragleave="dragOver = false"
          @drop.prevent="handleDrop"
          @click="$refs.fileInput.click()"
        >
          <!-- The inputs live inside the dropzone, so a programmatic .click() on
               them bubbles to it; without .stop the dropzone's own handler
               then opens the FILE picker over the folder picker. -->
          <input
            ref="fileInput"
            type="file"
            multiple
            :accept="ACCEPTED_EXTENSIONS.join(',')"
            @click.stop
            @change="handleFileSelect"
            style="display: none"
          />
          <input
            ref="folderInput"
            type="file"
            webkitdirectory
            multiple
            @click.stop
            @change="handleFileSelect"
            style="display: none"
          />
          <div v-if="files.length > 0" class="files-preview">
            <div v-for="(file, index) in visibleFiles" :key="index" class="file-preview">
              <span class="file-icon">📄</span>
              <span class="file-name">{{ relativePath(file) }}</span>
              <button type="button" @click.stop="removeFile(index)" class="file-clear">×</button>
            </div>
            <div v-if="files.length > visibleFiles.length" class="files-summary">
              …and {{ files.length - visibleFiles.length }} more
            </div>
            <div v-if="files.length > 1" class="files-summary">
              {{ files.length }} files selected
            </div>
          </div>
          <div v-else class="dropzone-content">
            <p>Click or drag files or folders here</p>
            <p class="dropzone-hint">TXT, MD, PDF, EPUB, DOCX, PPTX, VTT, SRT (folders are searched recursively)</p>
          </div>
        </div>
        <div class="dropzone-actions">
          <button type="button" class="link-button" :disabled="loading" @click="folderInput.click()">Choose a folder…</button>
          <span v-if="skippedCount" class="dropzone-hint">
            Skipped {{ skippedCount }} unsupported or hidden file{{ skippedCount === 1 ? '' : 's' }}
          </span>
          <span v-if="unreadableCount" class="dropzone-hint">
            Could not read {{ unreadableCount }} item{{ unreadableCount === 1 ? '' : 's' }} in the dropped folder
          </span>
        </div>
      </div>

      <!-- Namespace -->
      <div class="form-group">
        <NamespaceSelector
          v-model="namespace"
          label="Namespace (optional)"
          placeholder="Select or create namespace..."
          :allow-clear="true"
        />
      </div>

      <!-- Chunking Strategy (only shown for files) -->
      <div v-if="files.length > 0" class="form-group">
        <label>Chunking Strategy</label>
        <select v-model="chunkingStrategy">
          <option value="recursive">Recursive (recommended)</option>
          <option value="markdown">Markdown (for .md files)</option>
          <option value="transcript">Transcript (for .vtt/.srt files)</option>
          <option value="semantic">Semantic (preserves paragraphs)</option>
        </select>
      </div>

      <!-- Metadata (tags + custom attributes) -->
      <MetadataFields ref="metadataRef" v-model="metadata" />

      <!-- Actions -->
      <div class="form-actions">
        <button
          @click="handleSubmit"
          :disabled="!canSubmit || loading"
          class="btn btn-primary"
        >
          {{ loading ? (files.length > 1 ? `Uploading ${files.length} files...` : 'Saving...') : 'Save' }}
        </button>
        <button @click="clearForm" class="btn btn-secondary" :disabled="loading">Clear</button>
      </div>

      <!-- Upload Progress (per-file detail + overall bar) -->
      <div v-if="loading && progressLabel" class="progress-label">{{ progressLabel }}</div>
      <div v-if="loading && uploadProgress > 0" class="progress-bar">
        <div class="progress-bar-fill" :style="{ width: uploadProgress + '%' }"></div>
      </div>

      <!-- Result -->
      <div v-if="result" class="result" :class="result.type">
        <div class="result-icon">{{ result.type === 'success' ? '✅' : result.type === 'warning' ? '⚠️' : result.type === 'info' ? '⏳' : '❌' }}</div>
        <div class="result-content">
          <strong>{{ result.message }}</strong>
          <p v-if="result.details">{{ result.details }}</p>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed } from 'vue'
import { useRouter } from 'vue-router'
import { captureThought, uploadViaPresign, uploadDocument } from '../api/client.js'
import { fileFraction, overallPercent } from '../utils/progress.js'
import { ACCEPTED_EXTENSIONS, fileKey, filesFromDrop, partitionFiles, relativePath, runPool } from '../utils/folderFiles.js'
import MetadataFields from '../components/MetadataFields.vue'
import NamespaceSelector from '../components/NamespaceSelector.vue'

const text = ref('')
const files = ref([])
const namespace = ref('')
const chunkingStrategy = ref('recursive')
const metadata = ref(null)
const metadataRef = ref(null)
const loading = ref(false)
const uploadProgress = ref(0)
const progressLabel = ref('')
const result = ref(null)
const dragOver = ref(false)
const fileInput = ref(null)
const folderInput = ref(null)
const skippedCount = ref(0)
const unreadableCount = ref(0)
const router = useRouter()

// Presigned uploads in flight at once. Each is a direct browser -> S3 PUT.
const UPLOAD_CONCURRENCY = 3
// Rendering thousands of rows makes the page crawl; the count says the rest.
const PREVIEW_LIMIT = 50
const visibleFiles = computed(() => files.value.slice(0, PREVIEW_LIMIT))

const canSubmit = computed(() => text.value.trim() || files.value.length > 0)

const addFiles = (incoming) => {
  const { accepted, skipped } = partitionFiles(incoming)
  skippedCount.value += skipped
  const seen = new Set(files.value.map(fileKey))
  const fresh = accepted.filter((f) => !seen.has(fileKey(f)))
  if (fresh.length > 0) files.value = [...files.value, ...fresh]
}

const handleFileSelect = (event) => {
  addFiles(Array.from(event.target.files))
  // Let the same file/folder be picked again after removing it.
  event.target.value = ''
}

const handleDrop = async (event) => {
  dragOver.value = false
  try {
    const { files: dropped, unreadable } = await filesFromDrop(event.dataTransfer)
    unreadableCount.value += unreadable
    addFiles(dropped)
  } catch (err) {
    result.value = { type: 'error', message: 'Could not read the dropped folder', details: err.message }
  }
}

// Files from a folder remember where they came from, so same-named files in
// different subfolders stay distinguishable in document metadata. It is
// descriptive only, not `source_path`: that key is the CLI's source identity
// (smart re-ingest), which a browser upload has no business claiming.
const metadataFor = (file) => {
  const path = relativePath(file)
  if (!path.includes('/')) return metadata.value
  return { ...(metadata.value || {}), folder_path: path }
}

const removeFile = (index) => {
  files.value = files.value.filter((_, i) => i !== index)
}

const clearFiles = () => {
  files.value = []
  skippedCount.value = 0
  unreadableCount.value = 0
  if (fileInput.value) fileInput.value.value = ''
}

const handleSubmit = async () => {
  if (!canSubmit.value) return

  loading.value = true
  uploadProgress.value = 0
  progressLabel.value = ''
  result.value = null

  const ns = namespace.value.trim() || null
  const hasText = !!text.value.trim()
  const hasFiles = files.value.length > 0

  try {
    // Process files and text independently so neither is silently dropped
    // when both are present. metadata is forwarded on every path.
    const summaries = []
    const failedFiles = []   // kept in the form so a retry sends only these
    let textFailed = false

    const list = files.value
    const totalFiles = list.length
    const queued = []        // presigned uploads now processing server-side
    const syncFiles = []     // sync tier: no presigned intake, ingest in-page

    // 1. Presigned uploads, a few at a time. Each returns as soon as its bytes
    //    are in S3; processing is followed on the Uploads page, not here.
    const sent = new Array(totalFiles).fill(0)
    const showSendProgress = () => {
      const done = sent.reduce((a, b) => a + b, 0)
      uploadProgress.value = Math.round((done * 100) / totalFiles)
      progressLabel.value = `Uploading ${totalFiles === 1 ? relativePath(list[0]) : `${totalFiles} files`} — ${uploadProgress.value}%`
    }
    await runPool(list, UPLOAD_CONCURRENCY, async (file, index) => {
      try {
        const job = await uploadViaPresign(file, {
          namespace: ns,
          metadata: metadataFor(file),
          poll: false,
          onProgress: ({ phase, percent }) => {
            if (phase === 'uploading') { sent[index] = percent / 100; showSendProgress() }
          },
        })
        sent[index] = 1
        queued.push(job)
      } catch (err) {
        // A 400 on the presign REQUEST means the sync tier (no job was
        // created): fall back to the legacy upload below. Anything else failed
        // this file only; keep going with the rest.
        if (err.presignUnsupported) {
          syncFiles.push(file)
        } else {
          failedFiles.push(file)
          summaries.push(`${relativePath(file)}: failed (${err.response?.data?.detail || err.message})`)
        }
        sent[index] = 1
      }
      showSendProgress()
    })

    // 2. Sync tier: the legacy multipart upload ingests in-process, so it is
    //    sequential and reports its own two-phase progress.
    for (let index = 0; index < syncFiles.length; index++) {
      const file = syncFiles[index]
      const name = relativePath(file)
      const reportProgress = ({ phase, percent }) => {
        uploadProgress.value = overallPercent(index, fileFraction(phase, percent), syncFiles.length)
        const verb = phase === 'uploading' ? 'Uploading' : 'Processing'
        progressLabel.value = `${verb} file ${index + 1} of ${syncFiles.length}: ${name} — ${percent}%`
      }
      try {
        const uploaded = await uploadDocument(file, chunkingStrategy.value, metadataFor(file), ns, reportProgress)
        summaries.push(`${name}: ${uploaded.chunks_created ?? 0} chunk(s)`)
      } catch (err) {
        failedFiles.push(file)
        summaries.push(`${name}: failed (${err.response?.data?.detail || err.message})`)
      }
    }

    if (hasText) {
      // Capture typed text as its own document. No byte-level progress on this
      // path — show an indeterminate "Saving…" line (bar stays hidden).
      progressLabel.value = 'Saving text note…'
      try {
        const response = await captureThought(text.value, metadata.value, ns)
        summaries.push(`Text note: ${response.chunks_created} chunk(s)`)
      } catch (err) {
        textFailed = true
        summaries.push(`Text note: failed (${err.response?.data?.detail || err.message})`)
      }
    }
    const anyFailed = failedFiles.length > 0 || textFailed

    // Everything handed off cleanly: go watch it process.
    if (queued.length > 0 && !anyFailed && syncFiles.length === 0) {
      clearForm()
      router.push({ path: '/jobs', query: { uploaded: String(queued.length) } })
      return
    }

    if (queued.length > 0) {
      summaries.unshift(`${queued.length} file(s) uploaded and processing — see Uploads`)
    }
    result.value = {
      type: anyFailed ? 'warning' : 'success',
      message: anyFailed ? 'Some items could not be saved — press Save to retry them' : (hasFiles && hasText ? 'Saved files and text note' : 'Saved successfully!'),
      details: summaries.join(' · ')
    }

    // Clear form after success. After a partial failure keep only what failed,
    // so pressing Save again retries those and doesn't re-send what landed.
    if (!anyFailed) {
      setTimeout(clearForm, 3000)
    } else {
      files.value = failedFiles
      if (!textFailed) text.value = ''
      skippedCount.value = 0
      unreadableCount.value = 0
      if (fileInput.value) fileInput.value.value = ''
    }
  } catch (error) {
    result.value = {
      type: 'error',
      message: 'Failed to save',
      details: error.response?.data?.detail || error.message
    }
  } finally {
    loading.value = false
    uploadProgress.value = 0
    progressLabel.value = ''
  }
}

const clearForm = () => {
  text.value = ''
  files.value = []
  skippedCount.value = 0
  unreadableCount.value = 0
  namespace.value = ''
  chunkingStrategy.value = 'recursive'
  metadata.value = null
  result.value = null
  uploadProgress.value = 0
  progressLabel.value = ''
  if (fileInput.value) fileInput.value.value = ''
  if (metadataRef.value) metadataRef.value.reset()
}
</script>

<style scoped>
.container {
  max-width: 800px;
  margin: 0 auto;
  padding: 0 2rem;
}

.page-header {
  text-align: center;
  margin-bottom: 2rem;
}

.page-header h1 {
  font-size: 2.5rem;
  color: #1f2937;
  margin-bottom: 0.5rem;
}

.page-header p {
  color: #6b7280;
  font-size: 1.1rem;
}

.capture-form {
  background: white;
  padding: 2rem;
  border-radius: 12px;
  box-shadow: 0 4px 6px rgba(0,0,0,0.1);
}

.form-group {
  margin-bottom: 1.5rem;
}

label {
  display: block;
  font-weight: 600;
  color: #374151;
  margin-bottom: 0.5rem;
}

textarea,
input[type="text"],
select {
  width: 100%;
  padding: 0.75rem;
  border: 2px solid #e5e7eb;
  border-radius: 8px;
  font-size: 1rem;
  font-family: inherit;
  transition: border-color 0.2s;
}

textarea:focus,
input[type="text"]:focus,
select:focus {
  outline: none;
  border-color: #667eea;
}

textarea {
  resize: vertical;
  min-height: 120px;
}

select {
  background: white;
}

.hint {
  margin-top: 0.5rem;
  font-size: 0.875rem;
  color: #9ca3af;
}

.dropzone {
  border: 2px dashed #d1d5db;
  border-radius: 8px;
  padding: 1.5rem;
  text-align: center;
  cursor: pointer;
  transition: all 0.2s;
}

.dropzone:hover,
.dropzone.drag-over {
  border-color: #667eea;
  background: #f0f4ff;
}

.dropzone.has-file {
  border-style: solid;
  border-color: #667eea;
  background: #f0f4ff;
}

.dropzone-content p {
  margin: 0;
  color: #6b7280;
}

.dropzone-hint {
  font-size: 0.75rem;
  color: #9ca3af;
  margin-top: 0.25rem;
}

.file-preview {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 0.5rem;
}

.file-icon {
  font-size: 1.5rem;
}

.file-name {
  font-weight: 500;
  color: #374151;
}

.file-clear {
  background: #ef4444;
  color: white;
  border: none;
  width: 24px;
  height: 24px;
  border-radius: 50%;
  font-size: 1rem;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
}

.file-clear:hover {
  background: #dc2626;
}

.files-preview {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  width: 100%;
  max-height: 320px;
  overflow-y: auto;
}

.dropzone-actions {
  display: flex;
  align-items: center;
  gap: 1rem;
  margin-top: 0.5rem;
}

.link-button {
  background: none;
  border: none;
  padding: 0;
  color: #4f46e5;
  font: inherit;
  font-size: 0.9rem;
  cursor: pointer;
  text-decoration: underline;
}

.link-button:disabled {
  color: #9ca3af;
  cursor: default;
}

.files-summary {
  font-size: 0.875rem;
  color: #6b7280;
  text-align: center;
  margin-top: 0.5rem;
  padding-top: 0.5rem;
  border-top: 1px solid #e5e7eb;
}

.progress-label {
  margin-top: 1rem;
  font-size: 0.875rem;
  color: #4b5563;
  font-weight: 500;
  word-break: break-word;
}

.progress-bar {
  width: 100%;
  height: 8px;
  background: #e5e7eb;
  border-radius: 4px;
  overflow: hidden;
  margin-top: 0.5rem;
}

.progress-bar-fill {
  height: 100%;
  background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
  transition: width 0.3s ease;
}

.result.warning {
  background: #fef3c7;
  border: 1px solid #fcd34d;
}

.result.info {
  background: #dbeafe;
  border: 1px solid #93c5fd;
}

.form-actions {
  display: flex;
  gap: 1rem;
}

.btn {
  padding: 0.75rem 1.5rem;
  border: none;
  border-radius: 8px;
  font-size: 1rem;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.2s;
}

.btn-primary {
  background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
  color: white;
}

.btn-primary:hover:not(:disabled) {
  transform: translateY(-2px);
  box-shadow: 0 4px 8px rgba(102, 126, 234, 0.4);
}

.btn-primary:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.btn-secondary {
  background: #e5e7eb;
  color: #374151;
}

.btn-secondary:hover {
  background: #d1d5db;
}

.result {
  margin-top: 1.5rem;
  padding: 1rem;
  border-radius: 8px;
  display: flex;
  gap: 1rem;
  align-items: flex-start;
}

.result.success {
  background: #d1fae5;
  border: 1px solid #6ee7b7;
}

.result.error {
  background: #fee2e2;
  border: 1px solid #fca5a5;
}

.result-icon {
  font-size: 1.5rem;
}

.result-content strong {
  display: block;
  margin-bottom: 0.25rem;
  color: #1f2937;
}

.result-content p {
  color: #6b7280;
  font-size: 0.875rem;
}

/* Tablet breakpoint */
@media (max-width: 768px) {
  .container {
    padding: 0 1rem;
  }

  .page-header {
    text-align: center;
  }

  .page-header h1 {
    font-size: 1.75rem;
  }

  .page-header p {
    font-size: 1rem;
  }

  .capture-form {
    padding: 1.25rem;
  }

  .form-group {
    margin-bottom: 1.25rem;
  }

  label {
    font-size: 0.9rem;
  }

  textarea,
  input[type="text"],
  select {
    font-size: 16px; /* Prevents zoom on iOS */
    min-height: 48px;
    padding: 0.875rem;
  }

  textarea {
    min-height: 100px;
  }

  .dropzone {
    padding: 1.25rem;
  }

  .dropzone-content p {
    font-size: 0.9rem;
  }

  .dropzone-hint {
    font-size: 0.7rem;
  }

  .file-preview {
    flex-wrap: wrap;
    gap: 0.375rem;
  }

  .file-name {
    font-size: 0.9rem;
    word-break: break-all;
  }

  .file-clear {
    width: 28px;
    height: 28px;
    flex-shrink: 0;
  }

  .form-actions {
    flex-direction: column;
  }

  .form-actions .btn {
    width: 100%;
    min-height: 48px;
  }

  .result {
    flex-direction: column;
    gap: 0.75rem;
    text-align: center;
  }

  .result-icon {
    font-size: 2rem;
  }
}

/* Small mobile */
@media (max-width: 480px) {
  .page-header h1 {
    font-size: 1.5rem;
  }

  .page-header p {
    font-size: 0.9rem;
  }

  .page-header {
    margin-bottom: 1.5rem;
  }

  .capture-form {
    padding: 1rem;
  }

  textarea {
    min-height: 80px;
    rows: 4;
  }

  .hint {
    font-size: 0.8rem;
  }

  .file-icon {
    font-size: 1.25rem;
  }

  .files-preview {
    gap: 0.375rem;
  }

  .files-summary {
    font-size: 0.8rem;
  }
}
</style>
