const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {test} = require('node:test')
const vm = require('node:vm')
const {MessageChannel} = require('node:worker_threads')

function frameHarness() {
  const window = {location: {pathname: '/ext/demo'}}
  const document = {head: {querySelector: () => null}}
  const fetch = async () => ({
    ok: true,
    text: async () => JSON.stringify({cameraPreview: true, frameUrl: '/next'})
  })
  vm.runInNewContext(
    readFileSync('lnbits/static/js/wasm-extension-component.js', 'utf8'),
    {window, document, fetch}
  )
  const component = window.WasmExtensionComponent
  const frame = {contentWindow: {}}
  const page = {
    ...component.data(),
    $refs: {frame},
    $route: {params: {extId: 'demo'}, path: '/ext/demo'},
    g: {},
    cameraPreview: true,
    frameUrl: '/live'
  }
  for (const [name, method] of Object.entries(component.methods))
    page[name] = method.bind(page)
  return {
    page,
    frame,
    ready: () => component.computed.cameraPreviewReady.call(page),
    load: (target = frame) => page.onFrameLoad({target}),
    connect: (source = frame.contentWindow) =>
      page.onWindowMessage({
        source,
        data: {type: 'lnbits-extension:connect'},
        ports: [
          {addEventListener() {}, start() {}, postMessage() {}, close() {}}
        ]
      }),
    unmount: () => component.beforeUnmount.call(page)
  }
}

test('the first load and a connected frame are both required, in either order', () => {
  for (const first of ['load', 'connect']) {
    const f = frameHarness()
    f[first]()
    assert.equal(f.ready(), false)
    if (first === 'connect') f.load()
    else f.connect()
    assert.equal(f.ready(), true)
    f.unmount()
    assert.equal(f.ready(), false)
  }
})

test('an error document or a reused frame URL cannot enable the camera', () => {
  const f = frameHarness()
  f.load()
  f.page.onWindowMessage({
    source: f.frame.contentWindow,
    data: {type: 'lnbits-extension:connect'}
  })
  assert.equal(f.ready(), false)
  f.connect()
  assert.equal(f.ready(), true)
  f.load()
  assert.equal(f.ready(), false)
  f.connect()
  assert.equal(f.ready(), false)
})

test('navigation discards stale loads and handshakes', async () => {
  const f = frameHarness()
  f.load()
  f.connect()
  const loading = f.page.loadFrameConfig()
  assert.equal(f.ready(), false)
  f.connect()
  f.load()
  await loading
  const next = {contentWindow: {}}
  f.page.$refs.frame = next
  f.load()
  f.connect()
  f.load(next)
  assert.equal(f.ready(), false)
  f.connect(next.contentWindow)
  assert.equal(f.ready(), true)
  f.load()
  assert.equal(f.ready(), true)
})

test('a static overlay can signal readiness without calling any bridge method', () => {
  const f = frameHarness()
  const parent = {
    postMessage(data, origin, ports) {
      assert.equal(origin, 'https://example.com')
      f.page.onWindowMessage({source: f.frame.contentWindow, data, ports})
    }
  }
  vm.runInNewContext(
    readFileSync('lnbits/static/js/wasm-camera-preview.js', 'utf8'),
    {
      window: {
        parent,
        location: {href: 'https://example.com/ext-frame/demo/0'}
      },
      URL,
      MessageChannel
    }
  )
  f.load()
  assert.equal(f.ready(), true)
  f.page.closeBridgePort()
})

function harness(getUserMedia) {
  const window = new EventTarget()
  const document = new EventTarget()
  const navigator = {mediaDevices: {getUserMedia}}
  vm.runInNewContext(
    readFileSync('lnbits/static/js/wasm-extension-component.js', 'utf8'),
    {window, document, navigator}
  )
  const component = window.WasmExtensionComponent.components.WasmCameraPreview
  const video = {srcObject: null, async play() {}}
  const errors = []
  const preview = {
    ...component.data(),
    $refs: {video},
    $q: {notify: ({message}) => errors.push(message)},
    $t: key => key
  }
  for (const [name, method] of Object.entries(component.methods))
    preview[name] = method.bind(preview)
  component.mounted.call(preview)
  const unmount = () => component.beforeUnmount.call(preview)
  return {preview, video, errors, window, document, unmount}
}

function camera() {
  const track = {
    stopped: false,
    stop() {
      this.stopped = true
    }
  }
  return {track, getTracks: () => [track]}
}

test('reloading a live or pending preview releases the camera', async () => {
  for (const pending of [false, true]) {
    const stream = camera()
    const {preview, video} = harness(async () => stream)
    const f = frameHarness()
    f.load()
    f.connect()
    f.page.$refs.preview = preview
    const started = preview.start()
    if (!pending) {
      await started
      assert.equal(preview.playing, true)
    }
    f.load()
    assert.equal(preview.session, null)
    assert.equal(f.ready(), false)
    await started
    assert.equal(stream.track.stopped, true)
    assert.equal(video.srcObject, null)
  }
})

test('only an explicit start requests video and never audio', async () => {
  const stream = camera()
  const requests = []
  const {preview, video} = harness(async constraints => {
    requests.push({...constraints})
    return stream
  })
  assert.equal(requests.length, 0)
  await preview.start()
  assert.deepEqual(requests, [{video: true, audio: false}])
  assert.equal(video.srcObject, stream)
  assert.equal(preview.playing, true)
  stream.track.onended()
  assert.equal(video.srcObject, null)
  assert.equal(preview.session, null)
})

test('late camera approval cannot replace a newer preview', async () => {
  let approve
  const previous = camera()
  const current = camera()
  const {preview, video, unmount} = harness(() =>
    approve ? current : new Promise(resolve => (approve = resolve))
  )
  const pending = preview.start()
  preview.stop()
  await preview.start()
  approve(previous)
  await pending
  assert.equal(previous.track.stopped, true)
  assert.equal(video.srcObject, current)
  unmount()
  assert.equal(current.track.stopped, true)
  assert.equal(video.srcObject, null)
})

test('page exit, fullscreen and unmount cancel pending access', async () => {
  for (const event of ['pagehide', 'fullscreenchange', 'unmount']) {
    const stream = camera()
    const {preview, video, window, document, unmount} = harness(
      async () => stream
    )
    const pending = preview.start()
    if (event === 'unmount') unmount()
    else
      (event === 'pagehide' ? window : document).dispatchEvent(new Event(event))
    await pending
    assert.equal(stream.track.stopped, true)
    assert.equal(video.srcObject, null)
  }
})

test('camera denial and playback failure reset the controls and release video', async () => {
  const stream = camera()
  const fail = async () => {
    throw new Error('device details')
  }
  const {preview, video, errors} = harness(() =>
    errors.length ? stream : fail()
  )
  video.play = fail
  await preview.start()
  assert.equal(preview.session, null)
  await preview.start()
  assert.equal(stream.track.stopped, true)
  assert.equal(video.srcObject, null)
  assert.deepEqual(errors, ['camera_preview_error', 'camera_preview_error'])
})
