const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {test} = require('node:test')
const {setImmediate: nextTurn} = require('node:timers/promises')
const vm = require('node:vm')

const read = 'wallet.payments.read'
const watch = 'wallet.payments.watch'

function bridge() {
  const calls = []
  const window = {}
  vm.runInNewContext(
    readFileSync('lnbits/static/js/wasm-extension-component.js', 'utf8'),
    {window}
  )
  const component = window.WasmExtensionComponent
  const parent = {
    ...component.data(),
    ...component.methods,
    bridge: {extensionId: 'demo', permissions: [watch, read]},
    g: {user: {wallets: [{id: 'w1', name: 'Cafe'}]}},
    async postExtensionPermission(path, body) {
      calls.push({path, body})
      if (path === 'check') return {permissions: body.permissions}
      return {grant: body}
    }
  }
  const request = id =>
    parent.requestExtensionPermissions({
      permissions: [{id, grant: {walletId: 'w1', history: true}}]
    })
  return {parent, calls, request}
}

test('wallet history and watch prompt for separate grants', async () => {
  const {parent, calls, request} = bridge()
  for (const id of [watch, read]) {
    const result = request(id)
    await nextTurn()
    assert.equal(parent.walletPaymentPrompt.show, true)
    assert.equal(parent.walletPaymentPrompt.history, id === read)
    assert.equal(parent.walletPaymentPrompt.walletName, 'Cafe')
    assert.equal(calls.at(-1).path, 'check')
    await parent.resolveWalletPaymentPrompt(true)
    assert.equal((await result).permissions[0].id, id)
    assert.equal(calls.at(-1).path, id.replaceAll('.', '-'))
    assert.equal(JSON.stringify(calls.at(-1).body), '{"wallet_id":"w1"}')
  }
})

test('history requests require user consent and permission on a private page', async () => {
  const {parent, calls, request} = bridge()
  const denied = assert.rejects(request(read), /denied/)
  await nextTurn()
  await parent.resolveWalletPaymentPrompt(false)
  await denied
  parent.bridge.public = true
  await assert.rejects(request(read), /Public pages/)
  parent.bridge.public = false
  parent.bridge.permissions = [watch]
  await assert.rejects(request(read), /missing permission/)
  assert.deepEqual(
    calls.map(call => call.path),
    ['check']
  )
})
