import {encodeBytes} from 'nostr-tools/nip19'
import type {E2EWallet} from './extension-helpers'

export function walletPayLnurl(baseUrl: string, wallet: E2EWallet): string {
  if (!wallet.lightningAddress) {
    throw new Error(`Wallet ${wallet.id} has no Lightning address`)
  }
  const url = new URL(
    `/.well-known/lnurlp/${encodeURIComponent(wallet.lightningAddress)}`,
    baseUrl
  )
  return encodeBytes('lnurl', new TextEncoder().encode(url.href))
}
