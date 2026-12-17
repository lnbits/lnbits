const EXTENSION_PERMISSION_DEFAULT_MAX_ROWS_PER_SOURCE = 10000
const EXTENSION_PERMISSION_MAX_ROWS_PER_SOURCE_LIMIT = 1000000
const EXTENSION_PERMISSION_MAX_MESSAGES_PER_SECOND_LIMIT = 100
const ADDRESS_HANDLER = 'lnurl.address_handler'

window.PageExtensions = {
  template: '#page-extensions',
  data() {
    return {
      slide: 0,
      fullscreen: false,
      autoplay: true,
      searchTerm: '',
      tab: 'installed',
      manageExtensionTab: 'releases',
      extensionAccess: {users: null, identifier: '', busy: false},
      filteredExtensions: [],
      categories: new Set(),
      updatableExtensions: [],
      showUninstallDialog: false,
      showManageExtensionDialog: false,
      showExtensionDetailsDialog: false,
      showDropDbDialog: false,
      showPayToEnableDialog: false,
      showUpdateAllDialog: false,
      dropDbExtensionId: '',
      selectedExtension: null,
      selectedImage: null,
      selectedExtensionDetails: null,
      selectedExtensionDetailsDescription: '',
      selectedExtensionRepos: null,
      selectedRelease: null,
      permissionGrant: {
        show: false,
        permissions: [],
        resolve: null
      },
      extensionPermissionMaxRowsPerSourceLimit:
        EXTENSION_PERMISSION_MAX_ROWS_PER_SOURCE_LIMIT,
      extensionPermissionMaxMessagesPerSecondLimit:
        EXTENSION_PERMISSION_MAX_MESSAGES_PER_SECOND_LIMIT,
      managedExtensionPermissions: {
        loadedExtensionId: null,
        loading: false,
        extensionPermissions: [],
        userPermissions: {},
        savingExtensionPermissions: false,
        savingKey: '',
        deletingKey: ''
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
      uninstallAndDropDb: false,
      maxStars: 5,
      paylinkWebsocket: null,
      searchToggle: false,
      reviewsUrl: null,
      reviewsDialog: {
        show: false,
        extension: null,
        loading: false,
        submitting: false,
        form: {
          name: '',
          rating: 0,
          comment: ''
        },
        error: null
      },
      reviews: [],
      reviewsTable: {
        loading: false,
        columns: [
          {
            name: 'name',
            align: 'left',
            label: this.$t('Name'),
            field: 'name',
            sortable: true
          },
          {
            name: 'comment',
            align: 'left',
            label: this.$t('Comment'),
            field: 'comment'
          },
          {
            name: 'created_at',
            align: 'left',
            label: this.$t('Date'),
            field: 'created_at'
          },
          {
            name: 'rating',
            align: 'right',
            label: 'Rating',
            field: 'rating'
          }
        ],
        pagination: {
          rowsPerPage: 5,
          sortBy: 'created_at',
          descending: true,
          page: 1
        }
      },
      paymentDialog: {
        show: false,
        invoice: '',
        hash: ''
      }
    }
  },
  watch: {
    searchTerm(term) {
      this.filterExtensions(term, this.tab)
    },
    tab(val) {
      this.filterExtensions(this.searchTerm, val)
    }
  },
  computed: {
    managedUserPermissionRows() {
      const rows = []
      const userPermissions =
        this.managedExtensionPermissions.userPermissions || {}
      Object.entries(userPermissions).forEach(([permissionId, grants]) => {
        if (!Array.isArray(grants)) return
        grants.forEach(grant => {
          if (!grant || typeof grant !== 'object') return
          const grantId = String(grant.id || '')
          const walletId = String(grant.wallet_id || '')
          if (!grantId || !walletId) return
          rows.push({
            key: grantId,
            permissionId,
            label: this.permissionLabelById(permissionId),
            grantId,
            walletId,
            walletName: this.walletName(walletId),
            grant
          })
        })
      })
      return rows
    }
  },
  methods: {
    filterExtensions(term, tab) {
      // Filter the extensions list
      function extensionNameContains(searchTerm) {
        return function (extension) {
          return (
            extension.name.toLowerCase().includes(searchTerm.toLowerCase()) ||
            extension.shortDescription
              ?.toLowerCase()
              .includes(searchTerm.toLowerCase())
          )
        }
      }

      const isCategoryTab = !['installed', 'all', 'featured'].includes(tab)
      const isInSelectedCategory = extension =>
        extension.categories?.includes(tab) ?? false

      this.filteredExtensions = this.extensions
        .filter(e => (tab === 'all' ? !e.isInstalled : true))
        .filter(e => (tab === 'installed' ? e.isInstalled : true))
        .filter(e =>
          tab === 'installed' ? (e.isActive ? true : !!this.g.user.admin) : true
        )
        .filter(e => (tab === 'featured' ? e.isFeatured : true))
        .filter(e => (isCategoryTab ? isInSelectedCategory(e) : true))
        .filter(extensionNameContains(term))
        .map(e => ({
          ...e,
          details_link:
            e.installedRelease?.details_link || e.latestRelease?.details_link
        }))
    },

    async installExtension(release) {
      // no longer required to check if the invoice was paid
      // the install logic has been triggered one way or another
      this.unsubscribeFromPaylinkWs()

      const grantedPermissions =
        await this.resolveExtensionPermissionGrant(release)
      if (grantedPermissions === null) {
        return
      }

      this.selectedExtension.inProgress = true
      this.showManageExtensionDialog = false
      release.payment_hash =
        release.payment_hash || this.getPaylinkHash(release.pay_link)

      LNbits.api
        .request('POST', `/api/v1/extension`, this.g.user.wallets[0].adminkey, {
          ext_id: this.selectedExtension.id,
          archive: release.archive,
          source_repo: release.source_repo,
          payment_hash: release.payment_hash,
          version: release.version,
          permissions: grantedPermissions
        })
        .then(response => {
          this.selectedExtension.inProgress = false
          const extension = this.extensions.find(
            ext => ext.id === this.selectedExtension.id
          )
          extension.isAvailable = true
          extension.isInstalled = true
          extension.isWasm =
            response.data.is_wasm === true ||
            response.data.isWasm === true ||
            release.extension_type === 'wasm' ||
            extension.isWasm === true
          extension.icon = response.data.icon || extension.icon
          extension.installedRelease = release
          this.toggleExtension(extension)
          extension.inProgress = false
          this.selectedExtension = extension
          this.extensions = this.extensions.concat([])
          this.tab = 'installed'
        })
        .catch(err => {
          console.warn(err)
          this.selectedExtension.inProgress = false
          LNbits.utils.notifyApiError(err)
        })
    },
    async uninstallExtension() {
      this.showManageExtensionDialog = false
      this.showUninstallDialog = false
      this.selectedExtension.inProgress = true
      LNbits.api
        .request(
          'DELETE',
          `/api/v1/extension/${this.selectedExtension.id}`,
          this.g.user.wallets[0].adminkey
        )
        .then(response => {
          const extension = this.extensions.find(
            ext => ext.id === this.selectedExtension.id
          )
          extension.isAvailable = false
          extension.isInstalled = false
          extension.inProgress = false
          extension.installedRelease = null
          this.filteredExtensions = this.filteredExtensions.filter(
            ext => ext.id !== extension.id
          )
          Quasar.Notify.create({
            type: 'positive',
            message: 'Extension uninstalled!'
          })
          if (this.uninstallAndDropDb) {
            this.showDropDb()
          }
        })
        .catch(err => {
          LNbits.utils.notifyApiError(err)
          extension.inProgress = false
        })
    },
    async dropExtensionDb() {
      const extension = this.selectedExtension
      this.showManageExtensionDialog = false
      this.showDropDbDialog = false
      this.dropDbExtensionId = ''
      extension.inProgress = true
      LNbits.api
        .request(
          'DELETE',
          `/api/v1/extension/${extension.id}/db`,
          this.g.user.wallets[0].adminkey
        )
        .then(response => {
          extension.installedRelease = null
          extension.inProgress = false
          extension.hasDatabaseTables = false
          Quasar.Notify.create({
            type: 'positive',
            message: 'Extension DB deleted!'
          })
        })
        .catch(err => {
          LNbits.utils.notifyApiError(err)
          extension.inProgress = false
        })
    },
    toggleExtension(extension) {
      const action = extension.isActive ? 'activate' : 'deactivate'
      LNbits.api
        .request(
          'PUT',
          `/api/v1/extension/${extension.id}/${action}`,
          this.g.user.wallets[0].adminkey
        )
        .then(response => {
          Quasar.Notify.create({
            timeout: 2000,
            type: 'positive',
            message: `Extension '${extension.id}' ${action}d!`
          })
        })
        .catch(err => {
          LNbits.utils.notifyApiError(err)
          extension.isActive = false
          extension.inProgress = false
        })
    },
    async enableExtensionForUser(extension) {
      if (extension.isPaymentRequired) {
        this.showPayToEnable(extension)
        return
      }
      this.enableExtension(extension)
    },
    async enableExtension(extension) {
      LNbits.api
        .request(
          'PUT',
          `/api/v1/extension/${extension.id}/enable`,
          this.g.user.wallets[0].adminkey
        )
        .then(response => {
          this.g.user.extensions = this.g.user.extensions.concat([extension.id])
          Quasar.Notify.create({
            type: 'positive',
            message: 'Extension enabled!'
          })
        })
        .catch(err => {
          console.warn(err)
          LNbits.utils.notifyApiError(err)
        })
    },
    disableExtension(extension) {
      LNbits.api
        .request(
          'PUT',
          `/api/v1/extension/${extension.id}/disable`,
          this.g.user.wallets[0].adminkey
        )
        .then(response => {
          this.g.user.extensions = this.g.user.extensions.filter(
            ext => ext !== extension.id
          )
          Quasar.Notify.create({
            type: 'positive',
            message: 'Extension disabled!'
          })
        })
        .catch(err => {
          console.warn(error)
          LNbits.utils.notifyApiError(err)
        })
    },
    showPayToEnable(extension) {
      this.selectedExtension = extension
      this.selectedExtension.payToEnable.paidAmount =
        extension.payToEnable.amount
      this.selectedExtension.payToEnable.showQRCode = false
      this.showPayToEnableDialog = true
    },
    updatePayToInstallData(extension) {
      LNbits.api
        .request(
          'PUT',
          `/api/v1/extension/${extension.id}/sell`,
          this.g.user.wallets[0].adminkey,
          {
            required: extension.payToEnable.required,
            amount: extension.payToEnable.amount,
            wallet: extension.payToEnable.wallet
          }
        )
        .then(response => {
          Quasar.Notify.create({
            type: 'positive',
            message: 'Payment info updated!'
          })
          this.showManageExtensionDialog = false
        })
        .catch(err => {
          LNbits.utils.notifyApiError(err)
          extension.inProgress = false
        })
    },

    showUninstall() {
      this.showManageExtensionDialog = false
      this.showUninstallDialog = true
      this.uninstallAndDropDb = false
    },

    showDropDb() {
      this.showDropDbDialog = true
    },

    async showManageExtension(extension) {
      this.selectedExtension = extension
      this.extensionAccess = {users: null, identifier: '', busy: false}
      this.selectedRelease = null
      this.selectedExtensionRepos = null
      this.resetManagedExtensionPermissions()
      this.manageExtensionTab = this.g.user.admin
        ? 'releases'
        : 'extension-permissions'
      this.showManageExtensionDialog = true
      if (this.canManageExtensionPermissions(extension)) {
        this.loadManagedExtensionPermissions(extension)
      }

      if (!this.g.user.admin) {
        return
      }

      try {
        const {data} = await LNbits.api.request(
          'GET',
          `/api/v1/extension/${extension.id}/releases`
        )

        this.selectedExtensionRepos = data.reduce((repos, release) => {
          repos[release.source_repo] = repos[release.source_repo] || {
            releases: [],
            isInstalled: false,
            repo: release.repo
          }
          release.inProgress = false
          release.error = null
          release.loaded = false
          release.isInstalled = this.isInstalledVersion(
            this.selectedExtension,
            release
          )
          if (release.isInstalled) {
            repos[release.source_repo].isInstalled = true
          }
          if (release.pay_link) {
            release.requiresPayment = true
            release.paidAmount = release.cost_sats
            release.payment_hash = this.getPaylinkHash(release.pay_link)
          }

          repos[release.source_repo].releases.push(release)
          return repos
        }, {})
      } catch (error) {
        LNbits.utils.notifyApiError(error)
        extension.inProgress = false
      }
    },
    async manageAllowedUsers(method = 'GET', reference = '') {
      const state = this.extensionAccess
      if (state.busy) return
      const url = `/api/v1/extension/${this.selectedExtension.id}/allowed-users`
      state.busy = true
      try {
        if (method === 'PUT') {
          await LNbits.api.request('PUT', url, null, {
            user: state.identifier.trim()
          })
          state.identifier = ''
        } else if (method === 'DELETE') {
          await LNbits.api.request('DELETE', `${url}/${reference}`)
        }
        const {data} = await LNbits.api.request('GET', url)
        state.users = data
      } catch (error) {
        LNbits.utils.notifyApiError(error)
      } finally {
        state.busy = false
      }
    },
    canShowManageExtensionButton(extension) {
      return (
        this.g.user.admin ||
        (extension?.isWasm === true && extension?.isInstalled === true)
      )
    },
    canManageExtensionPermissions(extension = this.selectedExtension) {
      return extension?.isWasm === true && extension?.isInstalled === true
    },
    canShowAdminManageTabs() {
      return this.g.user.admin === true
    },
    resetManagedExtensionPermissions() {
      this.managedExtensionPermissions = {
        loadedExtensionId: null,
        loading: false,
        extensionPermissions: [],
        userPermissions: {},
        savingExtensionPermissions: false,
        savingKey: '',
        deletingKey: ''
      }
    },
    isCurrentPermissionEditor(editor, extensionId) {
      return (
        !!extensionId &&
        this.showManageExtensionDialog &&
        this.selectedExtension?.id === extensionId &&
        this.managedExtensionPermissions === editor
      )
    },
    async loadManagedExtensionPermissions(extension = this.selectedExtension) {
      const editor = this.managedExtensionPermissions
      const extensionId = extension?.id
      if (
        !this.canManageExtensionPermissions(extension) ||
        !this.isCurrentPermissionEditor(editor, extensionId) ||
        editor.loading
      )
        return
      editor.loading = true
      try {
        const {data} = await LNbits.api.request(
          'GET',
          `/api/v1/extension/${extensionId}/permissions`
        )
        if (!this.isCurrentPermissionEditor(editor, extensionId)) return
        const permissions = this.cloneEditableExtensionPermissions(
          data.extension_permissions || []
        )
        if (data.requests_address_handler) {
          if (!permissions.some(p => p.id === ADDRESS_HANDLER)) {
            permissions.push({id: ADDRESS_HANDLER})
          }
          await this.prepareAddressHandler(permissions, extensionId)
          if (!this.isCurrentPermissionEditor(editor, extensionId)) return
        }
        editor.extensionPermissions = permissions
        editor.userPermissions = this.cloneUserPermissions(
          data.user_permissions || {}
        )
        editor.loadedExtensionId = extensionId
      } catch (error) {
        if (!this.isCurrentPermissionEditor(editor, extensionId)) return
        console.warn(error)
        LNbits.utils.notifyApiError(error)
      } finally {
        if (this.isCurrentPermissionEditor(editor, extensionId))
          editor.loading = false
      }
    },
    async prepareAddressHandler(permissions, extensionId) {
      const permission = permissions.find(p => p.id === ADDRESS_HANDLER)
      const {data: owner} = await LNbits.api.request(
        'GET',
        '/api/v1/extension/lnurl/address-handler'
      )
      permission.enabled = owner === extensionId
      permission.blockedBy = owner && owner !== extensionId ? owner : null
    },
    selectedPermissions(permissions) {
      return this.cloneEditableExtensionPermissions(permissions)
        .filter(p => p.id !== ADDRESS_HANDLER || (p.enabled && !p.blockedBy))
        .map(p => (p.id === ADDRESS_HANDLER ? {id: ADDRESS_HANDLER} : p))
    },
    cloneEditableExtensionPermissions(permissions) {
      return (permissions || [])
        .filter(permission => permission && typeof permission === 'object')
        .map(permission => ({
          ...permission,
          policies: Array.isArray(permission.policies)
            ? permission.policies.map(policy =>
                this.cloneEditablePermissionPolicy(permission.id, policy)
              )
            : permission.policies
        }))
    },
    cloneEditablePermissionPolicy(permissionId, policy) {
      if (!policy || typeof policy !== 'object' || Array.isArray(policy)) {
        return policy
      }
      const clonedPolicy = Object.entries(policy).reduce(
        (copy, [key, value]) => ({
          ...copy,
          [key]: Array.isArray(value) ? value.slice() : value
        }),
        {}
      )
      if (permissionId === 'ext.storage.append_public') {
        clonedPolicy.max_rows_per_source = this.maxRowsPerSourceValue(
          clonedPolicy.max_rows_per_source,
          EXTENSION_PERMISSION_DEFAULT_MAX_ROWS_PER_SOURCE
        )
      }
      if (permissionId === 'websocket.publish') {
        clonedPolicy.max_messages_per_second = Number(
          clonedPolicy.max_messages_per_second
        )
      }
      if (permissionId === 'scheduler.user') {
        clonedPolicy.max_jobs_per_user = Number(
          clonedPolicy.max_jobs_per_user ?? 10
        )
      }
      return clonedPolicy
    },
    maxRowsPerSourceValue(value, fallback) {
      const number = Number(value)
      if (!Number.isInteger(number) || number <= 0) return fallback
      return Math.min(number, EXTENSION_PERMISSION_MAX_ROWS_PER_SOURCE_LIMIT)
    },
    extensionPermissionLimitError(permissions) {
      const schedulerError = this.schedulerUserLimitError(permissions)
      if (schedulerError) return schedulerError
      const appendPermission = (permissions || []).find(
        permission => permission?.id === 'ext.storage.append_public'
      )
      if (!appendPermission || !Array.isArray(appendPermission.policies)) {
        return this.websocketPublishLimitError(permissions)
      }
      for (const policy of appendPermission.policies) {
        if (!policy || typeof policy !== 'object') continue
        const number = Number(policy.max_rows_per_source)
        if (!Number.isInteger(number) || number <= 0) {
          return 'Max rows per source must be a positive integer.'
        }
        if (number > EXTENSION_PERMISSION_MAX_ROWS_PER_SOURCE_LIMIT) {
          return `Max rows per source cannot exceed ${EXTENSION_PERMISSION_MAX_ROWS_PER_SOURCE_LIMIT}.`
        }
      }
      return this.websocketPublishLimitError(permissions)
    },
    schedulerUserLimitError(permissions) {
      const permission = (permissions || []).find(
        permission => permission?.id === 'scheduler.user'
      )
      for (const policy of permission?.policies || []) {
        if (
          !Number.isSafeInteger(policy?.max_jobs_per_user) ||
          policy.max_jobs_per_user <= 0
        ) {
          return 'Max jobs per user must be a positive integer.'
        }
      }
      return ''
    },
    websocketPublishLimitError(permissions) {
      const publishPermission = (permissions || []).find(
        permission => permission?.id === 'websocket.publish'
      )
      if (!publishPermission) return ''
      if (
        !Array.isArray(publishPermission.policies) ||
        publishPermission.policies.length !== 1
      ) {
        return 'Websocket publish requires a max messages per second policy.'
      }
      const policy = publishPermission.policies[0]
      if (!policy || typeof policy !== 'object') {
        return 'Websocket publish requires a max messages per second policy.'
      }
      const number = Number(policy.max_messages_per_second)
      if (!Number.isInteger(number) || number <= 0) {
        return 'Max messages per second must be a positive integer.'
      }
      if (number > EXTENSION_PERMISSION_MAX_MESSAGES_PER_SECOND_LIMIT) {
        return `Max messages per second cannot exceed ${EXTENSION_PERMISSION_MAX_MESSAGES_PER_SECOND_LIMIT}.`
      }
      return ''
    },
    validateExtensionPermissionLimits(permissions) {
      const error = this.extensionPermissionLimitError(permissions)
      if (!error) return true
      Quasar.Notify.create({
        type: 'negative',
        message: error
      })
      return false
    },
    extensionPermissionsHaveEditableLimits(permissions) {
      return (permissions || []).some(
        permission =>
          (permission?.id === 'ext.storage.append_public' &&
            Array.isArray(permission.policies) &&
            permission.policies.length > 0) ||
          [
            'http.request',
            'websocket.publish',
            'scheduler.user',
            ADDRESS_HANDLER
          ].includes(permission?.id)
      )
    },
    async saveManagedExtensionPermissions() {
      const editor = this.managedExtensionPermissions
      const extensionId = editor.loadedExtensionId
      if (
        this.g.user.admin !== true ||
        !this.canManageExtensionPermissions() ||
        !this.isCurrentPermissionEditor(editor, extensionId) ||
        editor.loading ||
        editor.savingExtensionPermissions
      )
        return
      const permissions = editor.extensionPermissions
      if (!this.validateExtensionPermissionLimits(permissions)) return

      editor.savingExtensionPermissions = true
      try {
        const {data} = await LNbits.api.request(
          'PUT',
          `/api/v1/extension/${extensionId}/permissions`,
          this.g.user.wallets[0].adminkey,
          {
            permissions: this.selectedPermissions(permissions)
          }
        )
        if (!this.isCurrentPermissionEditor(editor, extensionId)) return
        const saved = this.cloneEditableExtensionPermissions(
          data.extension_permissions || []
        )
        const handler = permissions.find(p => p.id === ADDRESS_HANDLER)
        if (handler) {
          const granted = saved.find(p => p.id === ADDRESS_HANDLER)
          if (granted) granted.enabled = true
          else saved.push({...handler, enabled: false})
        }
        editor.extensionPermissions = saved
        Quasar.Notify.create({
          type: 'positive',
          message: 'Permission updated.'
        })
      } catch (error) {
        if (!this.isCurrentPermissionEditor(editor, extensionId)) return
        console.warn(error)
        LNbits.utils.notifyApiError(error)
      } finally {
        if (this.isCurrentPermissionEditor(editor, extensionId))
          editor.savingExtensionPermissions = false
      }
    },
    cloneUserPermissions(userPermissions) {
      const permissions = {}
      Object.entries(userPermissions || {}).forEach(
        ([permissionId, grants]) => {
          if (!Array.isArray(grants)) return
          permissions[permissionId] = grants
            .filter(grant => grant && typeof grant === 'object')
            .map(grant => ({
              ...grant,
              _original: {...grant}
            }))
        }
      )
      return permissions
    },

    async showExtensionDetails(extId, detailsLink) {
      if (!detailsLink) {
        return
      }
      // keep a reference to the extension so we can show rating stats
      this.selectedExtension =
        this.extensions.find(ext => ext.id === extId) || this.selectedExtension
      this.selectedExtensionDetails = null
      this.selectedExtensionDetailsDescription = ''
      this.showExtensionDetailsDialog = true
      this.slide = 0
      this.fullscreen = false

      try {
        const {data} = await LNbits.api.request(
          'GET',
          `/api/v1/extension/${extId}/details?details_link=${detailsLink}`
        )

        this.selectedExtensionDetails = data
        this.selectedExtensionDetailsDescription =
          this.extensionDescriptionDocument(data.description_md)
      } catch (error) {
        console.warn(error)
      }
    },
    extensionDescriptionDocument(markdown) {
      const source = typeof markdown === 'string' ? markdown : ''
      const rendered = LNbits.utils.convertMarkdown(source)
      const parsed = new DOMParser().parseFromString(rendered, 'text/html')

      parsed.body
        .querySelectorAll(
          'applet, base, embed, form, frame, iframe, link, meta, object, portal, script'
        )
        .forEach(element => element.remove())
      parsed.body.querySelectorAll('*').forEach(element => {
        for (const attribute of [...element.attributes]) {
          const attributeName = attribute.name.toLowerCase()
          if (
            attributeName.startsWith('on') ||
            attributeName === 'srcdoc' ||
            attributeName === 'xlink:href'
          ) {
            element.removeAttribute(attribute.name)
          }
        }
      })
      parsed.body.querySelectorAll('a[href], area[href]').forEach(link => {
        try {
          const url = new URL(link.getAttribute('href'), window.location.origin)
          if (
            !['http:', 'https:'].includes(url.protocol) ||
            url.username ||
            url.password
          ) {
            link.removeAttribute('href')
            return
          }
          link.setAttribute('href', url.href)
          link.setAttribute('target', '_blank')
          link.setAttribute('rel', 'noopener noreferrer')
        } catch (_error) {
          link.removeAttribute('href')
        }
      })

      const csp = [
        "default-src 'none'",
        'img-src https: data:',
        "style-src 'unsafe-inline'",
        "script-src 'none'",
        "script-src-attr 'none'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-src 'none'",
        "object-src 'none'"
      ].join('; ')
      const styles = `
        :root { color-scheme: light dark; font-family: Roboto, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
        body { margin: 0; color: CanvasText; background: Canvas; line-height: 1.5; overflow-wrap: anywhere; }
        img { max-width: 100%; height: auto; }
        pre { overflow: auto; padding: 0.75rem; background: color-mix(in srgb, CanvasText 8%, Canvas); }
        code { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }
        table { display: block; max-width: 100%; overflow-x: auto; border-collapse: collapse; }
        th, td { padding: 0.35rem 0.6rem; border: 1px solid color-mix(in srgb, CanvasText 20%, Canvas); }
        a[href] { color: LinkText; cursor: pointer; }
      `

      return `<!doctype html>
        <html>
          <head>
            <meta charset="utf-8">
            <meta http-equiv="Content-Security-Policy" content="${csp}">
            <meta name="referrer" content="no-referrer">
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <style>${styles}</style>
          </head>
          <body>
            ${parsed.body.innerHTML}
          </body>
        </html>`
    },
    async payAndInstall(release) {
      try {
        if ((await this.resolveExtensionPermissionGrant(release)) === null) {
          return
        }

        this.selectedExtension.inProgress = true
        this.showManageExtensionDialog = false
        const paymentInfo = await this.requestPaymentForInstall(
          this.selectedExtension.id,
          release
        )
        this.rememberPaylinkHash(release.pay_link, paymentInfo.payment_hash)
        const wallet = this.g.user.wallets.find(w => w.id === release.wallet)
        const {data} = await LNbits.api.payInvoice(
          wallet,
          paymentInfo.payment_request
        )

        release.payment_hash = data.payment_hash

        await this.installExtension(release)
      } catch (err) {
        console.warn(err)
        LNbits.utils.notifyApiError(err)
      } finally {
        this.selectedExtension.inProgress = false
      }
    },
    async payAndEnable(extension) {
      try {
        const paymentInfo = await this.requestPaymentForEnable(
          extension.id,
          extension.payToEnable.paidAmount
        )

        const wallet = this.g.user.wallets.find(
          w => w.id === extension.payToEnable.paymentWallet
        )
        const {data} = await LNbits.api.payInvoice(
          wallet,
          paymentInfo.payment_request
        )
        this.enableExtension(extension)
        this.showPayToEnableDialog = false
      } catch (err) {
        console.warn(err)
        LNbits.utils.notifyApiError(err)
      }
    },
    async showInstallQRCode(release) {
      if ((await this.resolveExtensionPermissionGrant(release)) === null) {
        return
      }

      this.selectedRelease = release
      this.showManageExtensionDialog = true

      try {
        const data = await this.requestPaymentForInstall(
          this.selectedExtension.id,
          release
        )

        this.selectedRelease.paymentRequest = data.payment_request
        this.selectedRelease.payment_hash = data.payment_hash
        this.selectedRelease = _.clone(this.selectedRelease)
        this.rememberPaylinkHash(
          this.selectedRelease.pay_link,
          this.selectedRelease.payment_hash
        )

        this.subscribeToPaylinkWs(
          this.selectedRelease.pay_link,
          data.payment_hash
        )
      } catch (err) {
        console.warn(err)
        LNbits.utils.notifyApiError(err)
      }
    },

    async showEnableQRCode(extension) {
      try {
        extension.payToEnable.showQRCode = true
        this.selectedExtension = _.clone(extension)

        const data = await this.requestPaymentForEnable(
          extension.id,
          extension.payToEnable.paidAmount
        )
        extension.payToEnable.paymentRequest = data.payment_request
        this.selectedExtension = _.clone(extension)

        const url = new URL(window.location)
        url.protocol = url.protocol === 'https:' ? 'wss' : 'ws'
        url.pathname = `/api/v1/payments/ws/${data.payment_hash}`
        const ws = new WebSocket(url)
        ws.addEventListener('message', async ({data}) => {
          if (LNbits.utils.parseJSONSafe(data)?.status === 'success') {
            Quasar.Notify.create({
              type: 'positive',
              message: 'Invoice Paid!'
            })

            this.enableExtension(extension)
            ws.close()
          }
        })
      } catch (err) {
        console.warn(err)
        LNbits.utils.notifyApiError(err)
      }
    },

    async requestPaymentForInstall(extId, release) {
      const {data} = await LNbits.api.request(
        'PUT',
        `/api/v1/extension/${extId}/invoice/install`,
        null,
        {
          ext_id: extId,
          archive: release.archive,
          source_repo: release.source_repo,
          cost_sats: release.paidAmount,
          version: release.version
        }
      )
      return data
    },

    async requestPaymentForEnable(extId, amount) {
      const {data} = await LNbits.api.request(
        'PUT',
        `/api/v1/extension/${extId}/invoice/enable`,
        null,
        {
          amount
        }
      )
      return data
    },

    clearHangingInvoice(release) {
      this.forgetPaylinkHash(release.pay_link)
      release.payment_hash = null
    },

    rememberPaylinkHash(pay_link, payment_hash) {
      this.$q.localStorage.set(
        `lnbits.extensions.paylink.${pay_link}`,
        payment_hash
      )
    },
    getPaylinkHash(pay_link) {
      return this.$q.localStorage.getItem(
        `lnbits.extensions.paylink.${pay_link}`
      )
    },
    forgetPaylinkHash(pay_link) {
      this.$q.localStorage.remove(`lnbits.extensions.paylink.${pay_link}`)
    },
    subscribeToPaylinkWs(pay_link, payment_hash) {
      const url = new URL(`${pay_link}/${payment_hash}`)
      url.protocol = url.protocol === 'https:' ? 'wss' : 'ws'
      this.paylinkWebsocket = new WebSocket(url)
      this.paylinkWebsocket.addEventListener('message', async ({data}) => {
        const resp = JSON.parse(data)
        if (resp.paid) {
          Quasar.Notify.create({
            type: 'positive',
            message: 'Invoice Paid!'
          })
          this.installExtension(this.selectedRelease)
        } else {
          Quasar.Notify.create({
            type: 'warning',
            message: 'Invoice tracking lost!'
          })
        }
      })
    },
    unsubscribeFromPaylinkWs() {
      try {
        this.paylinkWebsocket && this.paylinkWebsocket.close()
      } catch (error) {
        console.warn(error)
      }
    },

    hasNewVersion(extension) {
      if (extension.installedRelease && extension.latestRelease) {
        return (
          extension.installedRelease.version !== extension.latestRelease.version
        )
      }
    },
    isInstalledVersion(extension, release) {
      if (extension.installedRelease) {
        return (
          extension.installedRelease.source_repo === release.source_repo &&
          extension.installedRelease.version === release.version
        )
      }
    },
    getReleaseIcon(release) {
      if (!release.is_version_compatible) return 'block'
      if (release.isInstalled) return 'download_done'

      return 'download'
    },
    getReleaseIconColor(release) {
      if (!release.is_version_compatible) return 'text-red'
      if (release.isInstalled) return 'text-green'

      return ''
    },
    extensionOpenUrl(extension) {
      return extension.isWasm ? `/ext/${extension.id}` : `/${extension.id}`
    },
    permissionLabelById(permissionId) {
      const key = `extension_permission_${String(permissionId).replace(
        /[^A-Za-z0-9]/g,
        '_'
      )}`
      const label = this.$t(key)
      return label === key ? permissionId : label
    },
    walletName(walletId) {
      const wallet = (this.g.user.wallets || []).find(
        wallet => wallet.id === walletId
      )
      return wallet ? wallet.name || wallet.id : walletId
    },
    userPermissionRowCaption(row) {
      return `${row.walletName} (${row.walletId.slice(0, 8)}...)`
    },
    isBackgroundPaymentPermission(row) {
      return row.permissionId === 'wallet.pay_invoice_background'
    },
    userPermissionGrantPayload(row) {
      return {
        wallet_id: row.walletId,
        max_amount: this.positiveInteger(row.grant.max_amount, 0),
        destination_policy: this.backgroundPaymentDestinationPolicy(
          row.grant.destination_policy
        )
      }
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
    backgroundPaymentGrantIncreased(row, payload) {
      const original = row.grant._original || {}
      const originalAmount = this.positiveInteger(original.max_amount, 0)
      const originalPolicy = this.backgroundPaymentDestinationPolicy(
        original.destination_policy
      )
      return (
        payload.max_amount > originalAmount ||
        (originalPolicy === 'own_wallets_only' &&
          payload.destination_policy === 'external_allowed')
      )
    },
    confirmUserPermissionIncrease() {
      return new Promise(resolve => {
        let resolved = false
        const finish = value => {
          if (resolved) return
          resolved = true
          resolve(value)
        }
        LNbits.utils
          .confirmDialog(
            'This increases what the extension can do with this wallet. Continue?'
          )
          .onOk(() => finish(true))
          .onCancel(() => finish(false))
          .onDismiss(() => finish(false))
      })
    },
    async saveUserPermissionGrant(row) {
      const editor = this.managedExtensionPermissions
      const extensionId = editor.loadedExtensionId
      if (!this.isBackgroundPaymentPermission(row)) return
      const payload = this.userPermissionGrantPayload(row)
      if (!payload.max_amount) {
        Quasar.Notify.create({
          type: 'negative',
          message: 'Max payment amount must be greater than zero.'
        })
        return
      }
      if (
        this.backgroundPaymentGrantIncreased(row, payload) &&
        !(await this.confirmUserPermissionIncrease())
      ) {
        return
      }

      if (!this.isCurrentPermissionEditor(editor, extensionId)) return
      editor.savingKey = row.key
      try {
        await LNbits.api.request(
          'POST',
          `/api/v1/extension/${extensionId}/permissions/background-payment`,
          null,
          payload
        )
        if (!this.isCurrentPermissionEditor(editor, extensionId)) return
        Quasar.Notify.create({
          type: 'positive',
          message: 'Permission updated.'
        })
        await this.loadManagedExtensionPermissions()
      } catch (error) {
        if (!this.isCurrentPermissionEditor(editor, extensionId)) return
        console.warn(error)
        LNbits.utils.notifyApiError(error)
      } finally {
        if (this.isCurrentPermissionEditor(editor, extensionId))
          editor.savingKey = ''
      }
    },
    deleteUserPermissionGrant(row) {
      const editor = this.managedExtensionPermissions
      const extensionId = editor.loadedExtensionId
      LNbits.utils
        .confirmDialog('Remove this permission grant?')
        .onOk(async () => {
          if (!this.isCurrentPermissionEditor(editor, extensionId)) return
          editor.deletingKey = row.key
          try {
            const grantId = encodeURIComponent(row.grantId)
            await LNbits.api.request(
              'DELETE',
              `/api/v1/extension/${extensionId}/permissions/user/${grantId}`
            )
            if (!this.isCurrentPermissionEditor(editor, extensionId)) return
            Quasar.Notify.create({
              type: 'positive',
              message: 'Permission removed.'
            })
            await this.loadManagedExtensionPermissions()
          } catch (error) {
            if (!this.isCurrentPermissionEditor(editor, extensionId)) return
            console.warn(error)
            LNbits.utils.notifyApiError(error)
          } finally {
            if (this.isCurrentPermissionEditor(editor, extensionId))
              editor.deletingKey = ''
          }
        })
    },
    async getGitHubReleaseDetails(release) {
      if (!release.is_github_release || release.loaded) {
        return
      }
      const [org, repo] = release.source_repo.split('/')
      release.inProgress = true
      try {
        const {data} = await LNbits.api.request(
          'GET',
          `/api/v1/extension/release/${org}/${repo}/${release.version}`
        )
        release.loaded = true
        release.is_version_compatible = data.is_version_compatible
        release.min_lnbits_version = data.min_lnbits_version
        release.warning = data.warning
        release.extension_type = data.extension_type
        release.permissions = data.permissions || []
      } catch (error) {
        console.warn(error)
        release.error = error
        LNbits.utils.notifyApiError(error)
      } finally {
        release.inProgress = false
      }
    },
    async resolveExtensionPermissionGrant(release) {
      const permissions = this.extensionPermissionsForRelease(release)
      if (
        !this.releaseRequiresPermissionGrant(release) ||
        !permissions.length
      ) {
        return []
      }
      if (release.grantedPermissions) {
        return release.grantedPermissions
      }
      const grantedPermissions =
        await this.confirmExtensionPermissions(permissions)
      if (!grantedPermissions) {
        return null
      }
      release.grantedPermissions = grantedPermissions
      return grantedPermissions
    },
    extensionPermissionsForRelease(release) {
      return release.permissions || this.selectedExtension?.permissions || []
    },
    releaseRequiresPermissionGrant(release) {
      return (
        release.extension_type === 'wasm' ||
        this.selectedExtension?.isWasm === true
      )
    },
    async confirmExtensionPermissions(permissions) {
      const draft = this.cloneEditableExtensionPermissions(permissions)
      if (draft.some(p => p.id === ADDRESS_HANDLER)) {
        const id = this.selectedExtension.id
        try {
          await this.prepareAddressHandler(draft, id)
        } catch (error) {
          LNbits.utils.notifyApiError(error)
          return null
        }
        if (this.selectedExtension?.id !== id) return null
      }
      return new Promise(resolve => {
        this.selectedRelease = null
        const http = draft.find(permission => permission.id === 'http.request')
        // A manifest can request access, but only the admin can check the box.
        const requestsAnyHttps = http?.allow_any_https === true
        if (http) http.allow_any_https = false
        this.permissionGrant = {
          show: true,
          permissions: draft,
          requestsAnyHttps,
          resolve
        }
        this.showManageExtensionDialog = true
      })
    },
    grantExtensionPermissions() {
      if (
        !this.validateExtensionPermissionLimits(
          this.permissionGrant.permissions
        )
      ) {
        return
      }
      this.resolveExtensionPermissionDialog(
        this.selectedPermissions(this.permissionGrant.permissions)
      )
    },
    cancelExtensionPermissions() {
      this.resolveExtensionPermissionDialog(null)
    },
    onManageExtensionDialogHide() {
      if (this.permissionGrant.show) {
        this.resolveExtensionPermissionDialog(null)
      }
    },
    resolveExtensionPermissionDialog(grantedPermissions) {
      const resolve = this.permissionGrant.resolve
      this.permissionGrant = {
        show: false,
        permissions: [],
        resolve: null
      }
      this.showManageExtensionDialog = false
      if (resolve) {
        resolve(grantedPermissions)
      }
    },
    permissionGrantHasHighRisk() {
      return window.LNbitsExtensionPermissions.hasHighRisk({
        permissions: this.permissionGrant.permissions,
        extensions: this.extensions,
        translate: key => this.$t(key)
      })
    },
    async selectAllUpdatableExtensionss() {
      this.updatableExtensions.forEach(e => (e.selectedForUpdate = true))
    },
    async updateSelectedExtensions() {
      let count = 0
      for (const ext of this.updatableExtensions) {
        try {
          if (!ext.selectedForUpdate) {
            continue
          }
          if (ext.isWasm) {
            Quasar.Notify.create({
              type: 'warning',
              message: `Skipping ${ext.id}; this extension update requires permission approval.`
            })
            continue
          }
          ext.inProgress = true
          await LNbits.api.request('POST', `/api/v1/extension`, null, {
            ext_id: ext.id,
            archive: ext.latestRelease.archive,
            source_repo: ext.latestRelease.source_repo,
            payment_hash: ext.latestRelease.payment_hash,
            version: ext.latestRelease.version
          })
          count++
          ext.isAvailable = true
          ext.isInstalled = true
          ext.isUpgraded = true
          ext.inProgress = false
          ext.installedRelease = ext.latestRelease
          ext.isActive = true
          this.toggleExtension(ext)
        } catch (err) {
          console.warn(err)
          Quasar.Notify.create({
            type: 'negative',
            message: `Failed to update ${ext.id}!`
          })
        } finally {
          ext.inProgress = false
        }
      }
      Quasar.Notify.create({
        type: count ? 'positive' : 'warning',
        message: `${count ? count : 'No'} extensions updated!`
      })
      this.showUpdateAllDialog = false
    },
    formatAvg(raw) {
      const val = Number(raw || 0)
      return Math.round((val / 2 / 100) * 2) / 2
    },

    async loadReviewStats() {
      if (!this.reviewsUrl) {
        console.info('Extension reviews are not configured')
        return
      }
      try {
        const {data} = await LNbits.api.request(
          'GET',
          `/api/v1/extension/reviews/tags`
        )
        const map = {}
        data.forEach(stat => {
          map[stat.tag] = stat
        })
        this.extensions.forEach(ext => {
          ext.reviewStats = map[ext.id] || null
        })
        this.filterExtensions(this.searchTerm, this.tab)
      } catch (error) {
        console.warn(error)
      }
    },
    async openReviews(extension) {
      const targetExtension =
        extension ||
        (this.selectedExtensionDetails
          ? this.extensions.find(e => e.id === this.selectedExtensionDetails.id)
          : null)
      if (!targetExtension) {
        return
      }
      if (!this.reviewsUrl) {
        Quasar.Notify.create({
          type: 'warning',
          message: this.$t('reviews_url_not_configured')
        })
        return
      }
      this.reviewsDialog.extension = targetExtension
      this.selectedExtension = extension
      this.reviewsDialog.show = true
      await this.getTagReviews()
    },
    async getTagReviews(props) {
      if (!this.reviewsUrl) {
        Quasar.Notify.create({
          type: 'warning',
          message: this.$t('reviews_url_not_configured')
        })
        return
      }
      try {
        this.reviewsTable.loading = true
        const params = LNbits.utils.prepareFilterQuery(this.reviewsTable, props)
        const {data} = await LNbits.api.request(
          'GET',
          `/api/v1/extension/reviews/${this.selectedExtension.id}?${params}`
        )
        this.reviews = data.data
        this.reviewsTable.pagination.rowsNumber = data.total
      } catch (e) {
        LNbits.utils.notifyApiError(e)
      } finally {
        this.reviewsTable.loading = false
      }
    },

    formatReviewDate(val) {
      if (!val) return ''
      const numeric = Number(val)
      if (!Number.isNaN(numeric)) {
        return this.utils.formatTimestamp(numeric)
      }
      return this.utils.formatDate(val)
    },
    async submitReview() {
      if (!this.reviewsDialog.extension || !this.reviewsUrl) {
        return
      }
      this.reviewsDialog.submitting = true
      try {
        const payload = {
          tag: this.reviewsDialog.extension.id,
          name: this.reviewsDialog.form.name,
          rating: this.reviewsDialog.form.rating * 100,
          comment: this.reviewsDialog.form.comment
        }
        const {data} = await LNbits.api.request(
          'PUT',
          `/api/v1/extension/reviews`,
          null,
          payload
        )
        if (data.payment_request) {
          this.openInvoiceDialog(data.payment_request, data.payment_hash)
        } else {
          Quasar.Notify.create({
            type: 'positive',
            message: 'Review submitted'
          })
          this.resetReviewForm()
          await this.getTagReviews()
          await this.loadReviewStats()
        }
      } catch (error) {
        LNbits.utils.notifyApiError(error)
      } finally {
        this.reviewsDialog.submitting = false
      }
    },
    openInvoiceDialog(invoice, hash) {
      this.paymentDialog.invoice = invoice
      this.paymentDialog.hash = hash
      this.paymentDialog.show = true
      this.listenForPayment(hash)
    },
    resetReviewForm() {
      this.reviewsDialog.form = {
        name: '',
        rating: 0,
        comment: ''
      }
      this.paymentDialog = {
        show: false,
        invoice: '',
        hash: ''
      }
    },
    listenForPayment(hash) {
      try {
        const base = new URL(this.reviewsUrl)
        base.protocol = base.protocol === 'https:' ? 'wss:' : 'ws:'
        base.pathname = `/api/v1/payments/ws/${hash}`
        const ws = new WebSocket(base)
        ws.addEventListener('message', async ({data}) => {
          if (LNbits.utils.parseJSONSafe(data)?.status !== 'success') return
          Quasar.Notify.create({
            type: 'positive',
            message: this.$t('reviews_invoice_paid')
          })
          this.paymentDialog.show = false
          this.resetReviewForm()
          setTimeout(async () => {
            await this.getTagReviews()
          }, 1000)

          await this.loadReviewStats()
          ws.close()
        })
      } catch (error) {
        console.warn(error)
      }
    },
    async fetchAllExtensions() {
      try {
        const {data} = await LNbits.api.request('GET', `/api/v1/extension/all`)
        data.forEach(ext => {
          ext.categories?.forEach(category => this.categories.add(category))
        })
        return data
      } catch (error) {
        console.warn(error)
        LNbits.utils.notifyApiError(error)
        return []
      }
    }
  },
  async created() {
    this.extensions = await this.fetchAllExtensions()
    this.reviewsUrl = this.g.settings.extensionsReviewsUrl

    if (this.g.user.extensions.length === 0) {
      this.tab = 'all'
    }

    const extId = window.location.hash.replace('#', '')
    const ext = this.extensions.find(ext => ext.id === extId)

    if (ext) {
      this.searchTerm = ext.id
      if (ext.isInstalled) this.tab = 'installed'
    }
    this.updatableExtensions = this.extensions.filter(ext =>
      this.hasNewVersion(ext)
    )

    await this.loadReviewStats()

    this.filterExtensions(this.searchTerm, this.tab)
  }
}
