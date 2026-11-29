// Turning dropped/picked folders into a flat list of uploadable files.
//
// Dropping a folder puts the DIRECTORY itself into dataTransfer.files as a
// zero-byte, unreadable File; uploading it fails with a bare "Network error".
// So drops are walked through the FileSystem entry API instead, and anything
// that isn't a supported document (or is hidden, like .DS_Store) is skipped.

export const ACCEPTED_EXTENSIONS = ['.txt', '.md', '.pdf', '.epub', '.docx', '.pptx', '.vtt', '.srt']

// Relative path for files that came from a folder (e.g. "notes/2026/a.md").
// webkitRelativePath is read-only and empty for dropped files, so dropped
// files carry their path in this map instead.
const relativePaths = new WeakMap()

export const relativePath = (file) =>
  relativePaths.get(file) || file.webkitRelativePath || file.name

const isHidden = (path) => path.split('/').some((part) => part.startsWith('.'))

export const isAccepted = (path) => {
  const lower = path.toLowerCase()
  return !isHidden(path) && ACCEPTED_EXTENSIONS.some((ext) => lower.endsWith(ext))
}

// readEntries returns at most ~100 entries per call; keep reading until empty.
const readAllEntries = (reader) => new Promise((resolve, reject) => {
  const all = []
  const next = () => reader.readEntries((batch) => {
    if (!batch.length) return resolve(all)
    all.push(...batch)
    next()
  }, reject)
  next()
})

// One unreadable entry (permission denied, a file removed mid-walk) is counted
// and skipped; it must not abort the rest of the folder.
async function walkEntry(entry, out) {
  if (entry.isFile) {
    try {
      const file = await new Promise((resolve, reject) => entry.file(resolve, reject))
      relativePaths.set(file, entry.fullPath.replace(/^\//, ''))
      out.files.push(file)
    } catch {
      out.unreadable++
    }
  } else if (entry.isDirectory && !entry.name.startsWith('.')) {
    let children
    try {
      children = await readAllEntries(entry.createReader())
    } catch {
      out.unreadable++
      return
    }
    for (const child of children) await walkEntry(child, out)
  }
}

// All files in a drop, recursing into folders, plus a count of entries that
// could not be read. Falls back to the flat file list when the browser has no
// entry API.
export async function filesFromDrop(dataTransfer) {
  // webkitGetAsEntry must be called synchronously, before any await: the
  // DataTransfer is emptied once the drop handler yields.
  const entries = Array.from(dataTransfer.items || [])
    .map((item) => item.webkitGetAsEntry?.())
    .filter(Boolean)
  if (!entries.length) return { files: Array.from(dataTransfer.files || []), unreadable: 0 }
  const out = { files: [], unreadable: 0 }
  for (const entry of entries) await walkEntry(entry, out)
  return out
}

// Identity for "already in the list": folder files differ by path, loose files
// by name plus size and modified time, so two different "notes.md" files picked
// from different places are both kept while re-picking the same file is not.
export const fileKey = (file) => `${relativePath(file)}|${file.size}|${file.lastModified}`

// Split into supported files and a count of skipped ones.
export function partitionFiles(files) {
  const accepted = []
  let skipped = 0
  for (const file of files) {
    if (isAccepted(relativePath(file))) accepted.push(file)
    else skipped++
  }
  return { accepted, skipped }
}

// Run `task` over `items` with at most `limit` in flight; resolves when all settle.
export async function runPool(items, limit, task) {
  let next = 0
  const worker = async () => {
    while (next < items.length) {
      const index = next++
      await task(items[index], index)
    }
  }
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, worker))
}
