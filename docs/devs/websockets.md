---
layout: default
parent: For developers
title: Websockets
nav_order: 2
---

# Websockets

## Listening for payments

Use the dedicated WebSocket endpoints below to receive payment updates from LNbits.
Anyone who knows a generic channel's `item_id` can publish messages to
`/api/v1/ws/{item_id}`, so a message on that channel cannot confirm a payment.
In the examples, set `LNBITS_HOST` to your instance's hostname, including the port if needed.

### Single payment status

Anyone with the payment hash can subscribe to `/api/v1/payments/ws/{payment_hash}`.
Each update contains a single `status` field with the value `pending`, `success`,
or `failed`. Only `{"status":"success"}` confirms payment.

```sh
wscat -c "wss://$LNBITS_HOST/api/v1/payments/ws/$PAYMENT_HASH"
```

### Wallet payment notifications

Subscribe to `/api/v1/wallet/ws/{wallet_id}` for the payment details (`payment`)
and the wallet balance in satoshis (`wallet_balance`). Server-side listeners can
send the wallet's invoice key in the `X-Api-Key` header. A signed-in browser on
the same origin can use its LNbits session cookie.

```sh
wscat -c "wss://$LNBITS_HOST/api/v1/wallet/ws/$WALLET_ID" -H "X-Api-Key: $INVOICE_KEY"
```

## Generic channels

`websockets` are a great way to add a two way instant data channel between server and client.

LNbits has a useful in built websocket tool. With a websocket client connect to (obv change `somespecificid`) `wss://demo.lnbits.com/api/v1/ws/somespecificid` (you can use an online websocket tester). Now make a get to `https://demo.lnbits.com/api/v1/ws/somespecificid/somedata`. You can send data to that websocket by using `from lnbits.core.services import websocketUpdater` and the function `websocketUpdater("somespecificid", "somdata")`.

Example vue-js function for listening to the websocket:

```
initWs: async function () {
    if (location.protocol !== 'http:') {
        localUrl =
          'wss://' +
          document.domain +
          ':' +
          location.port +
          '/api/v1/ws/' +
          self.item.id
      } else {
        localUrl =
          'ws://' +
          document.domain +
          ':' +
          location.port +
          '/api/v1/ws/' +
          self.item.id
      }
    this.ws = new WebSocket(localUrl)
    this.ws.addEventListener('message', async ({data}) => {
      const res = JSON.parse(data.toString())
      console.log(res)
    })
},
```
