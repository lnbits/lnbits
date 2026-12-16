const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {test} = require('node:test')
const vm = require('node:vm')

function harness(overrides = {}) {
  const context = {window: {}, TextEncoder, ...overrides}
  vm.runInNewContext(
    readFileSync('lnbits/static/js/wasm-extension-component.js', 'utf8'),
    context
  )
  const instance = {bridge: {extensionId: 'invoiceswasm'}}
  for (const [name, method] of Object.entries(
    context.window.WasmExtensionComponent.methods
  ))
    instance[name] = method.bind(instance)
  return instance
}

test('CSV escapes quotes, newlines, formulas, and leading-space formulas', () => {
  const instance = harness()
  const result = instance.csvDocument({
    filename: 'tickets.csv',
    columns: ['Name', 'Message'],
    rows: [
      ['A "quote"', '=HYPERLINK("https://evil")'],
      ['line\nbreak', '  +SUM(1)']
    ]
  })
  assert.match(result.text, /"A ""quote"""/)
  assert.match(result.text, /"'=HYPERLINK/)
  assert.match(result.text, /"'  \+SUM/)
  assert.match(result.text, /"line\nbreak"/)
})

test('exports reject paths, executable formats, malformed rows and oversized payloads', () => {
  const instance = harness(),
    base = {filename: 'export.csv', columns: ['A'], rows: [['value']]}
  for (const filename of ['../export.csv', 'x.html', '/tmp/x.csv', 'x.csv.exe'])
    assert.throws(() => instance.csvDocument({...base, filename}))
  for (const rows of [
    [[{html: '<script>'}]],
    [['a', 'b']],
    [['a'.repeat(1048576)]]
  ])
    assert.throws(() => instance.csvDocument({...base, rows}))
})

test('printing requires nonempty HTML of at most 1 MiB in UTF-8', () => {
  const instance = harness()
  const html = 'é'.repeat(524288)
  assert.equal(instance.printDocument({html}), html)
  for (const payload of [
    {title: 'Invoice', lines: [], columns: ['Item'], rows: []},
    {title: 'Menu', labels: [{qr: 'LNURL'}]},
    {html: 42},
    {html: '   '},
    {html: html + 'x'}
  ])
    assert.throws(
      () => instance.printDocument(payload),
      /Invalid print document/
    )
})

test('cancelled or stale print prompts never parse HTML or create a frame', async () => {
  const instance = harness()
  instance.loadId = 1
  for (const approve of [false, true]) {
    instance.confirmDocumentAction = async prompt => {
      assert.equal(prompt, 'Print document?')
      if (approve) instance.loadId++
      return approve
    }
    const result = await instance.printExtensionDocument({
      html: '<b>Receipt</b>'
    })
    assert.equal(result.cancelled, true)
  }
})

test('printing waits for images and discards a stale or failed document', async () => {
  const calls = []
  const frame = {
    style: {},
    setAttribute() {},
    contentDocument: {
      createElement: () => ({}),
      head: {appendChild() {}},
      body: {appendChild() {}},
      images: [{decode: async () => calls.push('decode')}]
    },
    contentWindow: {focus() {}, print: () => calls.push('print')},
    remove: () => calls.push('remove')
  }
  const instance = harness({
    window: {setTimeout: callback => callback()},
    document: {createElement: () => frame, body: {appendChild() {}}}
  })
  instance.loadId = 1
  instance.confirmDocumentAction = async () => true
  instance.sanitizePrintHtml = () => ({querySelector: () => null})
  const print = () => instance.printExtensionDocument({html: '<p>Receipt</p>'})
  await print()
  frame.contentDocument.images[0].decode = async () => instance.loadId++
  assert.equal((await print()).cancelled, true)
  frame.contentDocument.images[0].decode = async () => {
    throw Error('bad image')
  }
  await assert.rejects(print(), /bad image/)
  assert.deepEqual(calls, ['decode', 'print', 'remove', 'remove', 'remove'])
})

test('bridge dispatch sends errors for invalid exports before triggering a browser action', async () => {
  const instance = harness(),
    replies = []
  await instance.handleBridgeRequest(
    {
      type: 'lnbits-extension:request',
      id: '1',
      action: 'ui.download_csv',
      filename: 'evil.html'
    },
    r => replies.push(r)
  )
  assert.equal(replies[0].ok, false)
  assert.match(replies[0].error, /Invalid CSV filename/)
})

test('cancelled export never touches the document or creates a download URL', async () => {
  const instance = harness()
  instance.confirmDocumentAction = async () => false
  const result = await instance.downloadCsv({
    filename: 'export.csv',
    columns: ['A'],
    rows: [['value']]
  })
  assert.equal(result.cancelled, true)
})

function downloadHarness(overrides = {}) {
  const calls = []
  const path = '/api/v1/ext/invoiceswasm/receipt'
  const headers = new Headers({
    'content-disposition': 'attachment; filename="receipt.pdf"',
    'content-type': 'application/pdf',
    'content-length': '4',
    'x-content-type-options': 'nosniff',
    ...overrides
  })
  const instance = harness({
    window: {
      location: {origin: 'https://example.test'},
      setTimeout: fn => fn()
    },
    URL: class extends URL {
      static createObjectURL(blob) {
        calls.push(blob)
        return 'blob:receipt'
      }
      static revokeObjectURL(url) {
        calls.push('revoked ' + url)
      }
    },
    fetch: async (url, options) => {
      assert.equal(url.href, 'https://example.test' + path)
      assert.equal(options.credentials, 'same-origin')
      assert.equal(options.redirect, 'error')
      return {
        headers,
        status: 200,
        blob: async () => new Blob([new Uint8Array([0, 1, 128, 255])])
      }
    },
    document: {
      createElement: () => ({
        click() {
          calls.push(this.download)
        },
        remove() {
          calls.push('removed')
        }
      }),
      body: {appendChild() {}}
    }
  })
  instance.bridge.permissions = ['ext.download']
  instance.bridge.apiRoutes = [{method: 'GET', pattern: '^' + path + '$'}]
  instance.loadId = 1
  const send = async (target = path) => {
    let reply
    await instance.handleBridgeRequest(
      {type: 'lnbits-extension:request', id: '1', action: 'api', path: target},
      r => (reply = r)
    )
    return reply
  }
  return {calls, instance, send}
}

test('API attachments require parent confirmation and never return file bytes to the frame', async () => {
  const {calls, instance, send} = downloadHarness()
  instance.confirmDocumentAction = async title => {
    calls.push(title)
    return true
  }
  const reply = await send()
  assert.equal(reply.ok, true)
  assert.deepEqual(Object.keys(reply.data), ['ok'])
  assert.equal(calls.shift(), 'Download receipt.pdf?')
  assert.deepEqual(
    Array.from(new Uint8Array(await calls.shift().arrayBuffer())),
    [0, 1, 128, 255]
  )
  assert.deepEqual(calls, ['receipt.pdf', 'removed', 'revoked blob:receipt'])
})

test('cancelled or stale attachment requests never create an object URL', async () => {
  const {calls, instance, send} = downloadHarness()
  instance.confirmDocumentAction = async () => false
  assert.equal((await send()).data.cancelled, true)
  instance.confirmDocumentAction = async () => {
    instance.loadId++
    return true
  }
  assert.equal((await send()).data.cancelled, true)
  assert.deepEqual(calls, [])
})

test('unapproved, foreign and malformed attachments fail before prompting', async () => {
  for (const headers of [
    {'content-disposition': 'inline'},
    {'content-disposition': 'attachment; filename="../a.pdf"'},
    {'content-disposition': 'attachment; filename="a.exe"'},
    {'content-type': 'text/html'},
    {'content-type': 'text/plain'},
    {'content-length': '524289'},
    {'x-content-type-options': ''}
  ]) {
    const {calls, send} = downloadHarness(headers)
    assert.match((await send()).error, /Invalid extension download/)
    assert.deepEqual(calls, [])
  }
  const {calls, instance, send} = downloadHarness()
  instance.bridge.permissions = []
  assert.match((await send()).error, /Invalid extension download/)
  for (const path of ['https://other.test/file', '/api/v1/ext/other/receipt'])
    assert.match((await send(path)).error, /not allowed/)
  assert.deepEqual(calls, [])
})
