window.WasmExtensionComponent = {
  components: {
    WasmCameraPreview: {
      template: `
        <video ref="video" muted playsinline disablepictureinpicture
          class="absolute-full fit no-pointer-events" style="object-fit: cover"
        ></video>
        <q-btn
          class="absolute-top-right q-ma-sm" style="z-index: 1"
          unelevated no-caps
          :color="session ? 'negative' : 'primary'"
          :icon="session ? 'videocam_off' : 'videocam'"
          :label="$t(playing ? 'camera_preview_stop' : session ? 'cancel' : 'camera_preview_start')"
          @click="session ? stop() : start()"
        ></q-btn>
      `,
      data() {
        return {session: null, playing: false}
      },
      mounted() {
        window.addEventListener('pagehide', this.stop)
        document.addEventListener('fullscreenchange', this.stop)
      },
      beforeUnmount() {
        window.removeEventListener('pagehide', this.stop)
        document.removeEventListener('fullscreenchange', this.stop)
        this.stop()
      },
      methods: {
        async start() {
          const session = Symbol()
          this.session = session
          try {
            const stream = await navigator.mediaDevices.getUserMedia({
              video: true,
              audio: false
            })
            // The browser prompt can outlive the page or a cancelled request.
            if (session !== this.session) {
              stream.getTracks().forEach(track => track.stop())
              return
            }
            const video = this.$refs.video
            video.srcObject = stream
            for (const track of stream.getTracks()) track.onended = this.stop
            await video.play()
            if (session === this.session) this.playing = true
          } catch {
            if (session !== this.session) return
            this.stop()
            this.$q.notify({
              type: 'negative',
              message: this.$t('camera_preview_error')
            })
          }
        },
        stop() {
          this.session = null
          this.playing = false
          const video = this.$refs.video
          const stream = video.srcObject
          if (!stream) return
          for (const track of stream.getTracks()) {
            track.onended = null
            track.stop()
          }
          video.srcObject = null
        }
      }
    }
  },
  template: `
    <div
      class="wasm-extension-page relative-position"
      :class="{'wasm-hide-header': g.hideWasmHeader}"
    >
      <wasm-camera-preview v-if="cameraPreviewReady" ref="preview"></wasm-camera-preview>
      <q-inner-loading :showing="loading && !frameUrl">
        <q-spinner-dots size="40px"></q-spinner-dots>
      </q-inner-loading>
      <q-banner v-if="error" class="q-ma-md bg-negative text-white">
        {{ error }}
      </q-banner>
      <iframe
        v-else-if="frameUrl"
        ref="frame"
        :key="frameUrl"
        class="wasm-extension-frame"
        :class="{'relative-position': cameraPreview}"
        @load="onFrameLoad"
        :src="frameUrl"
        :title="extensionName || 'Extension'"
        sandbox="allow-scripts allow-pointer-lock"
        allow="clipboard-write; autoplay; pointer-lock; fullscreen"
        allowfullscreen
        referrerpolicy="no-referrer"
      ></iframe>
      <q-dialog v-model="cameraPrompt.show" persistent>
        <q-card style="width: min(520px, calc(100vw - 32px)); max-width: 520px">
          <q-card-section>
            <div class="text-h6">Camera access</div>
          </q-card-section>
          <q-card-section class="q-pt-none">
            {{ cameraPrompt.extensionName }} wants to access the camera to scan a QR code.
          </q-card-section>
          <q-card-actions align="right">
            <q-btn
              flat
              color="negative"
              label="Deny"
              @click="resolveCameraPrompt('deny')"
            ></q-btn>
            <q-btn
              flat
              color="primary"
              label="Allow"
              @click="resolveCameraPrompt('allow')"
            ></q-btn>
            <q-btn
              unelevated
              color="primary"
              label="Allow and Remember"
              @click="resolveCameraPrompt('allow_remember')"
            ></q-btn>
          </q-card-actions>
        </q-card>
      </q-dialog>
      <q-dialog v-model="backgroundPaymentPrompt.show" persistent>
        <q-card style="width: min(560px, calc(100vw - 32px)); max-width: 560px">
          <q-card-section>
            <div class="text-h6">Background payments</div>
          </q-card-section>
          <q-card-section class="q-pt-none q-gutter-md">
            <div>
              {{ backgroundPaymentPrompt.extensionName }} wants permission to make
              background payments from
              <strong>{{ backgroundPaymentPrompt.walletName }}</strong>.
            </div>
            <q-banner dense rounded class="bg-warning text-dark">
              This permission can move funds later without an active click.
            </q-banner>
            <q-input
              v-model.number="backgroundPaymentPrompt.form.maxAmount"
              type="number"
              label="Max payment amount (sats)"
              min="1"
              dense
              outlined
            ></q-input>
            <q-select
              v-model="backgroundPaymentPrompt.form.destinationPolicy"
              :options="backgroundPaymentDestinationOptions"
              emit-value
              map-options
              label="Allowed destinations"
              dense
              outlined
            ></q-select>
          </q-card-section>
          <q-card-actions align="right">
            <q-btn
              flat
              color="negative"
              label="Deny"
              @click="resolveBackgroundPaymentPrompt(false)"
            ></q-btn>
            <q-btn
              unelevated
              color="primary"
              label="Allow"
              @click="resolveBackgroundPaymentPrompt(true)"
            ></q-btn>
          </q-card-actions>
        </q-card>
      </q-dialog>
      <q-dialog v-model="walletPaymentPrompt.show" persistent>
        <q-card style="width: min(520px, calc(100vw - 32px)); max-width: 520px">
          <q-card-section>
            <div class="text-h6">
              {{ walletPaymentPrompt.history ? 'Read wallet payment history' : 'Watch wallet payments' }}
            </div>
          </q-card-section>
          <q-card-section class="q-pt-none q-gutter-md">
            <div>
              {{ walletPaymentPrompt.extensionName }} wants permission to
              {{ walletPaymentPrompt.history ? 'read the payment history of' : 'receive payment notifications for' }}
              <strong>{{ walletPaymentPrompt.walletName }}</strong>.
            </div>
            <q-banner dense rounded class="bg-warning text-dark">
              <template v-if="walletPaymentPrompt.history">
                The extension can read past and future incoming and outgoing payments,
                including amounts, fees, payment hashes, dates, statuses, memos and tags.
                Access continues in the background until you revoke it in My Grants.
              </template>
              <template v-else>
                This permission exposes payment metadata for this wallet to the extension.
              </template>
            </q-banner>
          </q-card-section>
          <q-card-actions align="right">
            <q-btn
              flat
              color="negative"
              label="Deny"
              @click="resolveWalletPaymentPrompt(false)"
            ></q-btn>
            <q-btn
              unelevated
              color="primary"
              label="Allow"
              @click="resolveWalletPaymentPrompt(true)"
            ></q-btn>
          </q-card-actions>
        </q-card>
      </q-dialog>
      <q-dialog v-model="newTabPrompt.show" persistent>
        <q-card style="width: min(560px, calc(100vw - 32px)); max-width: 560px">
          <q-card-section>
            <div class="text-h6">Open link</div>
          </q-card-section>
          <q-card-section class="q-pt-none q-gutter-md">
            <div>
              {{ newTabPrompt.extensionName }} wants to open this link in a new
              tab.
            </div>
            <div
              class="text-body1 text-weight-medium text-dark bg-grey-2 q-pa-sm rounded-borders"
              style="word-break: break-all"
            >
              {{ newTabPrompt.url }}
            </div>
            <q-banner
              v-if="newTabPrompt.external"
              dense
              rounded
              class="bg-warning text-dark"
            >
              This link is not on the same domain as this LNbits page.
            </q-banner>
          </q-card-section>
          <q-card-actions align="right">
            <q-btn
              flat
              color="negative"
              label="Cancel"
              @click="resolveNewTabPrompt(false)"
            ></q-btn>
            <q-btn
              flat
              color="primary"
              icon="content_copy"
              label="Copy Link"
              @click="copyNewTabLink"
            ></q-btn>
            <q-btn
              unelevated
              color="primary"
              label="Open New Tab"
              @click="resolveNewTabPrompt(true)"
            ></q-btn>
          </q-card-actions>
        </q-card>
      </q-dialog>
    </div>
  `,
  data() {
    return {
      allowedPaymentHashes: new Set(),
      bridge: {
        apiRoutes: [],
        extensionId: '',
        permissions: [],
        public: false,
        query: {},
        routeParams: {}
      },
      bridgePort: null,
      downloadReaders: new Set(),
      themeObserver: null,
      lastTheme: '',
      cameraPreview: false,
      cameraPrompt: {
        extensionName: '',
        reject: null,
        resolve: null,
        show: false
      },
      backgroundPaymentDestinationOptions: [
        {
          label: 'Only transfers to my wallets',
          value: 'own_wallets_only'
        },
        {
          label: 'Allow external payments',
          value: 'external_allowed'
        }
      ],
      backgroundPaymentPrompt: {
        extensionName: '',
        form: {
          destinationPolicy: 'own_wallets_only',
          maxAmount: 0
        },
        reject: null,
        resolve: null,
        show: false,
        walletId: '',
        walletName: ''
      },
      walletPaymentPrompt: {
        extensionName: '',
        history: false,
        reject: null,
        resolve: null,
        show: false,
        walletId: '',
        walletName: ''
      },
      newTabPrompt: {
        extensionName: '',
        external: false,
        reject: null,
        resolve: null,
        show: false,
        url: ''
      },
      error: '',
      extensionName: '',
      frameLoads: 0,
      frameUrl: '',
      handleWindowMessage: null,
      loading: false,
      loadId: 0,
      paymentSubscriptions: new Map(),
      websocketSubscriptions: new Map()
    }
  },
  computed: {
    cameraPreviewReady() {
      // Error documents also fire load. Only the first load can use this token.
      return this.cameraPreview && this.frameLoads === 1 && !!this.bridgePort
    }
  },
  created() {
    this.handleWindowMessage = event => this.onWindowMessage(event)
    window.addEventListener('message', this.handleWindowMessage)
  },
  mounted() {
    this.themeObserver = new MutationObserver(() => this.publishTheme())
    for (const element of [document.documentElement, document.body]) {
      this.themeObserver.observe(element, {
        attributes: true,
        attributeFilter: ['class', 'style', 'data-theme']
      })
    }
  },
  beforeUnmount() {
    this.loadId++
    this.cameraPreview = false
    this.g.hideWasmHeader = false
    this.updateWebManifest(false)
  },
  unmounted() {
    this.themeObserver?.disconnect()
    window.removeEventListener('message', this.handleWindowMessage)
    this.rejectCameraPrompt('Camera scan cancelled.')
    this.rejectBackgroundPaymentPrompt(
      'Background payment permission cancelled.'
    )
    this.rejectWalletPaymentPrompt('Wallet payment permission cancelled.')
    this.rejectNewTabPrompt('Open link cancelled.')
    this.closeBridgePort()
  },
  watch: {
    '$route.fullPath': {
      immediate: true,
      handler() {
        this.loadFrameConfig()
      }
    }
  },
  methods: {
    emptyBridge() {
      return {
        apiRoutes: [],
        extensionId: '',
        permissions: [],
        public: false,
        query: {},
        routeParams: {}
      }
    },
    currentTheme() {
      const style = window.getComputedStyle(document.body)
      const colors = {}
      for (const name of [
        'primary',
        'secondary',
        'accent',
        'positive',
        'negative',
        'info',
        'warning',
        'dark',
        'dark-page'
      ]) {
        const value = style.getPropertyValue(`--q-${name}`).trim()
        if (value.length <= 128 && CSS.supports('color', value))
          colors[name] = value
      }
      return {
        dark: Boolean(this.$q.dark.isActive),
        name: String(document.body.dataset.theme || ''),
        gradient: document.body.classList.contains('gradient-bg'),
        colors
      }
    },
    publishTheme() {
      if (!this.bridgePort) return
      const theme = this.currentTheme()
      const signature = JSON.stringify(theme)
      if (signature === this.lastTheme) return
      this.lastTheme = signature
      this.sendBridgeEvent({event: 'ui.theme', data: theme})
    },
    plainBridgeContext() {
      return {
        extensionId: String(this.bridge.extensionId || ''),
        public: Boolean(this.bridge.public),
        theme: this.currentTheme(),
        routeParams: this.plainValue(this.bridge.routeParams || {}),
        query: this.plainValue(this.bridge.query || {})
      }
    },
    hasBridgePermission(permission) {
      return (this.bridge.permissions || []).includes(permission)
    },
    cameraPromptStorageKey() {
      return `lnbits.ext.permissions.${this.bridge.extensionId}.ui.camera.scan_qr`
    },
    emptyBackgroundPaymentPrompt() {
      return {
        extensionName: '',
        form: {
          destinationPolicy: 'own_wallets_only',
          maxAmount: 0
        },
        reject: null,
        resolve: null,
        show: false,
        walletId: '',
        walletName: ''
      }
    },
    emptyCameraPrompt() {
      return {
        extensionName: '',
        reject: null,
        resolve: null,
        show: false
      }
    },
    emptyWalletPaymentPrompt() {
      return {
        extensionName: '',
        history: false,
        reject: null,
        resolve: null,
        show: false,
        walletId: '',
        walletName: ''
      }
    },
    emptyNewTabPrompt() {
      return {
        extensionName: '',
        external: false,
        reject: null,
        resolve: null,
        show: false,
        url: ''
      }
    },
    plainValue(value) {
      try {
        return JSON.parse(JSON.stringify(value))
      } catch (_error) {
        return {}
      }
    },
    updateWebManifest(enabled) {
      const current = document.head.querySelector(
        'link[rel="manifest"][href^="/ext-manifest/"]'
      )
      const path = window.location.pathname
      const href =
        enabled && path.startsWith(`/ext/${this.$route.params.extId}/`)
          ? path.replace('/ext/', '/ext-manifest/').replace(/\/$/, '')
          : null
      if (current?.getAttribute('href') === href) return
      current?.remove()
      if (!href) return
      const link = document.createElement('link')
      link.rel = 'manifest'
      link.href = href
      document.head.appendChild(link)
    },
    async loadFrameConfig() {
      const extId = String(this.$route.params.extId || '')
      const loadId = ++this.loadId
      if (loadId > 1) this.updateWebManifest(false)
      this.loading = true
      this.error = ''
      this.cameraPreview = false
      this.frameLoads = 0
      this.frameUrl = ''
      this.bridge = this.emptyBridge()
      this.allowedPaymentHashes.clear()
      this.rejectCameraPrompt('Camera scan cancelled.')
      this.rejectBackgroundPaymentPrompt(
        'Background payment permission cancelled.'
      )
      this.rejectWalletPaymentPrompt('Wallet payment permission cancelled.')
      this.rejectNewTabPrompt('Open link cancelled.')
      this.closeBridgePort()

      try {
        const response = await fetch(
          `/api/v1/ext/${encodeURIComponent(extId)}/_ui/frame`,
          {
            method: 'POST',
            headers: {'content-type': 'application/json'},
            credentials: 'same-origin',
            body: JSON.stringify({
              path: this.$route.path,
              query: this.$route.query || {}
            })
          }
        )
        const text = await response.text()
        let data = {}
        if (text) {
          try {
            data = JSON.parse(text)
          } catch (_error) {
            data = {detail: text}
          }
        }
        if (!response.ok) {
          throw new Error(data?.detail || 'Failed to load extension page.')
        }
        if (loadId !== this.loadId) return

        this.bridge = data.bridge || this.emptyBridge()
        this.cameraPreview =
          data.cameraPreview === true && window.self === window.top
        this.g.hideWasmHeader =
          this.bridge.public === true && data.hideHeader === true
        this.bridge.webManifest =
          this.bridge.public === true && data.webManifest === true
        this.updateWebManifest(this.bridge.webManifest)
        this.extensionName = data.extension?.name || extId
        this.frameUrl = data.frameUrl
      } catch (error) {
        if (loadId !== this.loadId) return
        this.g.hideWasmHeader = false
        this.updateWebManifest(false)
        console.error('[lnbits wasm extension] Failed to load frame.', error)
        this.error = error instanceof Error ? error.message : String(error)
      } finally {
        if (loadId === this.loadId) {
          this.loading = false
        }
      }
    },
    onFrameLoad(event) {
      if (!this.frameUrl || event.target !== this.$refs.frame) return
      this.frameLoads++
      if (this.cameraPreview && this.frameLoads > 1) {
        this.$refs.preview?.stop()
        this.closeBridgePort()
      }
    },
    extensionFrameWindow() {
      return this.$refs.frame?.contentWindow
    },
    sendResponse(reply, id, payload) {
      reply({
        type: 'lnbits-extension:response',
        id,
        ...payload
      })
    },
    allowedApiRoute(method, path) {
      let url
      try {
        url = new URL(path, window.location.origin)
      } catch (_error) {
        return false
      }
      if (url.origin !== window.location.origin) return false

      method = String(method || 'GET').toUpperCase()
      return (this.bridge.apiRoutes || []).some(route => {
        return (
          route.method === method &&
          new RegExp(route.pattern).test(url.pathname)
        )
      })
    },
    extensionRoute(path) {
      let url
      try {
        url = new URL(String(path || ''), window.location.origin)
      } catch (_error) {
        throw new Error('Invalid extension route.')
      }
      if (url.origin !== window.location.origin) {
        throw new Error('Extension route must stay on this server.')
      }

      const basePath = `/ext/${encodeURIComponent(this.bridge.extensionId)}`
      if (
        url.pathname !== basePath &&
        !url.pathname.startsWith(`${basePath}/`)
      ) {
        throw new Error('Extension route must stay inside this extension.')
      }
      return `${url.pathname}${url.search}${url.hash}`
    },
    replaceExtensionRoute(message) {
      return this.$router.replace(this.extensionRoute(message.path))
    },
    newTabUrl(rawUrl) {
      const raw = String(rawUrl || '').trim()
      if (!raw) {
        throw new Error('Open link needs a URL.')
      }

      let url
      try {
        url = new URL(raw, window.location.href)
      } catch (_error) {
        throw new Error('Invalid open link URL.')
      }

      if (!['http:', 'https:'].includes(url.protocol)) {
        throw new Error('Only HTTP and HTTPS links can be opened.')
      }
      if (url.username || url.password) {
        throw new Error('Links with embedded credentials cannot be opened.')
      }

      return {
        external: url.origin !== window.location.origin,
        url: url.href
      }
    },
    openNewTab(message) {
      return this.promptNewTabOpen(this.newTabUrl(message.url || message.href))
    },
    promptNewTabOpen(link) {
      if (this.newTabPrompt.show) {
        throw new Error('Open link prompt is already open.')
      }

      return new Promise((resolve, reject) => {
        this.newTabPrompt = {
          extensionName:
            this.extensionName || this.bridge.extensionId || 'This extension',
          external: link.external,
          reject,
          resolve,
          show: true,
          url: link.url
        }
      })
    },
    resolveNewTabPrompt(approved) {
      const prompt = this.newTabPrompt
      if (!prompt.show) return
      this.newTabPrompt = this.emptyNewTabPrompt()

      if (!approved) {
        prompt.reject?.(new Error('Open link denied by user.'))
        return
      }

      try {
        window.open(prompt.url, '_blank', 'noopener,noreferrer')
        prompt.resolve?.({
          external: prompt.external,
          opened: true,
          url: prompt.url
        })
      } catch (error) {
        prompt.reject?.(error)
      }
    },
    rejectNewTabPrompt(message) {
      const reject = this.newTabPrompt.reject
      this.newTabPrompt = this.emptyNewTabPrompt()
      reject?.(new Error(message))
    },
    async copyNewTabLink() {
      const prompt = this.newTabPrompt
      if (!prompt.show || !prompt.url) return

      try {
        await navigator.clipboard.writeText(prompt.url)
        this.notify({
          level: 'positive',
          message: 'Link copied.'
        })
      } catch (_error) {
        this.notify({
          level: 'negative',
          message: 'Could not copy link.'
        })
      }
    },
    bridgeSessionStorageKey(rawKey) {
      const key = String(rawKey || '').trim()
      if (!key || key.length > 128 || !/^[A-Za-z0-9._:-]+$/.test(key)) {
        throw new Error('Invalid extension session key.')
      }
      return `lnbits.ext.session.${this.bridge.extensionId}.${key}`
    },
    getBridgeSessionValue(message) {
      const key = this.bridgeSessionStorageKey(message.key)
      return {value: window.sessionStorage.getItem(key) || ''}
    },
    setBridgeSessionValue(message) {
      const key = this.bridgeSessionStorageKey(message.key)
      const value = String(message.value || '')
      if (value.length > 4096) {
        throw new Error('Extension session value is too large.')
      }
      window.sessionStorage.setItem(key, value)
      return {ok: true}
    },
    async localBridgeStorage(message) {
      if (!this.hasBridgePermission('ui.storage.local')) {
        throw new Error('Persistent extension storage is not permitted.')
      }
      const key = message.key
      if (typeof key !== 'string' || !/^[A-Za-z0-9._:-]{1,128}$/.test(key)) {
        throw new Error('Invalid extension storage key.')
      }
      const scope = () =>
        JSON.stringify([
          this.bridge.extensionId,
          this.g?.user?.id || null,
          this.$route.path,
          this.bridge.webManifest
        ])
      const initialScope = scope()
      const namespace = JSON.stringify([
        this.bridge.extensionId,
        this.g?.user?.id || null
      ])
      const digest = await window.crypto.subtle.digest(
        'SHA-256',
        new TextEncoder().encode(namespace)
      )
      if (
        scope() !== initialScope ||
        !this.hasBridgePermission('ui.storage.local')
      ) {
        throw new Error('Extension storage context changed.')
      }
      const storageKey =
        'lnbits.ext.local.' +
        this.bridge.extensionId +
        '.' +
        Array.from(new Uint8Array(digest), b =>
          b.toString(16).padStart(2, '0')
        ).join('')
      // Share receipts across launch URLs but keep the exact path in the guard above.
      const path = this.bridge.webManifest
        ? this.$route.path.replace(/\/$/, '')
        : this.$route.path
      const entryKey = JSON.stringify([path, key])
      const now = Date.now()
      const ttl = 180 * 24 * 60 * 60 * 1000
      const bytes = value => new TextEncoder().encode(value).length
      const entries = Object.create(null)
      const raw = window.localStorage.getItem(storageKey)
      if (raw && raw.length <= 65536) {
        try {
          const stored = JSON.parse(raw)
          if (stored && typeof stored === 'object' && !Array.isArray(stored)) {
            for (const [name, record] of Object.entries(stored).slice(0, 128)) {
              if (
                record &&
                typeof record.value === 'string' &&
                bytes(record.value) <= 1024 &&
                Number.isSafeInteger(record.expires) &&
                record.expires > now &&
                record.expires <= now + ttl
              ) {
                entries[name] = record
              }
            }
          }
        } catch (_) {
          /* Discard malformed optional browser state. */
        }
      }
      if (message.action === 'storage.local.set') {
        if (typeof message.value !== 'string' || bytes(message.value) > 1024) {
          throw new Error('Extension storage value is too large or invalid.')
        }
        entries[entryKey] = {value: message.value, expires: now + ttl}
      } else if (message.action === 'storage.local.remove') {
        delete entries[entryKey]
      }
      const encoded = JSON.stringify(entries)
      if (Object.keys(entries).length > 128 || bytes(encoded) > 65536) {
        throw new Error('Extension storage quota exceeded.')
      }
      if (Object.keys(entries).length)
        window.localStorage.setItem(storageKey, encoded)
      else window.localStorage.removeItem(storageKey)
      return message.action === 'storage.local.get'
        ? {value: entries[entryKey]?.value || ''}
        : {ok: true}
    },
    async callAsset(message) {
      const action = message.action
      const binary = ['assets.get_data', 'assets.get_thumbnail'].includes(
        action
      )
      if (
        !this.hasBridgePermission('assets') ||
        !this.bridge.assetFrame ||
        (!binary &&
          (this.bridge.public ||
            ![
              'assets.upload',
              'assets.list',
              'assets.get',
              'assets.update',
              'assets.delete'
            ].includes(action)))
      ) {
        throw new Error('Asset action is not allowed.')
      }

      let path = '/api/v1/wasm-assets/' + action.slice(7)
      const headers = {'X-LNbits-Asset-Frame': this.bridge.assetFrame}
      let body
      if (action === 'assets.upload') {
        if (!(message.file instanceof Blob))
          throw new Error('Expected an image file.')
        body = new FormData()
        body.append(
          'file',
          message.file,
          message.name || message.file.name || 'image'
        )
        if (message.isPublic === true) path += '?public_asset=true'
      } else {
        headers['content-type'] = 'application/json'
        const fields =
          action === 'assets.list'
            ? {limit: message.limit, offset: message.offset}
            : {id: message.assetId}
        if (action === 'assets.update') {
          fields.name = message.name
          fields.is_public = message.isPublic
        }
        body = JSON.stringify(fields)
      }
      const response = await fetch(path, {
        method: 'POST',
        credentials: 'same-origin',
        redirect: 'error',
        headers,
        body
      })
      if (!response.ok) {
        const error = await response.json().catch(() => ({}))
        throw new Error(
          typeof error.detail === 'string'
            ? error.detail
            : 'Asset request failed.'
        )
      }
      return binary ? response.blob() : response.json()
    },
    async callApi(message) {
      const method = String(message.method || 'GET').toUpperCase()
      const path = String(message.path || '')
      if (!this.allowedApiRoute(method, path)) {
        throw new Error('Extension API route is not allowed.')
      }

      const loadId = this.loadId
      const port = this.bridgePort
      const options = {
        method,
        headers: {},
        redirect: 'error',
        credentials: 'same-origin'
      }
      if (message.body !== undefined && message.body !== null) {
        options.headers['content-type'] = 'application/json'
        options.body = JSON.stringify(message.body)
      }

      const response = await fetch(
        new URL(path, window.location.origin),
        options
      )
      if (response.headers.has('content-disposition')) {
        return this.downloadAttachment(response, loadId, port)
      }
      const text = await response.text()
      let data = text
      if (text) {
        try {
          data = JSON.parse(text)
        } catch (_error) {
          data = text
        }
      }
      if (!response.ok) {
        throw new Error(
          typeof data === 'object' && data.detail ? data.detail : text
        )
      }
      this.rememberPaymentHashes(data)
      return data
    },
    notify(message) {
      const level = ['positive', 'negative', 'warning', 'info'].includes(
        message.level
      )
        ? message.level
        : 'info'
      if (window.Quasar?.Notify) {
        window.Quasar.Notify.create({
          color: level,
          message: String(message.message || '')
        })
      }
    },
    async scanQrCode() {
      if (!this.hasBridgePermission('ui.camera.scan_qr')) {
        throw new Error('Extension is missing scanner permission.')
      }
      if (!this.g) {
        throw new Error('LNbits scanner is not available.')
      }
      if (this.g.scanner) {
        throw new Error('A scanner is already active.')
      }
      await this.requireCameraScanApproval()
      if (this.g.scanner) {
        throw new Error('A scanner is already active.')
      }

      return new Promise((resolve, reject) => {
        let completed = false

        const cleanup = () => {
          window.clearTimeout(timeout)
          window.clearInterval(cancelPoll)
          if (this.g.scanner === onScan) {
            this.g.scanner = null
          }
        }

        const complete = callback => value => {
          if (completed) return
          completed = true
          cleanup()
          callback(value)
        }

        const onScan = value => {
          complete(resolve)({value: String(value || '')})
        }

        const timeout = window.setTimeout(() => {
          complete(reject)(new Error('QR scan timed out.'))
        }, 120000)

        const cancelPoll = window.setInterval(() => {
          if (!completed && this.g.scanner !== onScan) {
            complete(reject)(new Error('QR scan cancelled.'))
          }
        }, 250)

        this.g.scanner = onScan
      })
    },
    async requestBackgroundPaymentPermission(message) {
      const response = await this.requestExtensionPermissions({
        forcePrompt: message?.forcePrompt === true,
        permissions: [
          {
            id: 'wallet.pay_invoice_background',
            grant: message?.grant || {}
          }
        ]
      })
      return response.permissions?.[0] || response
    },
    async requestWalletPaymentWatchPermission(message) {
      const response = await this.requestExtensionPermissions({
        permissions: [
          {
            id: 'wallet.payments.watch',
            grant: message?.grant || {}
          }
        ]
      })
      return response.permissions?.[0] || response
    },
    async requestExtensionPermissions(message) {
      if (this.bridge.public) {
        throw new Error('Public pages cannot request permissions.')
      }
      const permissions = Array.isArray(message.permissions)
        ? message.permissions
        : []
      if (!permissions.length) {
        throw new Error('No permissions requested.')
      }
      const forcePrompt = message.forcePrompt === true

      const requestedPermissions = permissions.map(permission =>
        this.normalizePermissionRequest(permission)
      )
      const checkResult = await this.checkExtensionPermissions(
        requestedPermissions.map(permission => ({
          id: permission.id,
          grant: permission.grant
        }))
      )
      const checks = Array.isArray(checkResult?.permissions)
        ? checkResult.permissions
        : []
      const approvedLabels = []
      const results = []

      for (const [index, permission] of requestedPermissions.entries()) {
        const check = checks[index] || {}
        if (check.id && check.id !== permission.id) {
          throw new Error('Permission check response did not match request.')
        }

        if (check.approved && !forcePrompt) {
          approvedLabels.push(permission.label)
          results.push({
            id: permission.id,
            approved: true,
            grant: check.grant || permission.grant
          })
          continue
        }

        const promptPermission = check.grant
          ? {...permission, grant: check.grant}
          : permission
        const granted = await this.promptExtensionPermission(promptPermission)
        results.push({
          id: permission.id,
          approved: true,
          grant: granted?.grant || permission.grant
        })
      }

      this.notifyApprovedPermissionUse(approvedLabels)
      return {permissions: results}
    },
    normalizePermissionRequest(permission) {
      const id = String(permission?.id || '')
      const grant = permission?.grant || {}
      if (id === 'wallet.pay_invoice_background') {
        return this.normalizeBackgroundPaymentPermission(grant)
      }
      if (['wallet.payments.watch', 'wallet.payments.read'].includes(id)) {
        return this.normalizeWalletPaymentPermission(id, grant)
      }
      throw new Error(`Unsupported permission request: ${id}.`)
    },
    normalizeBackgroundPaymentPermission(grant) {
      if (!this.hasBridgePermission('wallet.pay_invoice_background')) {
        throw new Error('Extension is missing background payment permission.')
      }

      const walletId = String(grant.walletId || grant.wallet_id || '')
      const wallet = this.walletById(walletId)
      if (!wallet) {
        throw new Error('Selected wallet is not available.')
      }
      if (wallet.walletType === 'lightning-shared') {
        throw new Error(
          'Background payments are not allowed from shared wallets.'
        )
      }

      const requestedGrant = {
        wallet_id: walletId,
        max_amount: this.positiveInteger(
          grant.maxAmount || grant.max_amount,
          1000
        ),
        destination_policy: this.backgroundPaymentDestinationPolicy(
          grant.destinationPolicy || grant.destination_policy
        )
      }
      if (!requestedGrant.max_amount) {
        throw new Error('Max payment amount must be greater than zero.')
      }

      return {
        id: 'wallet.pay_invoice_background',
        grant: requestedGrant,
        label: `Background payments from ${wallet.name || walletId}`,
        wallet
      }
    },
    normalizeWalletPaymentPermission(id, grant) {
      if (!this.hasBridgePermission(id)) {
        throw new Error(`Extension is missing permission ${id}.`)
      }

      const walletId = String(grant.walletId || grant.wallet_id || '')
      const wallet = this.walletById(walletId)
      if (!wallet) {
        throw new Error('Selected wallet is not available.')
      }

      return {
        id,
        grant: {wallet_id: walletId},
        label:
          id === 'wallet.payments.read'
            ? `Read payment history for ${wallet.name || walletId}`
            : `Watch wallet payments for ${wallet.name || walletId}`,
        wallet
      }
    },
    walletById(walletId) {
      return (
        (this.g?.user?.wallets || []).find(wallet => wallet.id === walletId) ||
        null
      )
    },
    async checkExtensionPermissions(permissions) {
      return await this.postExtensionPermission(
        'check',
        {permissions},
        'Could not check extension permissions.'
      )
    },
    promptExtensionPermission(permission) {
      if (permission.id === 'wallet.pay_invoice_background') {
        return this.promptBackgroundPaymentPermission(permission)
      }
      if (
        ['wallet.payments.watch', 'wallet.payments.read'].includes(
          permission.id
        )
      ) {
        return this.promptWalletPaymentPermission(permission)
      }
      throw new Error(`Unsupported permission request: ${permission.id}.`)
    },
    promptBackgroundPaymentPermission(permission) {
      if (this.backgroundPaymentPrompt.show) {
        throw new Error('Background payment prompt is already open.')
      }

      return new Promise((resolve, reject) => {
        this.backgroundPaymentPrompt = {
          extensionName:
            this.extensionName || this.bridge.extensionId || 'This extension',
          form: {
            destinationPolicy: permission.grant.destination_policy,
            maxAmount: permission.grant.max_amount
          },
          reject,
          resolve,
          show: true,
          walletId: permission.grant.wallet_id,
          walletName: permission.wallet.name || permission.grant.wallet_id
        }
      })
    },
    async resolveBackgroundPaymentPrompt(approved) {
      const prompt = this.backgroundPaymentPrompt
      if (!prompt.show) return

      if (!approved) {
        this.backgroundPaymentPrompt = this.emptyBackgroundPaymentPrompt()
        prompt.reject?.(new Error('Background payment permission denied.'))
        return
      }

      try {
        const grant = {
          wallet_id: prompt.walletId,
          max_amount: this.positiveInteger(prompt.form.maxAmount, 0),
          destination_policy: this.backgroundPaymentDestinationPolicy(
            prompt.form.destinationPolicy
          )
        }
        if (!grant.max_amount) {
          throw new Error('Max payment amount must be greater than zero.')
        }

        const data = await this.postExtensionPermission(
          'background-payment',
          grant,
          'Could not save permission.'
        )

        this.backgroundPaymentPrompt = this.emptyBackgroundPaymentPrompt()
        prompt.resolve?.(data)
      } catch (error) {
        prompt.reject?.(error)
        this.backgroundPaymentPrompt = this.emptyBackgroundPaymentPrompt()
      }
    },
    rejectBackgroundPaymentPrompt(message) {
      const reject = this.backgroundPaymentPrompt.reject
      this.backgroundPaymentPrompt = this.emptyBackgroundPaymentPrompt()
      reject?.(new Error(message))
    },
    promptWalletPaymentPermission(permission) {
      if (this.walletPaymentPrompt.show) {
        throw new Error('Wallet payment prompt is already open.')
      }

      return new Promise((resolve, reject) => {
        this.walletPaymentPrompt = {
          history: permission.id === 'wallet.payments.read',
          extensionName:
            this.extensionName || this.bridge.extensionId || 'This extension',
          reject,
          resolve,
          show: true,
          walletId: permission.grant.wallet_id,
          walletName: permission.wallet.name || permission.grant.wallet_id
        }
      })
    },
    async resolveWalletPaymentPrompt(approved) {
      const prompt = this.walletPaymentPrompt
      if (!prompt.show) return

      if (!approved) {
        this.walletPaymentPrompt = this.emptyWalletPaymentPrompt()
        prompt.reject?.(new Error('Wallet payment permission denied.'))
        return
      }

      try {
        const data = await this.postExtensionPermission(
          prompt.history ? 'wallet-payments-read' : 'wallet-payments-watch',
          {wallet_id: prompt.walletId},
          'Could not save permission.'
        )

        this.walletPaymentPrompt = this.emptyWalletPaymentPrompt()
        prompt.resolve?.(data)
      } catch (error) {
        prompt.reject?.(error)
        this.walletPaymentPrompt = this.emptyWalletPaymentPrompt()
      }
    },
    rejectWalletPaymentPrompt(message) {
      const reject = this.walletPaymentPrompt.reject
      this.walletPaymentPrompt = this.emptyWalletPaymentPrompt()
      reject?.(new Error(message))
    },
    positiveInteger(value, fallback) {
      const number = Number(value)
      if (!Number.isFinite(number) || number <= 0) return fallback
      return Math.floor(number)
    },
    backgroundPaymentDestinationPolicy(value) {
      return value === 'external_allowed'
        ? 'external_allowed'
        : 'own_wallets_only'
    },
    async postExtensionPermission(path, body, fallbackMessage) {
      const response = await fetch(
        `/api/v1/extension/${encodeURIComponent(
          this.bridge.extensionId
        )}/permissions/${path}`,
        {
          method: 'POST',
          headers: {'content-type': 'application/json'},
          credentials: 'same-origin',
          body: JSON.stringify(body)
        }
      )
      const text = await response.text()
      let data = {}
      if (text) {
        try {
          data = JSON.parse(text)
        } catch (_error) {
          data = {detail: text}
        }
      }
      if (!response.ok) {
        throw new Error(data?.detail || fallbackMessage)
      }
      return data
    },
    notifyApprovedPermissionUse(permissions) {
      const permissionList = permissions.filter(Boolean).join(', ')
      if (!permissionList) return
      this.notify({
        level: 'info',
        message: `Using approved permissions: ${permissionList}.`
      })
    },
    requireCameraScanApproval() {
      if (this.isCameraScanRemembered()) return Promise.resolve()
      if (this.cameraPrompt.show) {
        return Promise.reject(
          new Error('Camera access prompt is already open.')
        )
      }

      return new Promise((resolve, reject) => {
        this.cameraPrompt = {
          extensionName:
            this.extensionName || this.bridge.extensionId || 'This extension',
          reject,
          resolve,
          show: true
        }
      })
    },
    isCameraScanRemembered() {
      try {
        return (
          this.$q.localStorage.getItem(this.cameraPromptStorageKey()) ===
          'allow'
        )
      } catch (_error) {
        return false
      }
    },
    rememberCameraScanApproval() {
      try {
        this.$q.localStorage.set(this.cameraPromptStorageKey(), 'allow')
      } catch (_error) {}
    },
    resolveCameraPrompt(decision) {
      const resolve = this.cameraPrompt.resolve
      const reject = this.cameraPrompt.reject
      this.cameraPrompt = this.emptyCameraPrompt()

      if (decision === 'allow_remember') {
        this.rememberCameraScanApproval()
        resolve?.()
        return
      }
      if (decision === 'allow') {
        resolve?.()
        return
      }
      reject?.(new Error('Camera scan denied by user.'))
    },
    rejectCameraPrompt(message) {
      const reject = this.cameraPrompt.reject
      this.cameraPrompt = this.emptyCameraPrompt()
      reject?.(new Error(message))
    },
    rememberPaymentHashes(value) {
      if (!value || typeof value !== 'object') return

      if (Array.isArray(value)) {
        value.forEach(item => this.rememberPaymentHashes(item))
        return
      }

      for (const [key, item] of Object.entries(value)) {
        if (
          ['paymentHash', 'payment_hash'].includes(key) &&
          this.isPaymentHash(item)
        ) {
          this.allowedPaymentHashes.add(item)
        }
        this.rememberPaymentHashes(item)
      }
    },
    isPaymentHash(value) {
      return typeof value === 'string' && /^[a-f0-9]{64}$/i.test(value)
    },
    isWebsocketItemId(value) {
      return (
        typeof value === 'string' &&
        /^[A-Za-z0-9][A-Za-z0-9:_-]{0,127}$/.test(value)
      )
    },
    websocketUrl(path) {
      const url = new URL(window.location.href)
      url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
      url.pathname = path
      url.search = ''
      url.hash = ''
      return url.toString()
    },
    sendBridgeEvent(message) {
      if (!this.bridgePort) return
      this.bridgePort.postMessage({
        type: 'lnbits-extension:event',
        ...message
      })
    },
    closePaymentSubscription(subscriptionId) {
      const subscription = this.paymentSubscriptions.get(subscriptionId)
      if (!subscription) return
      this.paymentSubscriptions.delete(subscriptionId)
      try {
        subscription.socket.close()
      } catch (_error) {}
    },
    closePaymentSubscriptions() {
      for (const subscriptionId of Array.from(
        this.paymentSubscriptions.keys()
      )) {
        this.closePaymentSubscription(subscriptionId)
      }
    },
    closeWebsocketSubscription(subscriptionId) {
      const subscription = this.websocketSubscriptions.get(subscriptionId)
      if (!subscription) return
      this.websocketSubscriptions.delete(subscriptionId)
      try {
        subscription.socket.close()
      } catch (_error) {}
    },
    closeWebsocketSubscriptions() {
      for (const subscriptionId of Array.from(
        this.websocketSubscriptions.keys()
      )) {
        this.closeWebsocketSubscription(subscriptionId)
      }
    },
    closeBridgePort() {
      this.closePaymentSubscriptions()
      this.closeWebsocketSubscriptions()
      for (const reader of this.downloadReaders) reader.cancel().catch(() => {})
      this.bridgePort?.close()
      this.bridgePort = null
    },
    subscribePayment(message) {
      const subscriptionId = String(message.subscriptionId || '')
      const paymentHash = String(message.paymentHash || '')

      if (!subscriptionId || !this.isPaymentHash(paymentHash)) {
        throw new Error('Invalid payment subscription.')
      }
      if (!this.allowedPaymentHashes.has(paymentHash)) {
        throw new Error('Payment subscription is not allowed.')
      }

      this.closePaymentSubscription(subscriptionId)

      const socket = new WebSocket(
        this.websocketUrl(
          `/api/v1/payments/ws/${encodeURIComponent(paymentHash)}`
        )
      )
      this.paymentSubscriptions.set(subscriptionId, {paymentHash, socket})

      socket.addEventListener('message', event => {
        let data = event.data
        try {
          data = JSON.parse(event.data)
        } catch (_error) {}

        this.sendBridgeEvent({
          event: 'payment.update',
          subscriptionId,
          paymentHash,
          data
        })

        if (data?.status === 'success') {
          this.sendBridgeEvent({
            event: 'payment.settled',
            subscriptionId,
            paymentHash,
            data
          })
          this.closePaymentSubscription(subscriptionId)
        }
      })
      socket.addEventListener('error', () => {
        this.sendBridgeEvent({
          event: 'payment.error',
          subscriptionId,
          paymentHash
        })
        this.closePaymentSubscription(subscriptionId)
      })
      socket.addEventListener('close', () => {
        this.paymentSubscriptions.delete(subscriptionId)
      })
    },
    subscribeWebsocket(message) {
      if (!this.hasBridgePermission('websocket.subscribe')) {
        throw new Error('Extension is missing websocket subscribe permission.')
      }

      const subscriptionId = String(message.subscriptionId || '')
      const itemId = String(message.itemId || '')

      if (
        !subscriptionId ||
        subscriptionId.length > 128 ||
        !this.isWebsocketItemId(itemId)
      ) {
        throw new Error('Invalid websocket subscription.')
      }

      this.closeWebsocketSubscription(subscriptionId)

      const extensionId = encodeURIComponent(this.bridge.extensionId)
      const socket = new WebSocket(
        this.websocketUrl(
          `/api/v1/ext/ws/${extensionId}/${encodeURIComponent(itemId)}`
        )
      )
      this.websocketSubscriptions.set(subscriptionId, {itemId, socket})

      socket.addEventListener('message', event => {
        let data = event.data
        try {
          data = JSON.parse(event.data)
        } catch (_error) {}

        this.sendBridgeEvent({
          event: 'websocket.message',
          subscriptionId,
          itemId,
          data
        })
      })
      socket.addEventListener('error', () => {
        this.sendBridgeEvent({
          event: 'websocket.error',
          subscriptionId,
          itemId
        })
        this.closeWebsocketSubscription(subscriptionId)
      })
      socket.addEventListener('close', () => {
        this.websocketSubscriptions.delete(subscriptionId)
      })
    },
    sendWebsocket(message) {
      if (!this.hasBridgePermission('websocket.subscribe')) {
        throw new Error('Extension is missing websocket subscribe permission.')
      }

      const subscriptionId = String(message.subscriptionId || '')
      if (!subscriptionId) {
        throw new Error('Invalid websocket subscription.')
      }

      const subscription = this.websocketSubscriptions.get(subscriptionId)
      if (!subscription) {
        return
      }

      if (subscription.socket.readyState !== WebSocket.OPEN) {
        if (
          subscription.socket.readyState === WebSocket.CLOSING ||
          subscription.socket.readyState === WebSocket.CLOSED
        ) {
          this.closeWebsocketSubscription(subscriptionId)
        }
        return
      }

      const data =
        typeof message.data === 'string'
          ? message.data
          : JSON.stringify(message.data ?? {})
      subscription.socket.send(data)
    },
    exportTable(message) {
      const {columns, rows} = message
      if (
        !Array.isArray(columns) ||
        columns.length < 1 ||
        columns.length > 50 ||
        !columns.every(
          value => typeof value === 'string' && value.length <= 200
        ) ||
        !Array.isArray(rows) ||
        rows.length > 10000 ||
        !rows.every(
          row =>
            Array.isArray(row) &&
            row.length === columns.length &&
            row.every(value =>
              ['string', 'number', 'boolean'].includes(typeof value)
            )
        )
      )
        throw new Error('Invalid export table.')
      const table = {columns, rows: rows.map(row => row.map(String))}
      if (new TextEncoder().encode(JSON.stringify(table)).length > 1048576) {
        throw new Error('Export must not exceed 1 MiB.')
      }
      return table
    },
    csvDocument(message) {
      const filename = message.filename
      if (
        typeof filename !== 'string' ||
        !/^[A-Za-z0-9][A-Za-z0-9._-]{0,100}\.csv$/.test(filename)
      ) {
        throw new Error('Invalid CSV filename.')
      }
      const table = this.exportTable(message)
      const cell = value => {
        let text = String(value)
        // Spreadsheet formula injection also applies after leading whitespace.
        if (/^[\s\u0000-\u001f]*[=+@-]/.test(text) || /^[\t\r\n]/.test(text))
          text = "'" + text
        return '"' + text.replaceAll('"', '""') + '"'
      }
      return {
        filename,
        text: [table.columns, ...table.rows]
          .map(row => row.map(cell).join(','))
          .join('\r\n')
      }
    },
    printDocument({html}) {
      if (
        typeof html !== 'string' ||
        html.length > 1048576 ||
        !html.trim() ||
        new TextEncoder().encode(html).length > 1048576
      )
        throw new Error('Invalid print document. Expected up to 1 MiB of HTML.')
      return html
    },
    sanitizePrintHtml(html) {
      // Parse in an inert template so even unfiltered image URLs cannot load.
      const template = document.createElement('template')
      template.innerHTML = html
      if (!DOMPurify.isSupported) throw new Error('Printing is unavailable.')
      const content = DOMPurify.sanitize(template.content, {
        RETURN_DOM_FRAGMENT: true,
        ALLOWED_TAGS: [
          'div',
          'span',
          'p',
          'br',
          'hr',
          'h1',
          'h2',
          'h3',
          'h4',
          'h5',
          'h6',
          'b',
          'strong',
          'i',
          'em',
          'small',
          'pre',
          'code',
          'ul',
          'ol',
          'li',
          'table',
          'caption',
          'thead',
          'tbody',
          'tfoot',
          'tr',
          'th',
          'td',
          'img'
        ],
        ALLOWED_ATTR: [
          'style',
          'colspan',
          'rowspan',
          'alt',
          'src',
          'width',
          'height'
        ],
        ALLOW_DATA_ATTR: false,
        ALLOW_ARIA_ATTR: false
      })
      // DOMPurify filters markup, not CSS. Keep only layout and text properties
      // from the browser's parsed declarations, never URL-bearing properties.
      const allowed = new Set([
        'display',
        'position',
        'top',
        'right',
        'bottom',
        'left',
        'width',
        'height',
        'min-width',
        'min-height',
        'max-width',
        'max-height',
        'border-collapse',
        'background-color',
        'color',
        'font-family',
        'font-size',
        'font-weight',
        'font-style',
        'line-height',
        'text-align',
        'vertical-align',
        'white-space',
        'overflow-wrap',
        'break-before',
        'break-after',
        'break-inside'
      ])
      for (const {style} of content.querySelectorAll('[style]')) {
        for (const name of Array.from(style)) {
          if (allowed.has(name)) continue
          if (/^(?:margin|padding)-(?:top|right|bottom|left)$/.test(name))
            continue
          if (
            /^border-(?:top|right|bottom|left)-(?:color|width|style)$/.test(
              name
            )
          )
            continue
          style.removeProperty(name)
        }
      }
      const images = content.querySelectorAll('img')
      if (images.length > 50) throw new Error('Too many print images.')
      for (const image of images) {
        if (
          !/^data:image\/(?:png|jpeg);base64,[a-z0-9+/]+={0,2}$/i.test(
            image.getAttribute('src')
          )
        )
          throw new Error('Expected an embedded PNG or JPEG print image.')
      }
      if (!images.length && !content.textContent.trim())
        throw new Error('Empty print document.')
      return content
    },
    async confirmDocumentAction(label) {
      if (this.documentActionPending)
        throw new Error('An export prompt is already open.')
      this.documentActionPending = true
      try {
        return await new Promise(resolve => {
          window.Quasar.Dialog.create({
            title: label,
            message: `${this.bridge.extensionId} requests this action.`,
            cancel: true,
            persistent: true
          })
            .onOk(() => resolve(true))
            .onCancel(() => resolve(false))
        })
      } finally {
        this.documentActionPending = false
      }
    },
    async downloadCsv(message) {
      const data = this.csvDocument(message)
      if (!(await this.confirmDocumentAction('Download CSV?')))
        return {cancelled: true}
      return this.saveDownload(
        data.filename,
        new Blob([data.text], {type: 'text/csv;charset=utf-8'})
      )
    },
    async downloadAttachment(response, loadId, port) {
      const name =
        /^attachment; filename="([A-Za-z0-9][A-Za-z0-9_-]{0,99}\.([a-z]+))"$/.exec(
          response.headers.get('content-disposition')
        )
      const types = {
        txt: 'text/plain',
        json: 'application/json',
        csv: 'text/csv',
        png: 'image/png',
        jpg: 'image/jpeg',
        jpeg: 'image/jpeg',
        webp: 'image/webp',
        pdf: 'application/pdf'
      }
      const limit = 512 * 1024
      const length = response.headers.get('content-length')
      const encoding = response.headers.get('content-encoding')?.toLowerCase()
      // Fetch decodes content codings, but Content-Length describes the wire bytes.
      const expected =
        length !== null && (!encoding || encoding === 'identity')
          ? Number(length)
          : null
      if (
        response.status !== 200 ||
        !response.body ||
        !this.hasBridgePermission('ext.download') ||
        !name ||
        !types[name[2]] ||
        types[name[2]] !==
          response.headers.get('content-type')?.split(';')[0] ||
        response.headers.get('x-content-type-options') !== 'nosniff' ||
        (length !== null && (!/^\d+$/.test(length) || Number(length) < 1)) ||
        (expected !== null && expected > limit)
      ) {
        response.body?.cancel().catch(() => {})
        throw new Error('Invalid extension download.')
      }

      const stale = () => loadId !== this.loadId || port !== this.bridgePort
      const reader = response.body.getReader()
      this.downloadReaders.add(reader)
      try {
        if (
          stale() ||
          !(await this.confirmDocumentAction(`Download ${name[1]}?`)) ||
          stale()
        )
          return {cancelled: true}

        const bytes = new Uint8Array(expected ?? limit)
        let size = 0
        while (!stale()) {
          const {done, value} = await reader.read().catch(() => {
            throw new Error('Incomplete extension download.')
          })
          if (stale()) return {cancelled: true}
          if (done) break
          if (size + value.byteLength > bytes.length)
            throw new Error('Invalid extension download size.')
          bytes.set(value, size)
          size += value.byteLength
        }
        if (!size || (expected !== null && size !== expected))
          throw new Error('Incomplete extension download.')
        const blob = new Blob([bytes.subarray(0, size)], {type: types[name[2]]})
        return this.saveDownload(name[1], blob)
      } finally {
        this.downloadReaders.delete(reader)
        reader.cancel().catch(() => {})
        reader.releaseLock()
      }
    },
    saveDownload(filename, blob) {
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = filename
      document.body.appendChild(link)
      try {
        link.click()
      } finally {
        link.remove()
        window.setTimeout(() => URL.revokeObjectURL(url), 1000)
      }
      return {ok: true}
    },
    async printExtensionDocument(message) {
      const html = this.printDocument(message)
      const loadId = this.loadId
      if (
        !(await this.confirmDocumentAction('Print document?')) ||
        loadId !== this.loadId
      )
        return {cancelled: true}
      const content = this.sanitizePrintHtml(html)
      const frame = document.createElement('iframe')
      frame.setAttribute('sandbox', 'allow-same-origin allow-modals')
      frame.setAttribute('title', 'Extension print preview')
      frame.style.cssText =
        'position:fixed;width:1px;height:1px;opacity:0;pointer-events:none'
      document.body.appendChild(frame)
      try {
        const doc = frame.contentDocument
        const policy = doc.createElement('meta')
        policy.httpEquiv = 'Content-Security-Policy'
        policy.content =
          "default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
        doc.head.appendChild(policy)
        doc.title =
          content.querySelector('h1')?.textContent.slice(0, 200) ||
          this.bridge.extensionId
        doc.body.appendChild(content)
        await Promise.all(Array.from(doc.images, image => image.decode()))
        if (loadId !== this.loadId) return {cancelled: true}
        frame.contentWindow.focus()
        frame.contentWindow.print()
      } finally {
        window.setTimeout(() => frame.remove(), 1000)
      }
      return {ok: true}
    },
    async handleBridgeRequest(message, reply) {
      if (!message || message.type !== 'lnbits-extension:request') return

      try {
        if (message.action === 'context') {
          this.sendResponse(reply, message.id, {
            ok: true,
            data: this.plainBridgeContext()
          })
          return
        }

        if (
          typeof message.action === 'string' &&
          message.action.startsWith('assets.')
        ) {
          this.sendResponse(reply, message.id, {
            ok: true,
            data: await this.callAsset(message)
          })
          return
        }

        if (message.action === 'api') {
          this.sendResponse(reply, message.id, {
            ok: true,
            data: await this.callApi(message)
          })
          return
        }

        if (
          message.action === 'ui.download_csv' ||
          message.action === 'ui.print_document'
        ) {
          const data =
            message.action === 'ui.download_csv'
              ? await this.downloadCsv(message)
              : await this.printExtensionDocument(message)
          this.sendResponse(reply, message.id, {ok: true, data})
          return
        }

        if (message.action === 'ui.notify') {
          this.notify(message)
          this.sendResponse(reply, message.id, {
            ok: true,
            data: {ok: true}
          })
          return
        }

        if (message.action === 'navigation.replace') {
          await this.replaceExtensionRoute(message)
          this.sendResponse(reply, message.id, {
            ok: true,
            data: {ok: true}
          })
          return
        }

        if (message.action === 'navigation.open_new_tab') {
          this.sendResponse(reply, message.id, {
            ok: true,
            data: await this.openNewTab(message)
          })
          return
        }

        if (
          [
            'storage.local.get',
            'storage.local.set',
            'storage.local.remove'
          ].includes(message.action)
        ) {
          this.sendResponse(reply, message.id, {
            ok: true,
            data: await this.localBridgeStorage(message)
          })
          return
        }

        if (message.action === 'storage.session.get') {
          this.sendResponse(reply, message.id, {
            ok: true,
            data: this.getBridgeSessionValue(message)
          })
          return
        }

        if (message.action === 'storage.session.set') {
          this.sendResponse(reply, message.id, {
            ok: true,
            data: this.setBridgeSessionValue(message)
          })
          return
        }

        if (message.action === 'ui.scan_qr') {
          this.sendResponse(reply, message.id, {
            ok: true,
            data: await this.scanQrCode()
          })
          return
        }

        if (message.action === 'permissions.request') {
          this.sendResponse(reply, message.id, {
            ok: true,
            data: await this.requestExtensionPermissions(message)
          })
          return
        }

        if (message.action === 'permissions.request_background_payment') {
          this.sendResponse(reply, message.id, {
            ok: true,
            data: await this.requestBackgroundPaymentPermission(message)
          })
          return
        }

        if (message.action === 'permissions.request_wallet_payment_watch') {
          this.sendResponse(reply, message.id, {
            ok: true,
            data: await this.requestWalletPaymentWatchPermission(message)
          })
          return
        }

        if (message.action === 'payment.subscribe') {
          this.subscribePayment(message)
          this.sendResponse(reply, message.id, {
            ok: true,
            data: {ok: true}
          })
          return
        }

        if (message.action === 'payment.unsubscribe') {
          this.closePaymentSubscription(String(message.subscriptionId || ''))
          this.sendResponse(reply, message.id, {
            ok: true,
            data: {ok: true}
          })
          return
        }

        if (message.action === 'websocket.subscribe') {
          this.subscribeWebsocket(message)
          this.sendResponse(reply, message.id, {
            ok: true,
            data: {ok: true}
          })
          return
        }

        if (message.action === 'websocket.unsubscribe') {
          this.closeWebsocketSubscription(String(message.subscriptionId || ''))
          this.sendResponse(reply, message.id, {
            ok: true,
            data: {ok: true}
          })
          return
        }

        if (message.action === 'websocket.send') {
          this.sendWebsocket(message)
          this.sendResponse(reply, message.id, {
            ok: true,
            data: {ok: true}
          })
          return
        }

        throw new Error('Unknown extension bridge action.')
      } catch (error) {
        this.sendResponse(reply, message.id, {
          ok: false,
          error: error instanceof Error ? error.message : String(error)
        })
      }
    },
    onWindowMessage(event) {
      if (!this.frameUrl || event.source !== this.extensionFrameWindow()) return
      if (this.cameraPreview && this.frameLoads > 1) return
      const message = event.data
      if (!message || message.type !== 'lnbits-extension:connect') return

      const port = event.ports?.[0]
      if (!port) return

      this.closeBridgePort()
      this.bridgePort = port
      this.lastTheme = ''
      this.bridgePort.addEventListener('message', portEvent => {
        this.handleBridgeRequest(portEvent.data, response => {
          port.postMessage(response)
        })
      })
      this.bridgePort.start()
      this.bridgePort.postMessage({
        type: 'lnbits-extension:connected',
        id: message.id
      })
    }
  }
}
