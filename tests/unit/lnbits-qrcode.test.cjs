const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {resolve} = require('node:path')
const {test} = require('node:test')
const vm = require('node:vm')

function harness(href) {
  let component
  const opened = []
  const copied = []
  const context = {
    URL,
    QrcodeVue: {default: {}},
    window: {
      app: {component: (_, value) => (component = value)},
      g: {settings: {}},
      open: (...args) => opened.push(args)
    }
  }
  vm.runInNewContext(
    readFileSync(
      resolve(__dirname, '../../lnbits/static/js/components/lnbits-qrcode.js'),
      'utf8'
    ),
    context
  )
  const instance = {
    value: 'lnbc1qrcode',
    href,
    utils: {copyText: value => copied.push(value)}
  }
  for (const [name, getter] of Object.entries(component.computed || {})) {
    Object.defineProperty(instance, name, {get: getter.bind(instance)})
  }
  for (const [name, method] of Object.entries(component.methods)) {
    instance[name] = method.bind(instance)
  }
  const click = () => {
    const event = {
      prevented: false,
      preventDefault() {
        this.prevented = true
      },
      stopPropagation() {}
    }
    instance.clickQrCode(event)
    return event
  }
  return {instance, opened, copied, click}
}

test('web and wallet links are kept', () => {
  for (const href of [
    'https://checkout.example.com/pay/123',
    'http://localhost:5000/pay',
    'lightning:lnbc1qrcode',
    'LIGHTNING:LNBC1QRCODE',
    'bitcoin:bc1qaddress?amount=0.001',
    '  https://checkout.example.com/pay/123  '
  ]) {
    assert.equal(harness(href).instance.safeHref, href.trim())
  }
})

test('web links open in a new tab', () => {
  const {opened, copied, click} = harness('https://checkout.example.com/pay')
  assert.equal(click().prevented, true)
  assert.deepEqual(opened, [['https://checkout.example.com/pay', '_blank']])
  assert.deepEqual(copied, [])
})

test('lightning links use the default navigation', () => {
  const {opened, copied, click} = harness('lightning:lnbc1qrcode')
  assert.equal(click().prevented, false)
  assert.deepEqual(opened, [])
  assert.deepEqual(copied, [])
})

test('other values are not linked and copy the QR value on click', () => {
  for (const href of [
    '',
    'not a url',
    '/relative/path',
    'data:text/plain,hello',
    'ftp://example.com/file'
  ]) {
    const {instance, opened, copied, click} = harness(href)
    assert.equal(instance.safeHref, '')
    assert.equal(click().prevented, true)
    assert.deepEqual(opened, [])
    assert.deepEqual(copied, ['lnbc1qrcode'])
  }
})
