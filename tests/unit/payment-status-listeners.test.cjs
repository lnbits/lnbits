const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {test} = require('node:test')
const vm = require('node:vm')

test('only a successful payment enables an extension, confirms a review or emits payment.settled', async () => {
  const listeners = []
  const actions = []
  const window = {location: new URL('https://lnbits.example')}
  const context = {
    window,
    URL,
    WebSocket: class {
      addEventListener(event, callback) {
        if (event === 'message') listeners.push(callback)
      }
      close() {}
    },
    _: {clone: structuredClone},
    Quasar: {Notify: {create() {}}},
    setTimeout() {}
  }
  for (const file of [
    'utils',
    'pages/extensions',
    'wasm-extension-component'
  ]) {
    vm.runInNewContext(
      readFileSync(`lnbits/static/js/${file}.js`, 'utf8'),
      context
    )
  }
  context.LNbits = {utils: window._lnbitsUtils}
  const paymentHash = 'a'.repeat(64)
  const page = {
    ...window.PageExtensions.methods,
    reviewsUrl: window.location.href,
    paymentDialog: {show: true},
    $t: key => key,
    requestPaymentForEnable: async () => ({payment_hash: paymentHash}),
    enableExtension: () => actions.push('enable'),
    resetReviewForm: () => actions.push('review'),
    loadReviewStats() {}
  }
  await page.showEnableQRCode({payToEnable: {}})
  page.listenForPayment(paymentHash)
  const bridge = {
    ...window.WasmExtensionComponent.methods,
    allowedPaymentHashes: new Set([paymentHash]),
    paymentSubscriptions: new Map(),
    sendBridgeEvent: ({event}) => actions.push(event)
  }
  bridge.subscribePayment({subscriptionId: 'checkout', paymentHash})

  for (const update of [
    {status: 'pending'},
    {status: 'failed'},
    {status: 'failed', pending: false}
  ]) {
    for (const onMessage of listeners) {
      await onMessage({data: JSON.stringify(update)})
    }
    assert.deepEqual(actions, ['payment.update'])
    actions.length = 0
  }
  for (const onMessage of listeners) {
    await onMessage({data: '{"status":"success"}'})
  }
  assert.deepEqual(actions, [
    'enable',
    'review',
    'payment.update',
    'payment.settled'
  ])
})
