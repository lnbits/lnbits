window.app.component('lnbits-manage-wallet-list', {
  template: '#lnbits-manage-wallet-list',
  data() {
    return {
      activeWalletId: null
    }
  },
  computed: {
    maxWallets() {
      return this.g.user?.extra?.visible_wallet_count || 10
    }
  },
  watch: {
    $route(to) {
      if (to.path.startsWith('/wallet/')) {
        this.activeWalletId = to.params.id
      } else {
        this.activeWalletId = null
      }
    },
    'g.user.wallets': {
      handler() {
        this.paymentEvents()
      },
      deep: true,
      immediate: true
    }
  },
  created() {
    if (this.g.user && this.g.walletEventListeners.length === 0) {
      this.paymentEvents()
    }
  },
  methods: {
    openNewWalletDialog() {
      if (this.g.user.walletInvitesCount) {
        this.g.newWalletType = 'lightning-shared'
      } else {
        this.g.newWalletType = 'lightning'
      }
    },
    onWebsocketMessage(ev) {
      const data = JSON.parse(ev.data)
      if (!data.payment) {
        console.error('ws message no payment', data)
        return
      }
      // update sidebar wallet balances
      this.g.user.wallets.forEach(w => {
        if (w.id === data.payment.wallet_id) {
          w.sat = data.wallet_balance
        }
      })
      // if current wallet, update balance and payments
      if (this.g.wallet?.id === data.payment.wallet_id) {
        this.g.wallet.sat = data.wallet_balance
        // lnbits-payment-list is watching
        this.g.updatePayments = !this.g.updatePayments
        this.g.updatePaymentsHash = !this.g.updatePaymentsHash
      }
      // NOTE: react only on incoming payments for now
      if (data.payment.amount > 0) {
        eventReaction(data.wallet_balance * 1000)
      }
    },
    paymentEvents() {
      if (!this.g.user) return
      let timeout
      const wallets = this.g.user.wallets.slice(0, this.maxWallets)
      wallets.forEach(wallet => {
        if (!this.g.walletEventListeners.includes(wallet.id)) {
          this.g.walletEventListeners.push(wallet.id)
          const ws = new WebSocket(
            `${websocketPrefix}${window.location.host}/api/v1/wallet/ws/${wallet.id}`
          )
          let receivedPayment = false
          ws.onmessage = ev => {
            receivedPayment = true
            this.onWebsocketMessage(ev)
          }
          ws.onopen = async () => {
            console.log('ws connected for wallet', wallet.id)
            try {
              const {data} = await LNbits.api.getWallet(wallet)
              // A live payment already refreshed the UI if it arrived meanwhile.
              if (receivedPayment || ws.readyState !== WebSocket.OPEN) return
              const currentWallet = this.g.user?.wallets.find(
                w => w.id === wallet.id
              )
              if (!currentWallet) return
              currentWallet.sat = Math.floor(data.balance / 1000)
              if (this.g.wallet?.id === wallet.id) {
                this.g.wallet.sat = currentWallet.sat
                this.g.updatePayments = !this.g.updatePayments
              }
            } catch {
              console.warn('Failed to refresh wallet', wallet.id)
            }
          }
          // onclose and onerror can both happen on their own or together,
          // so we add a clearTimeout to avoid multiple reconnections
          ws.onclose = () => {
            console.log('ws closed, reconnecting...', wallet.id)
            this.g.walletEventListeners = this.g.walletEventListeners.filter(
              id => id !== wallet.id
            )
            clearTimeout(timeout)
            timeout = setTimeout(this.paymentEvents, 5000)
          }
          ws.onerror = () => {
            console.warn('ws error, reconnecting...', wallet.id)
            this.g.walletEventListeners = this.g.walletEventListeners.filter(
              id => id !== wallet.id
            )
            clearTimeout(timeout)
            timeout = setTimeout(this.paymentEvents, 5000)
          }
        }
      })
    }
  }
})
