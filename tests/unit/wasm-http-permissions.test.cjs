const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {test} = require('node:test')
const vm = require('node:vm')

function editor(policies, editable = true) {
  let component, prompt, submit
  const window = {
    app: {component: (_, options) => (component = options)}
  }
  const Quasar = {
    Dialog: {
      create(options) {
        prompt = options.prompt
        return {onOk: callback => (submit = callback)}
      }
    }
  }
  vm.runInNewContext(
    readFileSync(
      'lnbits/static/js/components/lnbits-extension-permissions.js',
      'utf8'
    ),
    {window, Quasar, URL}
  )
  const permission = {id: 'http.request', policies}
  const instance = {
    permissions: [permission],
    editableHttpHosts: editable,
    $t: key => key,
    ...component.methods
  }
  instance.httpPermission = component.computed.httpPermission.call(instance)
  return {
    add(value) {
      instance.addHttpHost()
      if (!prompt?.isValid(value)) return false
      submit(value)
      return true
    },
    remove: host => instance.removeHttpHost(host),
    hosts: () =>
      Array.from(component.computed.displayItems.call(instance)[0].httpHosts)
  }
}

test('admins can add and remove HTTPS origins, including the last host', () => {
  const ui = editor(['https://api.example.com'])
  assert.ok(ui.add('https://HOOKS.example.org:8443/'))
  assert.deepEqual(ui.hosts(), [
    'https://api.example.com',
    'https://hooks.example.org:8443'
  ])
  ui.remove('https://hooks.example.org:8443')
  ui.remove('https://api.example.com')
  assert.deepEqual(ui.hosts(), [])
  assert.ok(ui.add('https://api.example.com:443'))
  assert.deepEqual(ui.hosts(), ['https://api.example.com'])
})

test('the editor rejects duplicate, invalid and path-specific hosts', () => {
  const ui = editor([{host: 'https://api.example.com'}])
  for (const value of [
    '',
    'https://API.example.com:443/',
    'http://example.org',
    'https://user@example.org',
    'https://*.example.org',
    'https://example.org:65536',
    'https://example.org:0',
    'https://example.org/../',
    'https://example.org?',
    'https://example.org#',
    'https://example.org/path',
    'https://example.org?token=secret',
    'https://example.org#fragment'
  ]) {
    assert.equal(ui.add(value), false)
  }
  assert.deepEqual(ui.hosts(), ['https://api.example.com'])
})

test('the read-only permission view leaves hosts unchanged', () => {
  const ui = editor(['https://api.example.com'], false)
  ui.remove('https://api.example.com')
  assert.equal(ui.add('https://other.example.com'), false)
  assert.deepEqual(ui.hosts(), ['https://api.example.com'])
})
