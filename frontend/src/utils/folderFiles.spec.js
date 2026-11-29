import { describe, it, expect } from 'vitest'
import { filesFromDrop, partitionFiles, relativePath, isAccepted, runPool, fileKey } from './folderFiles.js'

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
    const { files, unreadable } = await filesFromDrop(drop(tree, fileEntry('/loose.txt')))
    expect(unreadable).toBe(0)
    expect(files.map(relativePath)).toEqual([
      'notes/a.md', 'notes/2026/b.pdf', 'notes/2026/c.txt', 'notes/2026/d.md', 'loose.txt',
    ])
  })

  it('falls back to the flat file list without the entry API', async () => {
    const f = new File(['x'], 'a.md')
    expect(await filesFromDrop({ items: [{}], files: [f] })).toEqual({ files: [f], unreadable: 0 })
  })

  it('skips unreadable entries without aborting the walk', async () => {
    const broken = { isFile: true, isDirectory: false, name: 'locked.md', fullPath: '/notes/locked.md', file: (_ok, fail) => fail(new Error('denied')) }
    const badDir = { isFile: false, isDirectory: true, name: 'sub', fullPath: '/notes/sub', createReader: () => ({ readEntries: (_ok, fail) => fail(new Error('denied')) }) }
    const tree = dirEntry('/notes', [broken, badDir, fileEntry('/notes/ok.md')])
    const { files, unreadable } = await filesFromDrop(drop(tree))
    expect(files.map(relativePath)).toEqual(['notes/ok.md'])
    expect(unreadable).toBe(2)
  })
})

describe('fileKey', () => {
  it('keeps different loose files that share a name', () => {
    const a = new File(['aaa'], 'notes.md', { lastModified: 1 })
    const b = new File(['bbbbbb'], 'notes.md', { lastModified: 2 })
    expect(fileKey(a)).not.toBe(fileKey(b))
    expect(fileKey(a)).toBe(fileKey(new File(['aaa'], 'notes.md', { lastModified: 1 })))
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
