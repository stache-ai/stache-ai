import { describe, it, expect, vi, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import Capture from './Capture.vue'

vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('../api/client.js', () => ({
  captureThought: vi.fn(),
  uploadViaPresign: vi.fn(),
  uploadDocument: vi.fn(),
  getNamespaceTree: vi.fn().mockResolvedValue({ tree: [] }),
  createNamespaceApi: vi.fn(),
}))

describe('Capture pickers', () => {
  afterEach(() => vi.restoreAllMocks())

  // Both inputs sit inside the dropzone. A programmatic click on the folder
  // input used to bubble to the dropzone, which then opened the FILE picker
  // over the folder picker, so a folder could never be chosen.
  it('"Choose a folder…" opens only the folder picker', async () => {
    const opened = []
    // jsdom has no picker; the real click() dispatches the event that bubbles.
    const realClick = HTMLInputElement.prototype.click
    vi.spyOn(HTMLInputElement.prototype, 'click').mockImplementation(function () {
      if (this.type === 'file') opened.push(this.hasAttribute('webkitdirectory') ? 'folder' : 'files')
      return realClick.call(this)
    })
    const wrapper = mount(Capture, { attachTo: document.body })
    const button = wrapper.findAll('button').find((b) => b.text().includes('Choose a folder'))
    await button.trigger('click')
    expect(opened).toEqual(['folder'])
    wrapper.unmount()
  })

  it('clicking the dropzone opens the file picker once', async () => {
    const opened = []
    const realClick = HTMLInputElement.prototype.click
    vi.spyOn(HTMLInputElement.prototype, 'click').mockImplementation(function () {
      if (this.type === 'file') opened.push(this.hasAttribute('webkitdirectory') ? 'folder' : 'files')
      return realClick.call(this)
    })
    const wrapper = mount(Capture, { attachTo: document.body })
    await wrapper.find('.dropzone').trigger('click')
    expect(opened).toEqual(['files'])
    wrapper.unmount()
  })
})
