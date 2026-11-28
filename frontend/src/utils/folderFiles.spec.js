import { describe, it, expect } from 'vitest'
import { filesFromDrop, partitionFiles, relativePath, isAccepted, runPool } from './folderFiles.js'

// Minimal FileSystemEntry fakes. readEntries hands out children in batches of
// 2 to exercise the "keep reading until empty" loop.
const fileEntry = (fullPath) => {
  const file = new File(['x'], fullPath.split('/').pop())
  return { isFile: true, isDirectory: false, name: file.name, fullPath, file: (ok) => ok(file) }
}
const dirEntry = (fullPath, children) => ({
  isFile: false,
  isDirectory: true,
  name: fullPath.split('/').pop(),
  fullPath,
  createReader: () => {
    let offset = 0
    return {
      readEntries: (ok) => {
        const batch = children.slice(offset, offset + 2)
        offset += batch.length
        ok(batch)
      },
    }
  },
})
const drop = (...entries) => ({ items: entries.map((e) => ({ webkitGetAsEntry: () => e })), files: [] })

describe('filesFromDrop', () => {
  it('walks nested folders and records relative paths', async () => {
    const tree = dirEntry('/notes', [
      fileEntry('/notes/a.md'),
      dirEntry('/notes/2026', [fileEntry('/notes/2026/b.pdf'), fileEntry('/notes/2026/c.txt'), fileEntry('/notes/2026/d.md')]),
      dirEntry('/notes/.git', [fileEntry('/notes/.git/config.txt')]),
    ])
    const files = await filesFromDrop(drop(tree, fileEntry('/loose.txt')))
    expect(files.map(relativePath)).toEqual([
      'notes/a.md', 'notes/2026/b.pdf', 'notes/2026/c.txt', 'notes/2026/d.md', 'loose.txt',
    ])
  })

  it('falls back to the flat file list without the entry API', async () => {
    const f = new File(['x'], 'a.md')
    expect(await filesFromDrop({ items: [{}], files: [f] })).toEqual([f])
  })
})

describe('partitionFiles', () => {
  it('keeps supported documents and counts the rest', () => {
    const files = ['a.md', 'b.PDF', 'c.png', '.DS_Store', 'x.exe'].map((n) => new File(['x'], n))
    const { accepted, skipped } = partitionFiles(files)
    expect(accepted.map((f) => f.name)).toEqual(['a.md', 'b.PDF'])
    expect(skipped).toBe(3)
  })

  it('skips files inside hidden folders', () => {
    expect(isAccepted('notes/.obsidian/workspace.md')).toBe(false)
    expect(isAccepted('notes/today.md')).toBe(true)
  })
})

describe('runPool', () => {
  it('never exceeds the limit and runs every item', async () => {
    let inFlight = 0
    let peak = 0
    const seen = []
    await runPool([1, 2, 3, 4, 5, 6, 7], 3, async (n) => {
      inFlight++
      peak = Math.max(peak, inFlight)
      await new Promise((r) => setTimeout(r, 5))
      seen.push(n)
      inFlight--
    })
    expect(peak).toBe(3)
    expect(seen.sort()).toEqual([1, 2, 3, 4, 5, 6, 7])
  })
})
