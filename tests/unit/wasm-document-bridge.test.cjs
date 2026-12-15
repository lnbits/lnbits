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

test('print sanitizer preserves layout and embedded images without loading remote content', async t => {
  const {chromium} = require('playwright')
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const requests = []
  await page.route('**/*', route => {
    requests.push(route.request().url())
    return route.abort()
  })
  await page.addScriptTag({path: 'lnbits/static/vendor/purify.js'})
  await page.addScriptTag({
    path: 'lnbits/static/js/wasm-extension-component.js'
  })
  const result = await page.evaluate(async () => {
    const instance = {
      ...window.WasmExtensionComponent.methods,
      bridge: {extensionId: 'demo'},
      confirmDocumentAction: async () => true
    }
    const png = document.createElement('canvas').toDataURL()
    const url = 'https://example.invalid/blocked'
    const rejected = []
    for (const html of [
      '<script>bad()</script>',
      `<img src="${url}">`,
      '<img src="data:image/svg+xml;base64,AAAA">',
      `<img src="${png}">`.repeat(51)
    ]) {
      try {
        instance.sanitizePrintHtml(html)
      } catch {
        rejected.push(html)
      }
    }
    const append = document.body.appendChild.bind(document.body)
    let preview
    document.body.appendChild = frame => {
      append(frame)
      frame.contentWindow.print = () => {
        const doc = frame.contentDocument
        preview = {
          sandbox: frame.getAttribute('sandbox'),
          policy: doc.querySelector('meta').content,
          tags: Array.from(doc.body.querySelectorAll('*'), el => el.tagName),
          text: doc.querySelector('td').textContent,
          style: doc.querySelector('td').style.cssText,
          image: doc.images[0].getAttributeNames(),
          imageWidth: doc.images[0].naturalWidth
        }
      }
      return frame
    }
    await instance.printExtensionDocument({
      html: `<style>@import "${url}";</style><script>bad()</script>
        <meta http-equiv="refresh" content="0;url=${url}"><base href="${url}">
        <iframe src="${url}"></iframe><form action="${url}"><input></form>
        <svg><image href="${url}"/></svg><a href="${url}"></a>
        <table><tr><td style="text-align:right;break-inside:avoid;background-image:url(${url});--bad:url(${url})">A &amp; B</td></tr></table>
        <img src="${png}" srcset="${url}" onload="bad()">`
    })
    return {rejected: rejected.length, ...preview}
  })
  assert.equal(result.rejected, 4)
  assert.equal(result.sandbox, 'allow-same-origin allow-modals')
  assert.match(result.policy, /default-src 'none'/)
  assert.deepEqual(result.tags, ['TABLE', 'TBODY', 'TR', 'TD', 'IMG'])
  assert.deepEqual(result.image, ['src'])
  assert.ok(result.imageWidth > 0)
  assert.equal(result.text, 'A & B')
  assert.match(result.style, /text-align: right/)
  assert.match(result.style, /break-inside: avoid/)
  assert.doesNotMatch(result.style, /url|--bad/)
  assert.deepEqual(requests, [])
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
