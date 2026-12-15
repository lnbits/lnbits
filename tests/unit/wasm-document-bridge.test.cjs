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

test('invoice printing only accepts bounded structured text and tables', () => {
  const instance = harness(),
    base = {
      title: 'Invoice',
      lines: ['<script>text</script>'],
      columns: ['Item'],
      rows: [['<img src=x onerror=alert(1)>']]
    }
  const result = instance.printDocument(base)
  assert.equal(result.lines[0], '<script>text</script>')
  assert.throws(() =>
    instance.printDocument({...base, lines: [{html: 'unsafe'}]})
  )
  assert.throws(() => instance.printDocument({...base, title: 'x'.repeat(201)}))
  assert.throws(() => instance.printDocument({title: 'Invoice', lines: []}))
})

test('QR labels can be printed alone or alongside invoice text and a table', () => {
  const instance = harness()
  const label = {
    title: 'Coffee',
    qr: 'lightning:LNURL1ABC',
    caption: '2,000 sats'
  }
  const sheet = {title: 'Menu', labels: [label]}
  const result = instance.printDocument(sheet)
  assert.equal(result.labels[0].qr, label.qr)
  assert.equal(result.labels[0].title, label.title)
  assert.equal(result.labels[0].caption, label.caption)
  const invoice = instance.printDocument({
    ...sheet,
    lines: ['Invoice #123'],
    columns: ['Quantity'],
    rows: [[2]]
  })
  assert.equal(invoice.lines[0], 'Invoice #123')
  assert.equal(invoice.rows[0][0], '2')
  assert.equal(invoice.labels[0].qr, label.qr)
  assert.throws(() => instance.printDocument({...sheet, rows: [[2]]}))
  assert.throws(() => instance.printDocument({...sheet, lines: [false]}))
})

test('QR label count, text and UTF-8 payload sizes are bounded before confirmation', () => {
  const instance = harness()
  const print = labels => instance.printDocument({title: 'Menu', labels})
  const label = {qr: 'é'.repeat(512)}
  assert.equal(print(Array(50).fill(label)).labels.length, 50)
  for (const labels of [
    null,
    {},
    [],
    [null],
    Array(1),
    Array(51).fill(label),
    [{}],
    [{qr: 1}],
    [{qr: '  '}],
    [{qr: label.qr + 'x'}],
    [{qr: 'ok', title: 'x'.repeat(201)}],
    [{qr: 'ok', caption: 'x'.repeat(201)}],
    [{qr: 'ok', title: {html: '<b>unsafe</b>'}}],
    [{qr: 'ok', caption: ['no']}]
  ]) {
    assert.throws(() => print(labels), /Invalid QR label/)
  }
})

test('cancelled QR printing does not create a frame or generate a code', async () => {
  const instance = harness()
  instance.confirmDocumentAction = async prompt => {
    assert.match(prompt, /QR label/)
    return false
  }
  const result = await instance.printExtensionDocument({
    title: 'Menu',
    labels: [{qr: 'lightning:LNURL1ABC'}]
  })
  assert.equal(result.cancelled, true)
})

test('approved printing passes only the QR value to the parent renderer', async () => {
  const calls = []
  const frame = {
    style: {},
    setAttribute() {},
    contentDocument: {
      body: {appendChild() {}},
      createElement: () => ({style: {}, appendChild() {}})
    },
    contentWindow: {focus() {}, print: () => calls.push('print')},
    remove: () => calls.push('remove')
  }
  const instance = harness({
    window: {setTimeout: callback => callback()},
    document: {createElement: () => frame, body: {appendChild() {}}},
    QrcodeVue: {QrcodeSvg: 'svg'},
    Vue: {
      h: (type, props) => ({type, props}),
      render: ({type, props}) => {
        assert.equal(type, 'svg')
        assert.equal(props.imageSettings, undefined)
        calls.push(props.value)
      }
    }
  })
  instance.confirmDocumentAction = async () => {
    calls.push('confirm')
    return true
  }
  const qr = 'https://example.com/product'
  await instance.printExtensionDocument({
    title: 'Menu',
    labels: [{qr, imageSettings: {src: qr}}, {qr: 'second'}]
  })
  assert.deepEqual(calls, ['confirm', qr, 'second', 'print', 'remove'])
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
