;(function () {
  function translate(translateFn, key) {
    return translateFn ? translateFn(key) : key
  }

  function permissionI18nKey(permission) {
    return `extension_permission_${permission.id.replace(/[^A-Za-z0-9]/g, '_')}`
  }

  function permissionLabel(permission, translateFn) {
    const key = permissionI18nKey(permission)
    const label = translate(translateFn, key)
    return label === key ? permission.id : label
  }

  function permissionManifestDescription(permission) {
    return typeof permission.description === 'string'
      ? permission.description
      : ''
  }

  function lowRisk(translateFn) {
    return {
      level: 'low',
      color: 'grey-6',
      label: translate(translateFn, 'extension_permission_risk_low'),
      warning: ''
    }
  }

  function mediumRisk(translateFn, warningKey) {
    return {
      level: 'medium',
      color: 'warning',
      label: translate(translateFn, 'extension_permission_risk_medium'),
      warning: warningKey ? translate(translateFn, warningKey) : ''
    }
  }

  function highRisk(translateFn, warningKey) {
    return {
      level: 'high',
      color: 'negative',
      label: translate(translateFn, 'extension_permission_risk_high'),
      warning: translate(translateFn, warningKey)
    }
  }

  function extensionDisplayName(extensions, extensionId) {
    const extension = (extensions || []).find(
      extension => extension.id === extensionId
    )
    return extension?.name || extensionId
  }

  function extensionApiPermissionTargets(permission, extensions) {
    const extensionPolicies = permission.policies
    if (!Array.isArray(extensionPolicies)) return []
    return extensionPolicies
      .map(extension => {
        const extensionId =
          typeof extension === 'string' ? extension : extension?.id
        if (!extensionId) return null
        const access =
          typeof extension === 'string'
            ? ['read']
            : Array.isArray(extension.access) && extension.access.length
              ? extension.access
              : ['read']
        return {
          id: extensionId,
          name: extensionDisplayName(extensions, extensionId),
          access
        }
      })
      .filter(Boolean)
  }

  function permissionRiskForPermission(permission, extensions, translateFn) {
    if (permission.id.startsWith('messaging.')) {
      return highRisk(translateFn, 'extension_permission_warning_messaging')
    }
    if (permission.id === 'wallet.create_and_spend') {
      return highRisk(
        translateFn,
        'extension_permission_warning_wallet_create_and_spend'
      )
    }
    if (
      ['wallet.pay_invoice', 'wallet.pay_invoice_background'].includes(
        permission.id
      )
    ) {
      return highRisk(
        translateFn,
        permission.id === 'wallet.pay_invoice_background'
          ? 'extension_permission_warning_wallet_pay_invoice_background'
          : 'extension_permission_warning_wallet_pay_invoice'
      )
    }
    if (permission.id === 'extension.api.request') {
      const hasWriteAccess = extensionApiPermissionTargets(
        permission,
        extensions
      ).some(target => target.access.includes('write'))
      return hasWriteAccess
        ? highRisk(
            translateFn,
            'extension_permission_warning_extension_api_request_write'
          )
        : mediumRisk(translateFn)
    }
    if (
      permission.id === 'http.request' &&
      permission.allow_any_https === true
    ) {
      return highRisk(translateFn, 'extension_permission_http_any_warning')
    }
    if (
      [
        'http.request',
        'websocket.connect',
        'websocket.connect_internal',
        'websocket.listen'
      ].includes(permission.id)
    ) {
      return mediumRisk(translateFn)
    }
    if (permission.id === 'assets') {
      return mediumRisk(translateFn, 'extension_permission_warning_assets')
    }
    if (permission.id === 'wallet.payments.read') {
      return mediumRisk(
        translateFn,
        'extension_permission_warning_wallet_payments_read'
      )
    }
    if (permission.id === 'wallet.payments.watch') {
      return mediumRisk(
        translateFn,
        'extension_permission_warning_wallet_payments_watch'
      )
    }
    if (['websocket.publish', 'websocket.subscribe'].includes(permission.id)) {
      return mediumRisk(translateFn)
    }
    if (
      [
        'nostr.publish',
        'ui.camera.preview',
        'ext.download',
        'wallet.list',
        'wallet.balance.read',
        'wallet.create_invoice_public',
        'ext.storage.append_public',
        'ext.storage.transaction',
        'ext.storage.read_public'
      ].includes(permission.id)
    ) {
      return mediumRisk(translateFn)
    }
    return lowRisk(translateFn)
  }

  function permissionRisk(permissions, extensions, translateFn) {
    const risks = permissions.map(permission =>
      permissionRiskForPermission(permission, extensions, translateFn)
    )
    const highestRisk = risks.find(risk => risk.level === 'high')
    if (highestRisk) return highestRisk
    return risks.find(risk => risk.level === 'medium') || lowRisk(translateFn)
  }

  function permissionOrderIndex(permissionId) {
    const order = [
      'wallet.pay_invoice',
      'wallet.pay_invoice_background',
      'wallet.create_and_spend',
      'messaging.send_email',
      'messaging.send_nostr_dm',
      'messaging.send_telegram_message',
      'wallet.payments.read',
      'wallet.payments.watch',
      'wallet.list',
      'wallet.balance.read',
      'extension.api.request',
      'websocket.connect_internal',
      'http.request',
      'nostr.publish',
      'ui.camera.preview',
      'ui.camera.scan_qr',
      'ext.download',
      'websocket',
      'websocket.publish',
      'websocket.subscribe',
      'assets',
      'ext.storage.read',
      'ext.storage.write',
      'ext.storage.transaction',
      'ext.storage.read_public',
      'ext.storage.append_public',
      'wallet.create_invoice_public',
      'wallet.create_invoice',
      'utils.basic'
    ]
    const index = order.indexOf(permissionId)
    return index === -1 ? order.length : index
  }

  function publicStorageFieldGroups(permission) {
    const tables = permission.policies
    if (!Array.isArray(tables)) return []
    return tables
      .map(table => {
        const tableName =
          typeof table === 'string' ? table : table?.table_name || ''
        const fields =
          typeof table === 'string' || !Array.isArray(table?.public_fields)
            ? []
            : table.public_fields.filter(
                field => typeof field === 'string' && field
              )
        const sourceIdField =
          typeof table === 'string' ||
          typeof table?.source_id_field !== 'string'
            ? ''
            : table.source_id_field
        return tableName ? {table: tableName, fields, sourceIdField} : null
      })
      .filter(Boolean)
  }

  function httpRequestPermissionHosts(permission) {
    const hosts = permission.policies
    if (!Array.isArray(hosts)) return []
    return [...new Set(hosts.map(httpPolicyHost).filter(Boolean))]
  }

  function httpPolicyHost(policy) {
    const host = typeof policy === 'string' ? policy : policy?.host
    if (typeof host !== 'string') return null
    // Legacy paths grant the whole origin. Keep unparseable entries visible.
    return httpsOrigin(host, true) || host
  }

  function httpsOrigin(value, allowPath = false) {
    const input = value?.trim().toLowerCase()
    // URL would repair a missing authority by treating the path as a host.
    if (!input?.startsWith('https://') || input.startsWith('https:///'))
      return null
    try {
      const url = new URL(input)
      const origin = input.endsWith('/') ? input.slice(0, -1) : input
      if (
        url.username ||
        url.password ||
        url.port === '0' ||
        url.hostname.includes('*') ||
        (!allowPath && origin !== url.origin && origin !== url.origin + ':443')
      ) {
        return null
      }
      return url.origin
    } catch {
      return null
    }
  }

  function publicInvoicePolicies(permission) {
    const policies = permission.policies
    if (!Array.isArray(policies)) return []
    return policies
      .map(policy => {
        if (!policy || typeof policy !== 'object') return null
        const table = policy.table
        const walletField = policy.wallet_field
        if (typeof table !== 'string' || !table) return null
        if (typeof walletField !== 'string' || !walletField) return null
        return {table, walletField}
      })
      .filter(Boolean)
  }

  function publicAppendPolicies(permission) {
    const policies = permission.policies
    if (!Array.isArray(policies)) return []
    return policies
      .map(policy => {
        if (!policy || typeof policy !== 'object') return null
        const table = policy.table
        const sourceTable = policy.source_table
        const sourceIdField = policy.source_id_field
        const allowedFields = Array.isArray(policy.allowed_fields)
          ? policy.allowed_fields.filter(
              field => typeof field === 'string' && field
            )
          : []
        const maxRowsPerSource = Number.isInteger(policy.max_rows_per_source)
          ? policy.max_rows_per_source
          : 10000
        if (typeof table !== 'string' || !table) return null
        if (typeof sourceTable !== 'string' || !sourceTable) return null
        if (typeof sourceIdField !== 'string' || !sourceIdField) return null
        return {
          table,
          sourceTable,
          sourceIdField,
          allowedFields,
          maxRowsPerSource,
          rawPolicy: policy
        }
      })
      .filter(Boolean)
  }

  function websocketPublishPolicies(permission) {
    const policies = permission.policies
    if (!Array.isArray(policies)) return []
    return policies
      .map(policy => {
        if (!policy || typeof policy !== 'object') return null
        const maxMessagesPerSecond = Number.isInteger(
          policy.max_messages_per_second
        )
          ? policy.max_messages_per_second
          : 0
        return {
          maxMessagesPerSecond,
          rawPolicy: policy
        }
      })
      .filter(Boolean)
  }

  function permissionDisplayItem(permissions, extensions, translateFn) {
    const permission = permissions[0]
    const isReadWriteStorage =
      permissions.length === 2 &&
      permissions.some(permission => permission.id === 'ext.storage.read') &&
      permissions.some(permission => permission.id === 'ext.storage.write')
    const isWebsocket =
      permissions.every(permission =>
        ['websocket.publish', 'websocket.subscribe'].includes(permission.id)
      ) &&
      permissions.some(permission => permission.id === 'websocket.publish') &&
      permissions.some(permission => permission.id === 'websocket.subscribe')
    const descriptions = permissions
      .map(permission => permissionManifestDescription(permission))
      .filter(Boolean)
    const item = {
      id: isReadWriteStorage
        ? 'ext.storage.read_write'
        : isWebsocket
          ? 'websocket'
          : permission.id,
      label: isReadWriteStorage
        ? translate(translateFn, 'extension_permission_ext_storage_read_write')
        : isWebsocket
          ? translate(translateFn, 'extension_permission_websocket')
          : permissionLabel(permission, translateFn),
      risk: permissionRisk(permissions, extensions, translateFn),
      badges: [],
      descriptions,
      fieldGroups: [],
      appendPolicies: [],
      websocketPublishPolicies: [],
      invoicePolicies: [],
      extensionAccess: [],
      httpHosts: []
    }

    if (permission.id === 'ext.storage.read_public') {
      item.fieldGroups = publicStorageFieldGroups(permission)
      item.badges = item.fieldGroups.map(group => ({
        key: group.table,
        label: group.table
      }))
    }

    if (permission.id === 'websocket.connect_internal') {
      item.badges = (permission.policies || []).map(({id}) => ({
        key: id,
        label: extensionDisplayName(extensions, id)
      }))
    }

    if (permission.id === 'extension.api.request') {
      item.extensionAccess = extensionApiPermissionTargets(
        permission,
        extensions
      )
      item.badges = item.extensionAccess.map(target => ({
        key: target.id,
        label: target.name
      }))
    }

    if (permission.id === 'http.request') {
      item.allowAnyHttps = permission.allow_any_https === true
      item.httpHosts = httpRequestPermissionHosts(permission)
    }

    if (permission.id === 'wallet.create_invoice_public') {
      item.invoicePolicies = publicInvoicePolicies(permission)
    }

    if (permission.id === 'ext.storage.append_public') {
      item.appendPolicies = publicAppendPolicies(permission)
      item.badges = item.appendPolicies.map(policy => ({
        key:
          policy.table + ':' + policy.sourceTable + ':' + policy.sourceIdField,
        label: policy.table
      }))
    }

    const websocketPublishPermission = permissions.find(
      permission => permission.id === 'websocket.publish'
    )
    if (websocketPublishPermission) {
      item.websocketPublishPolicies = websocketPublishPolicies(
        websocketPublishPermission
      )
    }

    return item
  }

  function displayItems({permissions, extensions, translate}) {
    const permissionList = permissions || []
    const permissionsById = new Map(
      permissionList.map(permission => [permission.id, permission])
    )
    const hasReadWriteStorage =
      permissionsById.has('ext.storage.read') &&
      permissionsById.has('ext.storage.write')
    const hasWebsocket =
      permissionsById.has('websocket.publish') &&
      permissionsById.has('websocket.subscribe')
    let addedReadWriteStorage = false
    let addedWebsocket = false

    const riskOrder = {high: 0, medium: 1, low: 2}
    return permissionList
      .map(permission => {
        if (
          hasReadWriteStorage &&
          ['ext.storage.read', 'ext.storage.write'].includes(permission.id)
        ) {
          if (addedReadWriteStorage) return null
          addedReadWriteStorage = true
          return {
            orderId: 'ext.storage.read',
            permissions: [
              permissionsById.get('ext.storage.read'),
              permissionsById.get('ext.storage.write')
            ]
          }
        }
        if (
          hasWebsocket &&
          ['websocket.publish', 'websocket.subscribe'].includes(permission.id)
        ) {
          if (addedWebsocket) return null
          addedWebsocket = true
          return {
            orderId: 'websocket',
            permissions: [
              permissionsById.get('websocket.publish'),
              permissionsById.get('websocket.subscribe')
            ]
          }
        }
        return {
          orderId: permission.id,
          permissions: [permission]
        }
      })
      .filter(Boolean)
      .map(group => ({
        order: permissionOrderIndex(group.orderId),
        item: permissionDisplayItem(
          group.permissions,
          extensions || [],
          translate
        )
      }))
      .sort(
        (a, b) =>
          riskOrder[a.item.risk.level] - riskOrder[b.item.risk.level] ||
          a.order - b.order
      )
      .map(group => group.item)
  }

  window.LNbitsExtensionPermissions = {
    displayItems,
    hasHighRisk({permissions, extensions, translate}) {
      return displayItems({permissions, extensions, translate}).some(
        permission => permission.risk.level === 'high'
      )
    }
  }

  window.app.component('lnbits-extension-permissions', {
    template: '#lnbits-extension-permissions',
    props: {
      permissions: {
        type: Array,
        default: () => []
      },
      extensions: {
        type: Array,
        default: () => []
      },
      editableAppendPublicLimits: {
        type: Boolean,
        default: false
      },
      maxRowsPerSourceLimit: {
        type: Number,
        default: 1000000
      },
      editableWebsocketPublishLimits: {
        type: Boolean,
        default: false
      },
      editableSchedulerUserLimits: {
        type: Boolean,
        default: false
      },
      internalTargets: {
        type: Array,
        default: () => []
      },
      editableHttpHosts: {
        type: Boolean,
        default: false
      },
      maxMessagesPerSecondLimit: {
        type: Number,
        default: 100
      }
    },
    computed: {
      httpPermission() {
        return this.permissions.find(item => item.id === 'http.request')
      },
      displayItems() {
        return window.LNbitsExtensionPermissions.displayItems({
          permissions: this.permissions,
          extensions: this.extensions,
          translate: key => this.$t(key)
        })
      }
    },
    methods: {
      setInternalTarget(id, enabled) {
        if (!this.internalTargets.includes(id)) return
        const permission = this.permissions.find(
          p => p.id === 'websocket.connect_internal'
        )
        const selected = (permission.policies || []).filter(p => p.id !== id)
        if (enabled) selected.push({id})
        permission.policies = selected
      },
      isConfigurable(permission) {
        return (
          (permission.id === 'websocket.connect_internal' &&
            this.internalTargets.length > 0) ||
          (this.editableHttpHosts && permission.id === 'http.request') ||
          (this.editableAppendPublicLimits &&
            permission.appendPolicies.length > 0) ||
          (this.editableWebsocketPublishLimits &&
            permission.websocketPublishPolicies.length > 0) ||
          (this.editableSchedulerUserLimits &&
            permission.id === 'scheduler.user' &&
            this.permissions.some(
              item => item.id === permission.id && item.policies?.length
            ))
        )
      },
      setAllowAnyHttps(enabled) {
        if (!this.editableHttpHosts || !this.httpPermission) return
        this.httpPermission.allow_any_https = enabled === true
      },
      canEditHttpHostList(permission) {
        return (
          this.editableHttpHosts &&
          !!permission &&
          permission === this.httpPermission &&
          !permission.allow_any_https
        )
      },
      addHttpHost() {
        const permission = this.httpPermission
        if (!this.canEditHttpHostList(permission)) return
        const hosts = httpRequestPermissionHosts(permission)
        Quasar.Dialog.create({
          title: this.$t('extension_permission_http_add_host'),
          message: this.$t('extension_permission_http_origin_hint'),
          prompt: {
            model: '',
            type: 'url',
            placeholder: 'https://api.example.com',
            isValid: value => {
              const origin = httpsOrigin(value)
              return !!origin && !hosts.includes(origin)
            }
          },
          cancel: true
        }).onOk(value => {
          if (!this.canEditHttpHostList(permission)) return
          const host = httpsOrigin(value)
          if (!host || hosts.includes(host)) return
          permission.policies = [...(permission.policies || []), {host}]
        })
      },
      removeHttpHost(host) {
        const permission = this.httpPermission
        if (!this.canEditHttpHostList(permission)) return
        permission.policies = permission.policies.filter(
          policy => httpPolicyHost(policy) !== host
        )
      },
      publicInvoicePolicySentence(policy) {
        return `Invoices will be created using ${policy.walletField} from ${policy.table}.`
      },
      publicAppendPolicySentence(policy) {
        return `${policy.table} rows can be appended for ${policy.sourceTable} using ${policy.sourceIdField}. Limit: ${policy.maxRowsPerSource} rows per source.`
      },
      websocketPublishPolicySentence(policy) {
        return `Limit: ${policy.maxMessagesPerSecond} messages per second.`
      },
      permissionAccessLabel(access) {
        const key = `extension_permission_access_${access}`
        const label = this.$t(key)
        return label === key ? access : label
      }
    }
  })
})()
