const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {test} = require('node:test')
const vm = require('node:vm')

function gallery() {
  const calls = []
  const window = {}
  const fetch = async (path, options) => {
    calls.push({path, ...options})
    return path.endsWith('get_thumbnail')
      ? new Response(new Blob(['image'], {type: 'image/png'}))
      : Response.json({id: 'photo'})
  }
  vm.runInNewContext(
    readFileSync('lnbits/static/js/wasm-extension-component.js', 'utf8'),
    {window, fetch, Blob, FormData}
  )
  const parent = {
    ...window.WasmExtensionComponent.methods,
    bridge: {
      extensionId: 'demo',
      assetFrame: 'private',
      permissions: ['assets']
    }
  }
  async function send(action, fields = {}) {
    let result
    await parent.handleBridgeRequest(
      {id: '1', type: 'lnbits-extension:request', action, ...fields},
      response => (result = response)
    )
    return result
  }
  return {calls, parent, send}
}

test('the parent sends files and returns blobs without sharing credentials', async () => {
  const {calls, send} = gallery()
  const file = new File(['image'], 'photo.png', {type: 'image/png'})
  const result = await send('assets.upload', {
    file,
    path: '/api/v1/assets',
    ext_id: 'other',
    user_id: 'other'
  })
  assert.equal(result.data.id, 'photo')
  assert.equal(calls[0].path, '/api/v1/wasm-assets/upload')
  assert.deepEqual([...calls[0].body.keys()], ['file'])
  assert.equal(calls[0].body.get('file').name, file.name)
  assert.equal(calls[0].headers['X-LNbits-Asset-Frame'], 'private')
  assert.equal(JSON.stringify(result).includes('private'), false)
  const thumb = await send('assets.get_thumbnail', {assetId: 'photo'})
  assert.equal(thumb.data.type, 'image/png')
  assert.equal(await thumb.data.text(), 'image')
  assert.deepEqual(JSON.parse(calls[1].body), {id: 'photo'})
})

test('asset bridge actions are allowlisted and public pages only read bytes', async () => {
  const {calls, parent, send} = gallery()
  assert.equal((await send('assets.../wallet')).ok, false)
  parent.bridge.public = true
  for (const action of ['list', 'get', 'upload', 'update', 'delete']) {
    assert.equal((await send('assets.' + action)).ok, false)
  }
  assert.equal(calls.length, 0)
  assert.equal(
    (await send('assets.get_thumbnail', {assetId: 'photo'})).ok,
    true
  )
  parent.bridge.permissions = []
  assert.equal((await send('assets.get_data')).ok, false)
  assert.equal(calls.length, 1)
})
