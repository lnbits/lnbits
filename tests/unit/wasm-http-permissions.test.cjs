const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {test} = require('node:test')
const {setImmediate: nextTurn} = require('node:timers/promises')
const vm = require('node:vm')

function editor(policies, editable = true, allowAny = false) {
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
  const permission = {id: 'http.request', policies, allow_any_https: allowAny}
  const instance = {
    permissions: [permission],
    editableHttpHosts: editable,
    $t: key => key,
    ...component.methods
  }
  instance.httpPermission = component.computed.httpPermission.call(instance)
  return {
    canConfigureTargets(permission, internalTargets) {
      return component.methods.isConfigurable.call(
        {internalTargets},
        permission
      )
    },
    selectInternalTarget(permission, targets, id, enabled) {
      component.methods.setInternalTarget.call(
        {permissions: [permission], internalTargets: targets},
        id,
        enabled
      )
    },
    display: permissions =>
      window.LNbitsExtensionPermissions.displayItems({permissions}),
    policies: () => Array.from(permission.policies),
    toggle: enabled => instance.setAllowAnyHttps(enabled),
    item: () => component.computed.displayItems.call(instance)[0],
    add(value) {
      prompt = null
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

test('allow any shows the warning and suspends the list without losing hosts', () => {
  const saved = [
    'https://api.example.com/v1',
    {host: 'https://other.example.com'}
  ]
  const ui = editor(saved)
  assert.equal(ui.item().allowAnyHttps, false)
  ui.toggle(true)
  assert.equal(ui.item().allowAnyHttps, true)
  assert.equal(ui.item().risk.level, 'high')
  assert.equal(ui.item().risk.warning, 'extension_permission_http_any_warning')
  assert.equal(ui.add('https://new.example.com'), false)
  ui.remove('https://api.example.com')
  ui.toggle(false)
  assert.equal(ui.item().allowAnyHttps, false)
  assert.equal(ui.item().risk.level, 'medium')
  assert.deepEqual(ui.policies(), saved)
  assert.ok(ui.add('https://new.example.com'))
})

test('read-only users cannot grant or revoke access to any destination', () => {
  for (const enabled of [false, true]) {
    const ui = editor([], false, enabled)
    ui.toggle(!enabled)
    assert.equal(ui.item().allowAnyHttps, enabled)
  }
})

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

test('a legacy path already grants the bare origin', () => {
  const ui = editor([{host: 'https://API.example.com:443/v1'}])
  assert.equal(ui.add('https://api.example.com/'), false)
  assert.deepEqual(ui.hosts(), ['https://api.example.com'])
})

test('removing the bare host also revokes access through a legacy path', () => {
  const ui = editor([
    'https://api.example.com',
    {host: 'https://api.example.com/api'}
  ])
  ui.remove('https://api.example.com')
  assert.deepEqual(ui.policies(), [])
})

test('removing an origin removes all aliases and preserves other policies', () => {
  const other = {host: 'https://api.example.com:8443/path', extra: true}
  const policies = [
    'https://api.example.com/api',
    {host: 'https://API.example.com:443/'},
    'https://api.example.com',
    other,
    'https://api.example.com:9443/'
  ]
  const ui = editor(policies)
  assert.deepEqual(ui.hosts(), [
    'https://api.example.com',
    'https://api.example.com:8443',
    'https://api.example.com:9443'
  ])
  ui.remove('https://api.example.com')
  assert.deepEqual(ui.policies(), [other, 'https://api.example.com:9443/'])
  assert.equal(ui.policies()[0], other)
  ui.remove('https://api.example.com:8443')
  ui.remove('https://api.example.com:9443')
  assert.deepEqual(ui.policies(), [])
  assert.equal(policies.length, 5)
})

test('malformed policies survive editing other hosts', () => {
  const invalid = [
    'invalid URL',
    {host: 'https://['},
    'https:///api.example.com',
    {host: 3},
    null
  ]
  const ui = editor([...invalid, 'https://api.example.com'])
  ui.remove('https://api.example.com')
  assert.deepEqual(ui.policies(), invalid)
  assert.deepEqual(ui.hosts(), [
    'invalid URL',
    'https://[',
    'https:///api.example.com'
  ])
})

test('the read-only permission view leaves hosts unchanged', () => {
  const policies = [
    'https://api.example.com/path',
    {host: 'https://API.example.com/'}
  ]
  const ui = editor(policies, false)
  ui.remove('https://api.example.com')
  assert.equal(ui.add('https://other.example.com'), false)
  assert.deepEqual(ui.hosts(), ['https://api.example.com'])
  assert.deepEqual(ui.policies(), policies)
})

function manager(releases = []) {
  const window = {}
  const requests = []
  const notices = []
  let confirm
  const api = {
    request(method, url, key, body) {
      if (url.endsWith('/releases')) return Promise.resolve({data: releases})
      return new Promise((resolve, reject) => {
        requests.push({method, url, key, body, resolve, reject})
      })
    }
  }
  vm.runInNewContext(
    readFileSync('lnbits/static/js/pages/extensions.js', 'utf8'),
    {
      window,
      LNbits: {
        api,
        utils: {
          notifyApiError: error => notices.push(error),
          confirmDialog: () => ({onOk: callback => (confirm = callback)})
        }
      },
      Quasar: {Notify: {create: notice => notices.push(notice)}}
    }
  )
  const page = {
    ...window.PageExtensions.data.call({$t: key => key}),
    ...window.PageExtensions.methods,
    g: {user: {admin: true, wallets: [{adminkey: 'test'}]}}
  }
  return {
    page,
    requests,
    notices,
    confirm: () => confirm(),
    async open(id) {
      await page.showManageExtension({id, isWasm: true, isInstalled: true})
      const request = requests.at(-1)
      // showManageExtension starts the permission load without awaiting it.
      return async result => {
        if (result instanceof Error) request.reject(result)
        else request.resolve(response(result))
        await nextTurn()
      }
    }
  }
}

test('Lightning address approval starts unchecked even without permissions', async () => {
  const release = {
    source_repo: 'demo',
    extension_type: 'wasm',
    can_select_ln_address: true,
    useForLightningAddresses: true,
    permissions: []
  }
  const {page, requests} = manager([release])
  page.getPaylinkHash = () => null
  for (const approve of [false, true]) {
    await page.showManageExtension({id: 'demo', isWasm: true})
    assert.equal(release.useForLightningAddresses, false)
    if (approve) release.useForLightningAddresses = true
    await page.installExtension(release)
    assert.equal(requests.at(-1).body.use_for_lightning_addresses, approve)
  }
  release.can_select_ln_address = false
  await page.installExtension(release)
  assert.equal(requests.at(-1).body.use_for_lightning_addresses, false)
})

test('installing a manifest requesting any HTTPS starts unchecked every time', async () => {
  const {page} = manager()
  const manifest = [{id: 'http.request', allow_any_https: true, policies: []}]
  for (const approve of [false, true]) {
    const result = page.confirmExtensionPermissions(manifest)
    assert.equal(page.permissionGrant.requestsAnyHttps, true)
    const permission = page.permissionGrant.permissions[0]
    assert.equal(permission.allow_any_https, false)
    assert.equal(manifest[0].allow_any_https, true)
    if (approve) permission.allow_any_https = true
    page.grantExtensionPermissions()
    assert.equal((await result)[0].allow_any_https, approve)
  }
})

function response(host) {
  return {
    data: {
      extension_permissions: [{id: 'http.request', policies: [host]}],
      user_permissions: {example: [{id: host}]}
    }
  }
}

test('a late A response cannot overwrite B or be submitted to B', async () => {
  const {page, open, requests} = manager()
  const a = await open('a')
  const b = await open('b')
  await b('https://b.example.com')
  await a('https://a.example.com')
  const save = page.saveManagedExtensionPermissions()
  const put = requests.at(-1)
  assert.equal(put.method, 'PUT')
  assert.equal(put.url, '/api/v1/extension/b/permissions')
  assert.equal(put.key, 'test')
  assert.equal(put.body.permissions[0].policies[0], 'https://b.example.com')
  assert.equal(
    page.managedExtensionPermissions.userPermissions.example[0].id,
    'https://b.example.com'
  )
  put.resolve(response('https://b.example.com'))
  await save
})

test('A → B → A ignores stale loads and errors while the new editor loads', async () => {
  const {page, open, notices} = manager()
  const a = await open('a')
  const b = await open('b')
  const reopened = await open('a')
  await a('https://old.example.com')
  await b(new Error('stale'))
  const editor = page.managedExtensionPermissions
  assert.equal(editor.loading, true)
  assert.equal(editor.extensionPermissions.length, 0)
  assert.deepEqual(notices, [])
  await reopened('https://new.example.com')
  assert.equal(editor.loading, false)
  assert.equal(
    editor.extensionPermissions[0].policies[0],
    'https://new.example.com'
  )
})

test('save requires a completed load for the selected extension and an admin', async () => {
  const {page, open, requests} = manager()
  const a = await open('a')
  page.saveManagedExtensionPermissions()
  await a('https://a.example.com')
  page.selectedExtension.id = 'b'
  page.saveManagedExtensionPermissions()
  page.selectedExtension.id = 'a'
  page.g.user.admin = false
  page.saveManagedExtensionPermissions()
  assert.deepEqual(
    requests.map(r => r.method),
    ['GET']
  )
})

test('an old save cannot update a reopened editor or clear its saving flag', async () => {
  const {page, open, requests, notices} = manager()
  const a = await open('a')
  await a('https://old.example.com')
  const first = page.saveManagedExtensionPermissions()
  const oldPut = requests.at(-1)
  const reopened = await open('a')
  await reopened('https://new.example.com')
  const second = page.saveManagedExtensionPermissions()
  const newPut = requests.at(-1)
  oldPut.resolve(response('https://old.example.com'))
  await first
  const editor = page.managedExtensionPermissions
  assert.equal(editor.savingExtensionPermissions, true)
  assert.equal(
    editor.extensionPermissions[0].policies[0],
    'https://new.example.com'
  )
  assert.deepEqual(notices, [])
  newPut.resolve(response('https://saved.example.com'))
  await second
  assert.equal(editor.savingExtensionPermissions, false)
  assert.equal(
    editor.extensionPermissions[0].policies[0],
    'https://saved.example.com'
  )
  assert.equal(notices.length, 1)
})

test('a late user grant update cannot reload another extension’s editor', async () => {
  const {page, open, requests, notices} = manager()
  const a = await open('a')
  await a('https://a.example.com')
  const save = page.saveUserPermissionGrant({
    key: 'grant',
    permissionId: 'wallet.pay_invoice_background',
    walletId: 'wallet',
    grant: {max_amount: 1, _original: {max_amount: 2}}
  })
  const post = requests.at(-1)
  assert.equal(post.method, 'POST')
  const b = await open('b')
  await b('https://b.example.com')
  post.resolve({})
  await nextTurn()
  assert.deepEqual(
    requests.map(r => r.method),
    ['GET', 'POST', 'GET']
  )
  assert.deepEqual(notices, [])
  await save
})

test('confirming a stale removal cannot delete a grant from another extension', async () => {
  const {page, open, requests, confirm} = manager()
  const a = await open('a')
  await a('https://a.example.com')
  page.deleteUserPermissionGrant({key: 'grant', grantId: 'grant'})
  await open('b')
  confirm()
  assert.deepEqual(
    requests.map(r => r.method),
    ['GET', 'GET']
  )
})

test('sorts grouped permissions by effective risk, then existing display order', () => {
  const {display} = editor([])
  const permissions = [
    {id: 'ext.storage.write'},
    {id: 'scheduler.user'},
    {id: 'websocket.listen'},
    {id: 'ui.storage.local'},
    {id: 'websocket.connect'},
    {id: 'wallet.list'},
    {id: 'http.request', allow_any_https: true},
    {id: 'ext.storage.read'}
  ]
  assert.deepEqual(
    Array.from(display(permissions), item => item.id),
    [
      'http.request',
      'wallet.list',
      'websocket.listen',
      'websocket.connect',
      'ext.storage.read_write',
      'scheduler.user',
      'ui.storage.local'
    ]
  )
  permissions[6].allow_any_https = false
  assert.equal(display(permissions)[0].id, 'wallet.list')
})

test('internal WebSocket targets require individual opt-in', async () => {
  const {page} = manager()
  const ui = editor([])
  const declared = {
    id: 'websocket.connect_internal',
    policies: [{id: 'relay'}, {id: 'other'}]
  }
  const grant = page.confirmExtensionPermissions([declared])
  const {permissions, internalTargets} = page.permissionGrant
  const draft = permissions[0]
  assert.equal(draft.policies.length, 0)
  assert.deepEqual(Array.from(internalTargets), ['relay', 'other'])
  assert.ok(ui.canConfigureTargets(draft, internalTargets))
  assert.ok(!ui.canConfigureTargets(draft, []))
  assert.equal(page.extensionPermissionsHaveEditableLimits(permissions), true)
  for (const id of ['other', 'relay', 'undeclared']) {
    ui.selectInternalTarget(draft, internalTargets, id, true)
  }
  ui.selectInternalTarget(draft, internalTargets, 'other', false)
  const [item] = ui.display(permissions)
  assert.equal(item.risk.level, 'medium')
  assert.deepEqual(
    Array.from(item.badges, b => b.key),
    ['relay']
  )
  page.grantExtensionPermissions()
  assert.deepEqual(
    Array.from((await grant)[0].policies, p => p.id),
    ['relay']
  )
  assert.equal(declared.policies.length, 2)
})

test('Configure badge follows visible editors and their edit permissions', () => {
  let component
  const window = {app: {component: (_, options) => (component = options)}}
  vm.runInNewContext(
    readFileSync(
      'lnbits/static/js/components/lnbits-extension-permissions.js',
      'utf8'
    ),
    {window, URL}
  )
  const policy = {
    table: 'logs',
    source_table: 'orders',
    source_id_field: 'order_id'
  }
  for (const [id, flag] of [
    ['http.request', 'editableHttpHosts'],
    ['scheduler.user', 'editableSchedulerUserLimits'],
    ['ext.storage.append_public', 'editableAppendPublicLimits'],
    ['websocket.publish', 'editableWebsocketPublishLimits']
  ]) {
    const permissions = [{id, policies: [policy]}]
    if (id === 'websocket.publish')
      permissions.push({id: 'websocket.subscribe'})
    const ctx = {permissions, $t: key => key, ...component.methods}
    const item = () => component.computed.displayItems.call(ctx)[0]
    assert.ok(!ctx.isConfigurable(item()), id)
    ctx[flag] = true
    assert.ok(ctx.isConfigurable(item()), id)
    permissions[0].policies = []
    assert.equal(Boolean(ctx.isConfigurable(item())), id === 'http.request', id)
  }
})
