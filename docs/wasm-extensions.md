---
layout: default
parent: For developers
title: WASM extensions
nav_order: 9
---

# Developing WASM extensions

**Read this guide before creating a WASM extension or choosing its architecture.**
Check the host APIs, execution context, browser restrictions, and release format
before copying an existing extension. The [extension setup guide](devs/extensions.md)
describes the separate Python workflow.

## Work directly in the extension directory

**Make extension changes directly in `data/wasm_extensions/<id>`**, or the
corresponding directory under the configured `LNBITS_WASM_EXTENSIONS_PATH`.
For Pricebot in this checkout, work in `data/wasm_extensions/pricebot`.
If that directory is a symlink, edit its existing target and preserve the link.

Keep the source, configuration, UI/assets, schema, migrations, tests, and rebuilt
WASM component in that extension directory. Run the extension's checks there.
Do not use a temporary copy or separate checkout as the primary working directory
unless the user explicitly requests it. Temporary test databases and fixtures
are fine, but completed extension changes must be present in the actual directory.

If filesystem permissions block an edit, request access to the actual target;
do not silently redirect the work elsewhere. If changes were already staged in
a temporary copy, reconcile them into the extension directory, preserve any
concurrent user edits, and verify the destination before reporting completion.
State separately whether the running instance has loaded the changes and whether
installation or permission approval is still required.

This working-directory rule does not authorize core edits. Core changes still
require the explicit approval described below and belong in their core files.

## Core changes require explicit user approval

**Never change LNbits core while creating, fixing, or updating a WASM extension
without first asking the user and receiving explicit approval for those core
changes.** Approval to work on an extension, including a general "go ahead", does
not authorize core changes. A missing host capability or a failing extension test
does not create an exception.

This applies to host APIs, the WASM runtime, scheduling and activation, permissions,
authentication, storage and migrations, core frontend code, core tests, and core
dependencies or build configuration. Do not change core indirectly through build
scripts, generated files, or patches in another checkout.

Read-only inspection of core is allowed. If the existing APIs cannot meet an
extension requirement, explain the limitation, any extension-only alternatives,
and the specific core changes and files proposed. Ask whether the user authorizes
that scope, then wait for their answer before editing core. Continue only the
extension work that does not depend on that approval.

## Review scope

This guide combines source and documentation review of all **16 extensions and
21 releases** in the [WASM registry snapshot](https://github.com/lnbits/lnbits-extensions-wasm/blob/2ee1c7b4adedeb49bb23fc2ac66af7564adc9527/extensions.json).
Reviewed on **2026-10-08**, against LNbits commit
`e6301243e82790ecd50550eb9ee6f1d20a1db799`. Core behavior below comes from this
checkout; extension examples are pinned to their registry-listed releases.
This was a static review of manifests, WIT, application source, frontend code,
build scripts, migrations, tests, and available documentation. It does not certify
the security or runtime compatibility of the released binaries. See the
[review inventory](#review-inventory) for every repository and version.

## Start with these decisions

1. Choose a component toolchain: existing extensions demonstrate JavaScript, Rust,
   and C. Browser JavaScript and server-side WASM are separate programs.
2. Map each operation to an existing host method and the permission it requires.
   Identify whether it runs for a logged-in user, a public visitor, a payment
   event, or a scheduled job. These contexts have different capabilities.
3. Design ownership and public responses before defining tables. Shared jobs do
   not provide shared storage. Public owner-context routes need their own action
   authorization.
4. Choose explicit Vue render functions or templates compiled during the build.
   Runtime template compilation violates the iframe's CSP.
5. Budget storage calls, HTTP calls, response sizes, and execution time. Work that
   requires raw SQL, an arbitrary server process, or a missing host API
   needs a different extension design or a core change explicitly approved under
   the [rule above](#core-changes-require-explicit-user-approval).

## Runtime and languages

LNbits runs a **WebAssembly component** in Wasmtime on the server. A bare WASM
module, Python extension directory, or browser WASM bundle is not interchangeable
with that component. Imports must match the host's WIT interfaces and records;
exports accept a JSON string and return a JSON string.

| Guest language | Observed build approach                                                  | Examples                                          |
| -------------- | ------------------------------------------------------------------------ | ------------------------------------------------- |
| JavaScript     | Bundle guest source, then use `@bytecodealliance/jco` to componentize it | Tips, games, SupportChat, InventoryStats, PopMenu |
| Rust           | `cargo-component`, WIT bindings, compiled component                      | BigPayment, Forms, GiftCards, ZapGoals            |
| C              | WASI SDK, `wit-bindgen` C bindings, then `jco embed` / `jco new`         | PaySplit                                          |

Other languages are possible if they produce a compatible component. The table
records build approaches present in the reviewed source, not a required language.
JavaScript guests do not receive Node.js or browser APIs such as `process`, DOM,
or unrestricted `fetch` merely because the source language is JavaScript.

Each invocation gets a fresh instance and store. Compiled components are cached;
guest globals are not persistent application state or reliable locks. The host
links WASI, but supplies no preopened application directories or inherited
environment through its empty WASI configuration. Use host storage, HTTP, wallet,
event, and scheduler APIs instead of assuming filesystem, socket, or background
process access. Rebuild the component after changing guest source.

LNbits compiles each uncached component in a separate process. Set
`LNBITS_WASM_COMPILER_MEMORY_LIMIT_MB` or use **Wasm Limit Config** in the
Admin UI to change the global limit of 600 MB (600,000,000 bytes). LNbits
samples the worker's resident memory and stops it when a sample exceeds the
limit. Short spikes can exceed the limit between samples. After a failed
compile, raise the limit and retry the installation or activation.

Sources: [component lifecycle](../lnbits/core/wasm_ext/wasm/component.py),
[invocation](../lnbits/core/wasm_ext/wasm/invoke.py),
[host imports](../lnbits/core/wasm_ext/wasm/host.py).

## Files and interface contracts

A typical package contains:

```text
config.json                    Identity, module, exports, routes, permissions
wasm/<extension>.wasm          Built component referenced by config.json
wasm/lnbits-extension.wit      WIT contract, if configured
storage/schema.json           Table and field definitions, if storage is used
storage/migrations/0001_*.json Declarative schema operations
ui/*.html                     Configured iframe entrypoints
static/*.js, static/*.css      Browser application and other allowed assets
dev/ or wasm/src/             Source/build tooling; layout varies by toolchain
```

`config.json` needs a matching `id`, name, description, version,
`extension_type: "wasm"`, and `wasm.module`. Declare exports with visibility
`authenticated`, `public`, or `event`. HTTP routes cannot expose event exports.
The currently supported payment event configuration is `events.onInvoicePaid`.
Scheduler handlers also use event exports, with separate scheduler policies.

Exports can set `"sync": true` to run one at a time for each owner. The default is
`false`. See [storage and concurrency](#storage-and-concurrency) for the lock scope.

When first creating a WASM extension, set `config.json`'s `min_lnbits_version`
to the current LNbits version from `[project].version` in
[`pyproject.toml`](../pyproject.toml). Read that value at creation time and preserve
any prerelease suffix. Do not copy an older minimum version from a template or
another extension.

Host method IDs such as `utils.currencies.rate` are different from their WIT
import names. Imports live in interfaces such as `lnbits:extension/host`,
`lnbits:extension/utils-currencies`, and `lnbits:extension/scheduler`. Match names,
record fields, optional values, and numeric types exactly. JavaScript bindings
for WIT 64-bit integers use `BigInt`; normalize values before JSON serialization
and only convert to `Number` when precision is safe.

The authoritative method list and request/response schemas come from
[`list_extension_api_methods()` / `extension_api_contract()`](../lnbits/core/wasm_ext/api/registry.py)
and the [host models](../lnbits/core/wasm_ext/api/models.py). The
[TypeScript SDK generator](../tools/codegen/extension_sdk_typescript.py) derives
types and wrappers from those methods. It does not replace building a matching
WIT component. Repository-specific `lnbits-sdk.js` wrappers can differ; verify
their behavior rather than treating one copied SDK as the host specification.

With `wallet.create_and_spend`, `wallet.createWallet({name: "Orders"})` creates
a Lightning wallet for the user in an authenticated request, user schedule, or
user-owned outbound WebSocket callback. Core adds the wallet to the extension's
background spending grants and returns its `walletId`. The grant allows any
Lightning invoice up to the server's per-payment limit at creation. The user can
edit or revoke it. Invoicing and payments use the usual permissions listed below.

`wallet.get_lightning_address` takes `wallet_id` and returns
`{"lightning_address": "name@domain"}`. If core Lightning addresses are enabled,
the standard wallet lookup generates and saves a missing address for a Lightning
wallet. The field is `null` when the wallet has no active core Lightning address
or the instance's `LNBITS_BASEURL` supplies no public domain.
The lookup uses the same `wallet.create_invoice` permission and wallet ownership
check as invoice creation in authenticated requests, user-owned WebSocket
callbacks, and user schedules. A missing wallet or another user's wallet raises
`Not your wallet.` The SDK call is `wallet.getLightningAddress({walletId})`
and returns `lightningAddress`. The WIT import is `get-lightning-address` on
`lnbits:extension/host`, with a `wallet-id: string` request field and a
`lightning-address: option<string>` response field.

`wallet.refresh_payment` (SDK: `wallet.refreshPayment`) explicitly refreshes a
payment using `wallet_id` and `checking_id` (`walletId` and `checkingId` in the SDK).
It requires `wallet.payments.refresh` and an authenticated user who owns the
requested wallet, including a shared wallet with permission to view payments.
The lookup also accepts a payment hash in `checking_id`. Pending payments are
reconciled with the funding source, or marked failed if an incoming invoice has
expired. Changes are persisted and can trigger settlement processing and
notifications. Completed payments return their stored status without refreshing.
The response contains identifiers, status, amount, fee, and pending/success flags.

### Product images in LNbits Assets

Declare `{"id":"assets"}` in the manifest permissions. This single Medium-risk
grant includes publishing and deletion. An administrator reviews the grant at
installation and can revoke it under **Extension Permissions**. It applies to
each account separately. Only an authenticated **user** route can manage images
or read private bytes. Core supplies the account and extension IDs. Neither is
an input to the API. Admin privileges give the extension no additional access.

The [host methods](#image-assets) and the browser bridge use the same core
Assets table, validator and thumbnail generator. Existing and core uploads
have a null `ext_id`. An extension can only list or manage rows matching both
the current user and its own ID. Even a public image's metadata is restricted.
Any extension granted `assets` can read a public original or thumbnail by known
ID, including images from core and other accounts. Publishing also makes the
image accessible through the normal public Assets URL. Only publish images
intended for everyone, including any embedded photo metadata.

Account → Assets shows the creating extension ID and lets the user manage
these images independently. Disabling, revoking or uninstalling leaves the
images and their visibility intact. Uninstall removes the grant. **Review the
source before approving a reinstall.** A fresh approval for the same ID allows
the replacement to manage previously saved images for that account. The ID
identifies the namespace, not a publisher. Old page sessions do not transfer.

- `lnbits_max_assets_per_user` counts all core and extension images together.
  The normal unlimited-user exemptions apply. Core checks quota before image
  processing and checks again under the database lock just before insertion.
  Deleting a product record does not delete its image.
- `lnbits_max_asset_size_mb`, `lnbits_assets_allowed_mime_types`, content
  verification and `lnbits_asset_thumbnail_*` settings apply unchanged. Use
  a matching image MIME type, for example `image/png`. A successful upload can
  have no thumbnail. In that case the thumbnail response has zero bytes.
  The response identifies PNG and JPEG thumbnails from their stored bytes,
  even after a format change. Missing or unknown formats use
  `application/octet-stream`.
- Native calls consume host and storage calls and are unavailable inside
  storage transactions. Guest uploads and returned images also respect the
  configured WASM request and response byte limits. The host checks the size
  of an upload, update or delete reply before changing the database. Stopping
  an invocation or reaching its deadline prevents pending writes. An image
  already being processed can finish decoding. Cancellation cannot undo
  committed writes. Use the bridge for local files up to the core limit,
  including files larger than the invocation limit.

#### WIT and Rust

Import the optional `lnbits:extension/assets` interface in the component world.
Existing components need no rebuild. WIT escapes the keyword `list` as `%list`.
The SDK uses camelCase names such as `assets.getThumbnail` and `Uint8Array` for
bytes. IDs are the 32 lowercase hex characters returned by core. Use a page
size of 1–100 and a zero-based offset. Names are 1–255 characters.

```wit
package lnbits:extension;

interface assets {
    record query { limit: u32, offset: u32 }
    record lookup { id: string }
    record metadata {
        id: string, name: string, mime-type: string, size-bytes: u32, is-public: bool
    }
    record page { items: list<metadata>, total: u32 }
    record content { mime-type: string, data: list<u8> }
    record image {
        name: string, mime-type: string, data: list<u8>, is-public: option<bool>
    }
    record change { id: string, name: option<string>, is-public: option<bool> }
    record deleted { ok: bool }

    %list: func(request: query) -> page;
    get: func(request: lookup) -> metadata;
    get-data: func(request: lookup) -> content;
    get-thumbnail: func(request: lookup) -> content;
    upload: func(request: image) -> metadata;
    update: func(request: change) -> metadata;
    delete: func(request: lookup) -> deleted;
}

world inventory { import assets; }
```

For example, an inventory guest can save just the returned ID in the item's
`image_id` field. Fetch the thumbnail when displaying the product. Set
`is_public: Some(true)` only when explicitly publishing to a storefront.

```rust
use bindings::lnbits::extension::assets;

fn upload_product_png(bytes: Vec<u8>) -> String {
    assets::upload(&assets::Image {
        name: "product.png".into(),
        mime_type: "image/png".into(),
        data: bytes,
        is_public: None,
    }).id
}

fn thumbnail(image_id: &str) -> assets::Content {
    assets::get_thumbnail(&assets::Lookup { id: image_id.into() })
}
```

#### Browser gallery

Use the [parent bridge](#parent-bridge) on a user page. Here `request(action,
fields)` sends `{type: 'lnbits-extension:request', id, action, ...fields}` on
the connected port, resolves with the matching response's `data` and rejects
on `ok: false`. Use structured cloning, not JSON serialization, for the port.
The message's `id` correlates replies. Use `assetId` for an image.

```js
// External extension script. The page has a file input, canvas and error label.
const picker = document.querySelector('input[type=file]')
picker.accept = 'image/*'
picker.onchange = async () => {
  const file = picker.files[0]
  if (!file) return
  try {
    const {id} = await request('assets.upload', {file})
    // Save the ID through the inventory extension's own authenticated API.
    await saveProduct({...product, image_id: id})
    const blob = await request('assets.get_thumbnail', {assetId: id})
    if (!blob.size) return
    const bitmap = await createImageBitmap(blob)
    const canvas = document.querySelector('canvas')
    canvas.width = bitmap.width
    canvas.height = bitmap.height
    canvas.getContext('2d').drawImage(bitmap, 0, 0)
    bitmap.close()
  } catch (error) {
    document.querySelector('#error').textContent = error.message
  }
}
```

| Bridge action                             | Message fields                                     | Result                                      |
| ----------------------------------------- | -------------------------------------------------- | ------------------------------------------- |
| `assets.upload`                           | `file` (File or Blob), optional `name`, `isPublic` | Metadata, private by default                |
| `assets.list`                             | Optional `limit` (20), `offset` (0)                | `{items, total}` in ID order, metadata only |
| `assets.get`                              | `assetId`                                          | Metadata                                    |
| `assets.get_data`, `assets.get_thumbnail` | `assetId`                                          | Blob with media type                        |
| `assets.update`                           | `assetId`, optional `name`, `isPublic`             | Updated metadata                            |
| `assets.delete`                           | `assetId`                                          | `{ok: true}`                                |

Bridge metadata contains `id`, `name`, `mime_type`, `size_bytes` and `is_public`.
For a public product page use the same Blob calls with a published ID. Canvas
works under the iframe CSP without a network connection or blob URL. Core
binds the parent to the frame's registration and account for one hour.
Reload the wrapper when the session expires or the extension is replaced.

The bridge accepts JSON objects up to 4096 bytes for management actions.
Malformed JSON, non-object payloads and invalid fields return HTTP 400.
Larger JSON bodies return HTTP 413. File uploads use the core image size limit.

Invalid files, quota failures, revoked grants and missing images can trap a
guest call. Bridge requests instead report an error. Show a placeholder for a
missing image. Private and missing IDs outside the caller's scope look alike.
Upload and storage are separate operations. If saving the product fails, check
the product before retrying or deleting an unused upload.

### Local Nostr operations

Every WASM extension can import `lnbits:extension/nostr`, including in a public
invocation with an empty permissions list. The extension manages its own keys.
The functions below compute locally. [Publishing signed events](#publishing-signed-events)
uses a separate permission on the same interface.

The table uses generated SDK names and record fields. For WIT, use kebab case
(`sign-event`, `event-json`, `private-key`). Keys are returned in hex. Private
key inputs accept hex or `nsec`, and public key inputs accept hex or `npub`.
`eventJson` is a string containing a Nostr wire-format event.

| SDK method                 | Input fields                                             | Output fields                                             |
| -------------------------- | -------------------------------------------------------- | --------------------------------------------------------- |
| `nostr.generateKeypair`    | None                                                     | `privateKey`, `publicKey`                                 |
| `nostr.getPublicKey`       | `privateKey`                                             | `publicKey`                                               |
| `nostr.normalizePublicKey` | `publicKey`                                              | `publicKey`                                               |
| `nostr.signEvent`          | `privateKey`, `eventJson`                                | `eventJson`                                               |
| `nostr.verifyEvent`        | `eventJson`                                              | `valid`                                                   |
| `nostr.eventId`            | `eventJson` including `pubkey`                           | `eventId`                                                 |
| `nostr.giftWrap`           | `privateKey`, `recipient`, unsigned `eventJson`          | `eventJson`                                               |
| `nostr.unwrapGift`         | Recipient's `privateKey`, wrapped `eventJson`            | Authenticated `sender`, unsigned inner `eventJson`        |
| `nostr.nip44Encrypt`       | `privateKey`, peer's `publicKey`, `plaintext`            | `ciphertext`                                              |
| `nostr.nip44Decrypt`       | `privateKey`, peer's `publicKey`, `ciphertext`           | `plaintext`                                               |
| `nostr.nip04Encrypt`       | `privateKey`, peer's `publicKey`, `plaintext`            | Legacy `ciphertext`                                       |
| `nostr.nip04Decrypt`       | `privateKey`, peer's `publicKey`, legacy `ciphertext`    | `plaintext`                                               |
| `nostr.buildAuthEvent`     | `relay`, `challenge`                                     | Unsigned NIP-42 `eventJson` for `signEvent`               |
| `nostr.decodeNip19`        | `encoded` (accepts a `nostr:` URI)                       | `prefix`, `value`, `relays`, optional `author` and `kind` |
| `nostr.encodeNip19`        | `prefix`, `value`, optional relay hints, author and kind | `encoded`                                                 |

NIP-19 supports `npub`, `nsec`, `note`, `nprofile`, `nevent`, and `naddr`.
For `naddr`, pass the group's `d` tag as `value` along with its `author` and
`kind`. The WIT record uses `option<list<string>>` for `relays`, `option<string>`
for `author`, and `option<u32>` for `kind`. Decoding returns an empty list when
the identifier carries no relay hints.

`verifyEvent` returns `valid: false` for a malformed event, mismatched ID, or
invalid signature. `unwrapGift` rejects invalid envelopes and implements standard
NIP-59 seals with empty tags. Extensions that need to read a custom seal tag
can use `nip44Decrypt` and `verifyEvent` directly.

### Publishing signed events

Request `{"id": "nostr.publish"}` in the manifest's `permissions` array.
An administrator reviews this Medium-risk permission at installation. It lets
an ordinary extension send signed data to any public WSS relay. No relay list,
admin-only designation, WebSocket handler or WebSocket permission is required.
Treat the event as public. A signature authenticates the event's author but
does not establish that the caller owns the signing key.

Pass the signed wire-format JSON string to the generated SDK. Keep keys out
of the request. LNbits verifies the ID and signature with the Nostr SDK before
opening any connections. All valid event kinds are supported.

```ts
const {eventId, results} = await sdk.nostr.publishEvent({
  eventJson: JSON.stringify(signedEvent),
  relays: ['wss://relay.damus.io', 'wss://nos.lol']
})
```

An example response with one acknowledgement and one uncertain outcome follows.

```json
{
  "eventId": "<event ID>",
  "results": [
    {"relay": "wss://relay.damus.io", "status": "accepted"},
    {"relay": "wss://nos.lol", "status": "timeout"}
  ]
}
```

Add these records and function to the guest's `lnbits:extension/nostr` interface.

```wit
interface nostr {
    record publish-request { event-json: string, relays: list<string> }
    record relay-result { relay: string, status: string }
    record publish-response { event-id: string, results: list<relay-result> }
    publish-event: func(request: publish-request) -> publish-response;
}
```

The [publisher](../lnbits/core/wasm_ext/client/nostr.py) sends one
[NIP-01](https://github.com/nostr-protocol/nips/blob/master/01.md) `EVENT`
per unique relay and closes each connection. A matching `OK` with a boolean
decision yields `accepted` or `rejected`. A deadline yields `timeout`.
Connection failures, unsafe DNS results and invalid acknowledgements yield
`error`. Results follow input order and omit relay messages. A timeout does
not tell you whether the relay stored the event. The host never retries,
subscribes, responds to authentication challenges or exposes a socket.

- Use an authenticated user route, an invoice-paid event, a user schedule or
  an extension schedule. Public routes (including `ownerContext`), admin routes
  and WebSocket callbacks or handshakes cannot publish. Finish any storage
  transaction first.
- Limit the event to 64 KiB of UTF-8 and supply 1–10 unique public `wss://`
  URLs. Each URL may contain up to 2,048 characters. The host accepts up to
  128 entries before deduplication. Malformed URLs, credentials, fragments,
  local hosts and private IP literals invalidate the request. The
  [safe transport](../lnbits/utils/safe_http.py) checks all resolved addresses,
  pins the connection to a validated IP, verifies TLS and blocks redirects.
- A five-second deadline covers all relays, including queueing and DNS.
  An earlier invocation deadline shortens the wait. Up to four connections
  run per call and 16 per LNbits process.
- Each rolling minute permits 60 publication calls per extension and 12 per
  user across extensions, including failed relay attempts. User schedules and
  invoice-paid events count against the same user's limit. Extension-wide jobs
  count only against the extension. These counters are local to the process.
  Invalid requests, missing grants and exhausted limits fail before publication.

### Core onchain checkouts

`wallet.list_user_wallets` also returns `wallet_type`, `onchain_network` and
`receiving_ready` for each wallet. Onchain readiness requires core server setup
and key backup, a configured wallet and network, and the wallet backup for hot
wallets. Other wallet types use their existing receive permission. The summary
contains no keys, descriptors, seeds or explorer configuration.

The optional request field `wallet_type` filters by `lightning`,
`lightning-shared`, `onchain` or `fiat`. Omitting it or passing `null` lists all
wallet types owned by the authenticated user. Unknown types are rejected.
The SDK accepts `wallet.listUserWallets({walletType: 'onchain'})` and still
accepts `wallet.listUserWallets()`.

The existing `lnbits:extension/host` wallet-list import remains compatible with
components declaring only `id`, `name` and `currency`: Wasmtime lowers records
using the importing component's declared fields. New components can add
`wallet-type: string`, `onchain-network: option<string>` and
`receiving-ready: bool` to their wallet record. Both shapes are exercised by
component tests. No existing field or import is renamed.
Existing no-argument imports still work. To use the filter, declare a request
record with `wallet-type: option<string>` and pass it to `list-user-wallets`.

The new `lnbits:extension/onchain` interface provides:

| Method / SDK method                                               | Permission                       | Request                                                            | Response                                                         |
| ----------------------------------------------------------------- | -------------------------------- | ------------------------------------------------------------------ | ---------------------------------------------------------------- |
| `onchain.reserve_address` / `onchain.reserveAddress`              | `onchain.receive`                | `wallet_id`, `source_id`, `checkout_id`                            | `address`, `network`, `status_token`                             |
| `onchain.reserve_address_public` / `onchain.reserveAddressPublic` | `onchain.reserve_address_public` | `table`, `source_id`, `checkout_id`                                | `address`, `network`, `status_token`                             |
| `onchain.payment_status` / `onchain.paymentStatus`                | `onchain.payments.read`          | `wallet_id`, `source_id`, `checkout_id`, `address`, `status_token` | `received_sat`, `confirmed_sat`, `unconfirmed_sat`, `checked_at` |

WIT function names are `reserve-address`, `reserve-address-public` and
`payment-status`. Record field names
use kebab case; all request fields are strings except `status-token`, which is
`option<string>`; a nonempty token is required for every status read. Reservation
response fields are strings. Status response fields
are `u64` (JavaScript WIT bindings use `BigInt`); `checked-at` is Unix seconds.
The generated TypeScript SDK uses camel case names and declares all four status
fields as `bigint`. It returns the host values unchanged; use bigint arithmetic
such as `confirmedSat + unconfirmedSat` or `receivedSat + 1n`.

`onchain.reserve_address` requires an authenticated wallet owner. The owner
supplies extension-local source and checkout identifiers, thereby approving that
exact checkout. Allocation uses the existing core database compare-and-swap and address
records. The returned token contains the address record ID and a purpose-specific
HMAC binding the extension, owner, wallet, source, checkout, network and address.
The MAC uses the existing server authentication secret; no keys or private wallet
configuration appear in the token. No new tables, migrations or CRUD operations
are needed. Address notes remain ordinary editable labels.

`onchain.reserve_address_public` uses a saved checkout in an approved extension
table. It requires a separate permission with policies such as:

```json
{
  "id": "onchain.reserve_address_public",
  "policies": [
    {
      "table": "checkouts",
      "wallet_field": "wallet_id",
      "source_id_field": "terminal_id"
    }
  ]
}
```

The request selects an approved table and checkout ID. Core reads the wallet and
source from that row, checks that the requested source matches, and verifies
that the row's core-managed owner owns the ready wallet. The public request
cannot supply a wallet or owner. Any invocation owner context must also match.
Core checks the saved binding again before returning the address and status
token. Existing host imports and response types stay unchanged.
Checkout IDs must be unique per wallet and source across these tables; the
existing status token does not include the table name.

PoS must validate the shared terminal link and check that the checkout belongs
to that terminal before calling this method. Its saved wallet and source fields
must come from trusted settings, not public input. The table permission and
`ownerContext` alone do not authenticate a terminal.

The extension must persist the reservation response and handle retries. Every
reservation call requests a fresh address, even for the same checkout ID; core
does not deduplicate extension checkouts. Core address allocation remains scoped
to each wallet, including when a descriptor is imported into multiple wallets.
PoS must prevent concurrent reservations for one checkout and save the receipt
before returning it to the terminal. Retries reuse the saved receipt. After an
uncertain allocation or save failure, stop and reconcile rather than allocate
again. Process-local serialization does not protect against multiple workers;
this host method does not add an atomic checkout claim or storage writes.

Both owners and public terminals need the `status_token` issued with the
reservation, and every identifier must match its binding. The host verifies the
token against current core wallet and address records on every read. Treat the
token as a bearer secret: give it only to the terminal approved
for that checkout. It grants no wallet listing, other-checkout reads, address
reservation, signing or spending. Public `ownerContext` alone grants no access;
when present it must also match the bound owner. Public reservation uses the
separate saved-checkout permission described above.

Status sums transaction outputs to the reserved address, including outputs
already spent, and excludes other addresses and outgoing amounts. Confirmed means
the core snapshot reports the transaction included in a block; unconfirmed means
it does not. Totals may decrease after replacement or a reorganization. Reads
use the existing core scanner, which normally runs every minute, and return only
totals plus the address snapshot timestamp. Missing data, snapshots older than
the core `SCAN_MAX_AGE` (120 seconds), failed or active scans, malformed data and
changed wallet bindings fail closed. Retry after core synchronization completes.
These methods do not accept explorer URLs or credentials and do not start scans.

Deleting an address, reconfiguring a wallet, rotating its admin key or rotating
the server authentication secret invalidates its token. Deleted or unconfigured
wallets remain inaccessible. Checkout storage, cart logic, expiry, partial-payment
decisions and zero-confirmation acceptance remain the extension's responsibility.
This interface uses only core onchain wallets and has no Watchonly dependency.

Unknown config fields are currently ignored. In particular, copying a
`wasm.resource_limits` or `wasm.host_api` field does not configure the runtime.
Unknown requested permission IDs are rejected. See the
[config models](../lnbits/core/wasm_ext/wasm/config.py) and
[permission registry](../lnbits/core/wasm_ext/api/registry.py).

### Routes and JSON

API routes are mounted at `/api/v1/ext/<id><configured-path>`. UI routes are
mounted under `/ext`, and assets under `/ext-assets/<id>/`. UI entrypoints are
served through the core wrapper with a short-lived frame token; static HTML is
not an alternate entrypoint.

API payloads merge mapped path parameters, then query parameters, then JSON body
fields; later values override earlier ones. Query values are strings. POST, PUT,
and PATCH accept a JSON object. Configure `path_params` explicitly when names
matter, and validate the merged payload inside the guest. Do not assume that an
identifier came exclusively from the path.

Guests receive structured JSON. Webhooks that require raw bytes, uploaded files,
or signature headers need additional host support.

Routes return the export result as JSON with HTTP 200 by default. To control the
HTTP response, set `"response_mode": "http"` on the API route and return an object
such as `{"status":202,"headers":{"Retry-After":"30"},"body":{"state":"queued"}}`.
Use a status from 200 to 599. Headers and body are optional. Omit the body for
204, 205 and 304. Supported media types are `application/json` (default),
`application/*+json`, and `text/plain` for strings. See the
[supported response headers](../lnbits/core/wasm_ext/routes/response.py).

Sources: [API routing](../lnbits/core/wasm_ext/routes/api.py),
[UI routing](../lnbits/core/wasm_ext/routes/ui.py),
[OpenAPI metadata](../lnbits/core/wasm_ext/routes/open_api.py).

### Lightning addresses

Mark one public GET route ending in `/{username}`. No other GET route may
match the same addresses. For example, `GET /well-known/status` would
conflict with `/well-known/{username}` for the username `status`.
Declare both exports in this example as public in `wasm.exports`.

```json
{
  "api_routes": [
    {
      "method": "GET",
      "path": "/well-known/{username}",
      "export": "address",
      "auth": "public",
      "lightning_address_handler": true
    },
    {
      "method": "GET",
      "path": "/invoice/{username}",
      "export": "invoice",
      "auth": "public",
      "openapi": "invoice.json"
    }
  ]
}
```

In **Admin Settings → Payments → Lightning Addresses**, select the active
extension under **Lightning Address Extension** and save. This applies to the
next request. Only select a trusted extension, since it can redirect incoming
payments for the whole domain, including built-in addresses in extension-first mode.

If no extension is selected, an administrator can also opt in when installing a
new WASM extension. The checkbox starts unchecked. A new Python extension can
be selected automatically if it is the only active Python handler. When upgrading
LNbits from a version without this setting, LNbits preserves a sole active Python
handler. If several Python handlers are active, select one in Admin Settings.

Only one extension handles Lightning addresses for the instance. Its header
filters still apply. Clearing the selection disables extension routing, even
after a restart. Updating, disabling or removing an extension never transfers
its addresses to another extension. If no extension is selected or the selected
one is unavailable, Core can still answer unless the mode is extension only.

For `alice@example.com`, the existing resolver dispatches
`/.well-known/lnurlp/alice` to `/api/v1/ext/<id>/well-known/alice` and keeps its
configured fallback behavior. Return a standard LUD-06 pay request with a callback,
millisatoshi limits and a metadata string containing `text/plain` and the LUD-16
`text/identifier`. The invoice must commit to the exact metadata string.

For a local callback, use the configured LNbits base URL and include
`{"x-lnbits-local-lnurl":true}` in the callback's `invoice.json` operation.
This opts the route into existing same-instance dispatch. External callbacks
use the normal LNURL destination checks. Invoice creation still needs its own
permission.

### Downloadable files

Use an HTTP route to export a backup, a QR image or a receipt. Request
`ext.download` in the manifest and have an administrator grant it. It applies
only to HTTP responses. The extension still needs the usual permissions to
read the data. No WIT import or SDK change is needed.

```json
{
  "permissions": [{"id": "ext.download"}],
  "api_routes": [
    {
      "method": "GET",
      "path": "/links",
      "export": "links",
      "auth": "user",
      "response_mode": "http"
    }
  ]
}
```

Return a JSON object with exactly these fields. The body is a string even
for a JSON file. For an error, omit `download` and use an ordinary HTTP
response, for example `{"status":404,"body":{"detail":"Receipt unavailable"}}`.

```json
{
  "status": 200,
  "download": {
    "filename": "withdraw-links.csv",
    "content_type": "text/csv",
    "encoding": "utf-8"
  },
  "body": "LNURL\r\nLNURL1EXAMPLE"
}
```

| Content type       | Suffix          | Encoding     | Body                               |
| ------------------ | --------------- | ------------ | ---------------------------------- |
| `text/plain`       | `.txt`          | `utf-8`      | Plain text                         |
| `application/json` | `.json`         | `utf-8`      | Serialized JSON                    |
| `text/csv`         | `.csv`          | `utf-8`      | Comma-separated table              |
| `image/png`        | `.png`          | `base64`     | PNG                                |
| `image/jpeg`       | `.jpg`, `.jpeg` | `base64`     | JPEG                               |
| `image/webp`       | `.webp`         | `base64`     | WebP                               |
| `application/pdf`  | `.pdf`          | `png-base64` | A PNG page rendered to PDF by core |

LNbits sends the file bytes with `Content-Disposition: attachment`, a quoted
filename, `X-Content-Type-Options: nosniff`, the file length and
`Cache-Control: private, no-store`. Omit `headers` entirely. In an OpenAPI
operation fragment, describe the **file** under `responses.200.content` using
its MIME type and a binary string schema. The JSON envelope stays inside core.

- Use a base name of 1–100 ASCII letters, digits, underscores or hyphens,
  beginning with a letter or digit. Append one lowercase suffix. Paths,
  extra dots, device names such as `CON`, control characters and MIME parameters
  are rejected.
- Files must be nonempty and at most **512 KiB (524,288 bytes)**. The entire
  guest result, including JSON escaping and base64, must fit the configured
  invocation response limit (default 1 MiB). A smaller response limit also caps
  the final file. Use standard padded base64 without whitespace or a data URL.
  Both the source image and generated PDF must fit. The guest returns the
  whole file in one response.
- Text and CSV reject binary controls, byte order marks and markup. JSON must
  parse as JSON, including rejection of `NaN` and `Infinity`. Treat downloaded
  text as data. Never execute it or insert it as HTML.
- Use up to 50 CSV columns, one header and up to 10,000 rows of equal width.
  Individual fields can use the full file byte budget, including any quotes
  and separators. Quote fields containing commas and double embedded quotes.
  For example, `"Order, @bob"` is one safe field. Core rejects formula prefixes
  (`=`, `+`, `-`, `@` and their full-width forms) at cell starts, including
  after whitespace or quotes. Prefix risky values with an apostrophe to export
  them as text. Separator directives, leading tabs and leading line breaks are
  rejected. Core also rejects formula prefixes following semicolons, tabs
  or line breaks inside a field because some spreadsheet import settings
  treat these as cell boundaries. Use JSON for ambiguous values.
- Supply a single, fully decodable image up to 2048 × 2048 pixels. Avoid
  embedded thumbnails, animation and compressed PNG metadata. Accepted image
  bytes stay intact, so remove private metadata before exporting. For a PDF,
  render the page as a PNG. Core flattens it onto white and creates a single
  raster page at 144 dpi. Raw PDFs, actions, links and embedded files cannot be
  supplied to the PDF writer. Text on the page is not selectable.
- A missing grant returns HTTP 403. Invalid download output returns HTTP 500
  without guest content. Existing authentication, request and runtime errors
  still apply, including HTTP 400 for an oversized guest result. Routes in
  default JSON mode return the whole object as JSON.

#### Rust exports

These helpers return the export's JSON string. The image examples take already
encoded PNG bytes and use the Rust `base64` crate's standard encoder.

```rust
use base64::{engine::general_purpose::STANDARD, Engine};
use serde_json::{json, Value};

fn attachment(name: &str, mime: &str, encoding: &str, body: &str) -> String {
    json!({
        "status": 200,
        "download": {"filename": name, "content_type": mime, "encoding": encoding},
        "body": body
    }).to_string()
}

fn links() -> String {
    attachment("withdraw-links.csv", "text/csv", "utf-8", "LNURL\r\nLNURL1EXAMPLE")
}

fn backup(records: &Value) -> String {
    attachment("backup.json", "application/json", "utf-8", &records.to_string())
}

fn qr(png: &[u8]) -> String {
    attachment("qr.png", "image/png", "base64", &STANDARD.encode(png))
}

fn receipt(page_png: &[u8]) -> String {
    attachment("receipt.pdf", "application/pdf", "png-base64", &STANDARD.encode(page_png))
}
```

#### Browser links and sandbox downloads

Outside the sandbox, a browser can open a GET URL such as
`/api/v1/ext/demo/links` directly. A user route requires an authorized session
cookie. API clients can instead send their bearer token in the Authorization
header. Keep credentials, wallet keys and private receipt identifiers out of
URLs, filenames and logs. Use `auth: "public"` with a public export only for
data intended for the caller. A public URL needs no login. A resolved
`ownerContext` does not prove a visitor's identity. Check entitlement in the
guest before returning private data.

Inside the sandbox, send an ordinary `api` request on the connected port from
a click handler. Use the same path for a public route on a public page.

```js
button.addEventListener('click', () => {
  port.postMessage({
    type: 'lnbits-extension:request',
    id: 'download-links',
    action: 'api',
    method: 'GET',
    path: '/api/v1/ext/demo/links'
  })
})
```

The parent fetches the registered route, then asks the user to confirm the
filename. It reads the response incrementally and enforces 512 KiB on the
decoded bytes, even if a proxy compresses the response or omits
`Content-Length`. Empty files, stream errors and incomplete uncompressed
responses with a known length fail. Keep download handlers read-only because
the request has already run when the user cancels. The bridge returns
`data: {ok: true}` when the browser
download starts or `data: {cancelled: true}` on cancellation. It never gives
file bytes or a blob URL to the iframe. A failed request returns `ok: false`.
Direct links outside the bridge follow the browser's own download behavior.

## Browser UI: build for the actual sandbox

The LNbits header is visible by default. For a public display such as a
task board, the extension can set `hide_header` on an individual `ui_routes`
entry in `config.json`. This gives the page the full viewport height.

```json
{
  "path": "/taskboard/{board_id}",
  "entrypoint": "ui/public.html",
  "auth": "public",
  "hide_header": true
}
```

Only public routes can set `hide_header` to `true`. LNbits rejects that option
on user and admin routes. Query parameters cannot override the manifest.

For a live camera background, request `{"id": "ui.camera.preview"}` in
`permissions` and set `"camera_preview": true` on each relevant UI route.
Leave the overlay background transparent so the video is visible. After the
admin grants the permission, LNbits shows **Start camera** once the frame
loads and connects to the parent bridge. These events can occur in either
order. The viewer must click the button each time and allow camera access
in the browser. Use HTTPS or localhost.

Pages that already send `lnbits-extension:connect` need no extra script.
For a static overlay without a bridge client, include this handshake helper
in the entrypoint, replacing `demo` with the extension ID.

```html
<script defer src="/ext-assets/demo/_lnbits/camera-preview.js"></script>
```

Frame URLs are single-use. After a frame reload, reopen the LNbits page to
obtain a fresh URL and start a new preview.

LNbits displays the video locally behind the iframe. The extension cannot
start the camera, read frames or receive a stream. The preview requests no
audio and stops on **Stop camera**, page exit, frame reload or a fullscreen
change. QR scanning uses a separate permission.

The iframe has `sandbox allow-scripts allow-pointer-lock`, without
`allow-same-origin`, `allow-forms`, or `allow-popups`. Its CSP permits scripts and
styles only from the extension asset prefix, forbids inline scripts and
`unsafe-eval`, and sets `connect-src 'none'` and `form-action 'none'`.

Consequences for implementation:

- **Vue templates must not compile in the browser.** Use `render()` / `Vue.h()`,
  as the JavaScript examples do, or compile templates into JavaScript at build
  time, as Forms, GiftCards, and ZapGoals do. Mounting Vue over template markup,
  using a `template` string, or calling `new Function` can cause `EvalError`.
- Load JavaScript and CSS as external extension assets. Inline handlers, inline
  style attributes, runtime-injected style blocks, and CDN dependencies are not
  supported by this policy. Test libraries that manipulate styles under the real
  CSP; a permissive development page is insufficient.
- Use explicit button click handlers and bridge API calls for save actions.
  Use `type="button"` where appropriate. Do not depend on native form submission,
  including a submit button inside a Quasar form.
- Direct `fetch`, XHR, browser WebSockets, workers, nested frames, and popup flows
  are unavailable. Use the parent bridge for its supported operations.
- The opaque iframe does not share the parent's DOM, cookies, or normal origin
  storage. Use the session-storage bridge for transient UI state and host storage
  for durable state. Do not assume browser wallet or Nostr providers are injected.

Allowed static file suffixes are `.css`, `.gif`, `.ico`, `.jpeg`, `.jpg`, `.js`,
`.ogg`, `.png`, `.webp`, `.woff`, and `.woff2`. **SVG files, JSON files, HTML files,
and WASM binaries are not served by the static asset route.** Use supported image
formats, canvas, or bundled JavaScript data as appropriate. This restriction on
SVG files is separate from generating DOM elements in JavaScript.

Core exposes a small asset proxy at `/ext-assets/<id>/_lnbits/`: Vue, Quasar,
QR-code JavaScript, bundled/Quasar CSS, and Material Icons CSS/font. Use its
allowlist rather than referencing arbitrary `/static/` paths.

### Install a public page as a web app

Set `web_manifest` on a public UI route to the configured path of a public
GET API route in the same extension. For example, each board can supply its
own name and icon.

```json
{
  "ui_routes": [
    {
      "path": "/taskboard/{board_id}",
      "entrypoint": "ui/public.html",
      "auth": "public",
      "web_manifest": "/manifest/{board_id}"
    }
  ],
  "api_routes": [
    {
      "method": "GET",
      "path": "/manifest/{board_id}",
      "export": "board-manifest",
      "auth": "public"
    }
  ]
}
```

The UI path must be under `/<extension-id>/`. Both paths use the same named
parameters, each occupying a whole segment. The API route must use a public
export and the default JSON response mode. Its `path_params` and `ownerContext`
still apply. Return only public metadata from the export. For example, for
board `42` the guest could return the following object.

```json
{
  "name": "Development board",
  "short_name": "Development",
  "theme_color": "#1F2234",
  "icons": [
    {"src": "/ext-assets/taskboard/assets/icon-192.png", "sizes": "192x192"},
    {"src": "/ext-assets/taskboard/assets/icon-512.png", "sizes": "512x512"}
  ]
}
```

Both `/ext/taskboard/42` and `/ext/taskboard/42/` serve the page directly and
link to `/ext-manifest/taskboard/42`. Core keeps `/ext/taskboard/42` as the app
`id` and uses `/ext/taskboard/42/` for `start_url`, `scope` and any shortcut URL.
Both URLs use the original path without the trailing slash for `storage.local`
so previously saved receipts remain accessible in the same browser storage.
Browsers match scope by URL prefix. The trailing slash keeps boards such as
`420` and `42-other` outside board `42`'s scope.

The first matching `ui_routes` entry determines the manifest, regardless of
`api_routes` order. If that entry omits `web_manifest`, the manifest endpoint
returns 404 even when a later route matches. Core calls the selected handler
without account credentials and serves a filtered manifest. The manifest
endpoint rejects query parameters. The ordinary API endpoint keeps its original
JSON response.

Supply a name and one to eight packaged images under `/ext-assets/<id>/`.
Each icon needs a single size such as `192x192`. Core derives its type from
the file extension. Optional fields include `short_name`, `description`,
six-digit hex `theme_color` and `background_color`, `display` (defaults to
`standalone`), and a single entry in `shortcuts` with a name. See the
[manifest validation rules](../lnbits/core/wasm_ext/routes/manifest.py).

### Parent bridge

The bridge uses a message channel to the LNbits wrapper. Account credentials
remain in the parent. Supported actions include:

| Action family                                                    | Purpose and boundary                                                                               |
| ---------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| [`assets.*`](#browser-gallery)                                   | Upload and manage images, read public image bytes by ID                                            |
| `context`, `api`                                                 | Call registered routes, confirm [downloads](#downloadable-files) and read UI context               |
| `ui.notify`                                                      | Display a browser notification/toast; separate from delivery to a user's notification channels     |
| `ui.download_csv`                                                | Download a bounded CSV table after parent confirmation; validate filenames and escape formulas     |
| `ui.print_document`                                              | Print sanitized, self-contained HTML after parent confirmation                                     |
| `navigation.replace`, `navigation.open_new_tab`                  | Parent-mediated navigation; opening an external tab requires confirmation                          |
| `storage.session.get`, `storage.session.set`                     | Transient session state                                                                            |
| `ui.scan_qr`                                                     | Parent camera UI, with `ui.camera.scan_qr` and user approval                                       |
| `permissions.request*`                                           | User permission dialogs, including background-payment and wallet-watch grants                      |
| `payment.subscribe`, `payment.unsubscribe`                       | Payment updates for hashes accepted by the parent, including hashes returned by approved API calls |
| `websocket.subscribe`, `websocket.unsubscribe`, `websocket.send` | Parent-managed extension channels                                                                  |

### Printing

Send a self-contained HTML fragment. The extension owns the layout and
generates any QR codes. Escape dynamic values as text, for example by setting
`textContent` on a detached element and reading its `outerHTML`. The host asks
for confirmation on each request. Cancellation returns `{cancelled: true}`.

```json
{
  "type": "lnbits-extension:request",
  "id": "receipt-1",
  "action": "ui.print_document",
  "html": "<h1>Receipt</h1><p style='text-align: right'>2,000 sats</p>"
}
```

- Send at most 1 MiB of UTF-8 HTML. The old structured invoice and QR label
  fields are no longer supported. CSV export is unchanged.
- Use ordinary text, headings, lists, tables and up to 50 images. Embed images
  as base64 `data:image/png` or `data:image/jpeg` URLs. For QR codes, export a
  canvas as PNG. External images and inline SVG are unsupported.
- Use inline styles for dimensions, positioning, spacing, borders, colors,
  typography, alignment and page breaks such as `break-inside: avoid`.
  The host sanitizes the markup, filters CSS properties and prints in a
  sandboxed frame without scripts, forms, navigation or network access.
  Stylesheets, external fonts and URL-based CSS are unsupported.

Persistent receipts can use `storage.local.get`, `storage.local.set` and
`storage.local.remove` with the `ui.storage.local` permission. Keys are limited
to 128 ASCII letters, digits or `._:-`; values are strings of at most 1024 UTF-8
bytes. The parent scopes entries by extension, account (or anonymous visitor)
and page path. Each extension/account namespace permits 128 entries and 64 KiB
of serialized data; entries expire 180 days after their last write. Query strings
do not change the scope. Storage requires browser Web Crypto and local storage;
handle unavailable storage as an optional-feature failure. Browser receipts are
bearer tokens, never proof of payment: recheck settlement on the server before
revealing paid content. This grants no access to other parent local-storage keys.

The `context` response includes a read-only `theme` snapshot: `name`, the actual
`dark` boolean, a `gradient` flag, and an allowlisted `colors` map of Quasar CSS
colors. The parent sends `lnbits-extension:event` messages with `event: "ui.theme"`
and the same snapshot in `data` when its theme changes. These notifications do
not require a subscription or expose parent DOM access. Use the allowlisted
`_lnbits/bundle.min.css` for LNbits theme styles, apply the supplied colors to
`--q-*` properties, and set Quasar's dark mode from `theme.dark` rather than the
iframe's OS preference.

The bridge is not a generic browser-to-core RPC or an arbitrary URL proxy.
External widgets in some repositories execute on another site's page and have
their own CSP/CORS constraints. They do not relax the LNbits iframe policy;
`frame-ancestors 'self'` also prevents simply embedding the LNbits UI cross-site.

Sources: [CSP and frame tokens](../lnbits/core/wasm_ext/routes/security.py),
[asset allowlist](../lnbits/core/wasm_ext/routes/assets.py),
[parent bridge implementation](../lnbits/static/js/wasm-extension-component.js).

## Permissions and execution context

Permissions are declared in the extension configuration and reviewed by the
administrator during installation. Policies narrow access to tables, fields,
external origins, target extensions, websocket rates, or scheduled handlers.
Installation approval does not replace per-user wallet grants. For an installed
admin-only extension, a server admin can grant a regular account access under
**Extensions → Installed → Manage → Allowed users** by username or user ID.
A grant enables a free extension immediately. Paid extensions use the usual
payment flow. Revoking a grant disables the extension for that account and
closes its outbound WebSockets.

| Capability                                       | Permission / restriction                                                                                              |
| ------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------- |
| [Image assets](#product-images-in-lnbits-assets) | `assets` for the current extension and account, or public image reads by ID                                           |
| HTTP attachments                                 | `ext.download` on HTTP-mode routes, subject to the route's existing access checks                                     |
| Private storage reads and writes                 | `ext.storage.read`, `ext.storage.write`; requires an owner                                                            |
| Atomic extension storage updates                 | `ext.storage.transaction` plus the storage permissions for each call                                                  |
| Public reads and public append                   | `ext.storage.read_public`, `ext.storage.append_public`; explicit table/field/source policies                          |
| List wallets / read balance                      | `wallet.list`, `wallet.balance.read`; accessible user wallets                                                         |
| Read wallet payment history                      | `wallet.payments.read` on a user's wallet with permission to view payments                                            |
| Record received cash                             | `wallet.cash_settlement`; user POST route and owned fiat wallet                                                       |
| Refresh payment status                           | `wallet.payments.refresh`; user's wallet with permission to view payments                                             |
| Create invoices and read Lightning addresses     | `wallet.create_invoice` on the user's wallet                                                                          |
| Public invoice creation                          | `wallet.create_invoice_public`; wallet selected through an approved stored source                                     |
| Interactive outgoing payments                    | `wallet.pay_invoice`; user's wallet                                                                                   |
| Background outgoing payments                     | `wallet.pay_invoice_background` plus an enabled per-wallet user grant                                                 |
| Observe additional wallet payments               | `wallet.payments.watch` plus a per-wallet watch grant                                                                 |
| Rates, conversions, invoice tools, fee reserves  | `utils.basic`                                                                                                         |
| Outbound HTTPS                                   | `http.request`; approved origins and host network restrictions                                                        |
| Publish signed Nostr events                      | `nostr.publish`; public WSS relays with host-enforced limits                                                          |
| [Another WASM API](#calling-another-wasm-api)    | `extension.api.request`; approved target/read-write policy and interactive account token                              |
| Core user notifications                          | `notifications.send_user_notification`; resolved user's saved channel settings                                        |
| Messages to extension-selected recipients        | [Messaging](#sending-messages) requires a separate grant per channel                                                  |
| Server-published channel messages                | `websocket.publish`; approved rate policy                                                                             |
| Outbound WebSocket connections                   | `websocket.connect` in an admin-only extension, with an `events.onWebSocket` handler                                  |
| [Internal WebSockets](#internal-websockets)      | `websocket.connect_internal` in an admin-only extension, with approved target IDs and an `events.onWebSocket` handler |
| Browser channel access                           | `websocket.subscribe`; parent-managed connection                                                                      |
| User / shared schedules                          | `scheduler.user` / `scheduler.extension`; approved handler, cron, timezone                                            |

The [download response](#downloadable-files) is available on public, owner-context,
user and admin HTTP routes only. It adds no host method for events, jobs or sockets.

Host ID generation, current time, and logging do not require a separate
permission. LNURL helpers have their own wallet requirements; inspect the
method contract rather than assuming every utility belongs to `utils.basic`.

See [host methods by execution context](#host-methods-by-execution-context)
for the grants and identities required by each method.

### Reading UI settings

`system.settings` returns a read-only record without a permission grant.
Import it from `lnbits:extension/host` and declare the fields you need.
For example, this component reads the site title, denomination and whether
the server supports hold invoices.

```wit
interface host {
    record user-ui-settings {
        has-holdinvoice: bool,
    }
    record settings-response {
        site-title: string,
        denomination: option<string>,
        user-ui: option<user-ui-settings>,
    }
    settings: func() -> settings-response;
}
```

The generated TypeScript SDK exposes the same fields in camelCase.

```ts
const {siteTitle, denomination, userUi} = await sdk.system.settings()
const hasHoldinvoice = userUi?.hasHoldinvoice
```

All invocations receive [`PublicSettings`](../lnbits/settings.py).
The optional `user-ui` record contains `UserUISettings` when
`has_authenticated_context()` is true.
This includes signed-in requests, admin routes, events, schedules, WebSocket
callbacks and handshakes, and public routes with a resolved `ownerContext`.
Admin-only settings are always omitted.

These settings describe the server. Their presence does not establish who
called a public route or connected to a socket. Only forward the fields that
the public client needs.

### Public owner context is not caller authentication

`ownerContext: { "table": "...", "idParam": "..." }` resolves the owner of a
stored source and invokes the guest in event context. A public visitor who knows
the source ID does not thereby become that owner. Validate bearer/action tokens,
game membership, permitted transitions, amounts, and related row IDs in the
extension before performing an operation.

Return an explicit public projection. A `public_fields` policy filters the public
storage API; it does not sanitize JSON assembled from private storage inside an
owner-context route. Secrets such as player tokens, unrevealed cards, claim
credentials, and private configuration must remain out of those responses.

Sources: [host methods and authorization](../lnbits/core/wasm_ext/api/host.py),
[method permissions](../lnbits/core/wasm_ext/api/registry.py),
[route owner resolution](../lnbits/core/wasm_ext/routes/api.py).

### Host methods by execution context

Choose a context that supplies the identity the method needs. A grant alone
cannot supply a user ID, an account token or a storage owner. The tables use
the method IDs from the [API registry](../lnbits/core/wasm_ext/api/registry.py).
Each row lists the eligible contexts. **All** includes the handshake. **None**
in the permission column means the method requires no separate grant. The
identity and ownership checks still apply.

[Wallets](#wallet-calls-by-execution-context) · [Onchain](#onchain-checkouts) ·
[Image assets](#image-assets) · [Storage](#storage) · [Schedules and notifications](#schedules-and-notifications) ·
[Network and WebSockets](#network-and-websockets) ·
[System and utilities](#system-and-utilities) · [Nostr](#nostr)

| Context   | Invocation                                                                                                   | Identity available                                                                                                        |
| --------- | ------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------- |
| Public    | Ordinary public HTTP route                                                                                   | No user, owner or account token                                                                                           |
| User      | Authenticated user route, user schedule or user-owned outbound WebSocket callback                            | User and their storage owner ID. Only the HTTP route can supply an account token.                                         |
| Event     | Public route with `ownerContext` or invoice-paid event                                                       | Resolved owner ID without a user ID. Only the invoice event supplies an event wallet.                                     |
| Extension | Admin route, extension-wide schedule, shared outbound WebSocket callback or accepted inbound socket callback | Shared storage owner `extension:<id>` without a user ID or account token                                                  |
| Handshake | Inbound WebSocket `connect` before acceptance                                                                | Extension storage owner. Only the `ext.storage.read` grant survives, if approved. Permission-free calls remain available. |

**User route** and **Admin route** below mean only those HTTP routes. A public
route with `ownerContext` counts as **Event** even when a signed-in visitor calls
it. If its source belongs to `extension:<id>`, it cannot satisfy a wallet owner
check. See [route dispatch](../lnbits/core/wasm_ext/routes/api.py),
[payment events](../lnbits/core/wasm_ext/wasm/events.py),
[scheduled jobs](../lnbits/core/wasm_ext/wasm/scheduler.py) and the
[inbound](../lnbits/core/wasm_ext/api/inbound_websockets.py) and
[outbound](../lnbits/core/wasm_ext/api/outbound_websockets.py) socket handlers.

When [host.py](../lnbits/core/wasm_ext/api/host.py) or a dependency changes,
follow the [maintenance instructions](../AGENTS.md#maintenance). Check method
IDs and static permissions against `extension_api_contract()`. Trace the
dispatchers and method bodies for additional checks, especially when
`required_permission` is empty or `require_auth` is true.

#### Wallet calls by execution context

| Host method                         | Permission                          | Contexts             | Ownership and limits                                                                               |
| ----------------------------------- | ----------------------------------- | -------------------- | -------------------------------------------------------------------------------------------------- |
| `wallet.list_user_wallets`          | `wallet.list`                       | User                 | Lists the user's wallets by type or across all types. Excludes deleted wallets.                    |
| `wallet.balance`                    | `wallet.balance.read`               | User                 | The requested wallet must belong to the user.                                                      |
| `wallet.create_wallet`              | `wallet.create_and_spend`           | User                 | Requires an enabled extension for this user. Creates a Lightning wallet and a background grant.    |
| `wallet.get_lightning_address`      | `wallet.create_invoice`             | User                 | Looks up the user's wallet and may save a missing address.                                         |
| `wallet.create_invoice`             | `wallet.create_invoice`             | User                 | Uses the user's wallet and binds the invoice to the extension and owner. Optional `expiry`.        |
| `wallet.create_invoice_public`      | `wallet.create_invoice_public`      | All except Handshake | The approved source row selects the wallet. Its owner must own that wallet. Optional `expiry`.     |
| `wallet.list_fiat_providers`        | `wallet.create_fiat_invoice_public` | User                 | Lists providers enabled for this user.                                                             |
| `wallet.create_fiat_invoice_public` | `wallet.create_fiat_invoice_public` | User, Event          | The owner's approved source selects a receiving wallet and an allowed provider.                    |
| `wallet.invoice_status`             | `wallet.invoice_status`             | User, Event          | Reads stored incoming status for a matching hash, extension, owner, wallet and source.             |
| `wallet.list_payments`              | `wallet.payments.read`              | User                 | Lists [stored payments](#reading-wallet-payment-history) for a wallet the user owns and can view.  |
| `wallet.record_cash_payment`        | `wallet.cash_settlement`            | User route           | Direct POST only. Records a new, settled cash payment in an active fiat wallet owned by the user.  |
| `wallet.refresh_payment`            | `wallet.payments.refresh`           | User                 | Refreshes an existing incoming or outgoing payment. The user's wallet must allow viewing payments. |
| `wallet.pay_invoice`                | Payment grants below                | User, Event          | Pays from the resolved owner's wallet.                                                             |
| `wallet.pay_lnurl`                  | Payment grants below                | User, Event          | Same wallet and grant checks, including for `fetch_only`.                                          |

The required grant for `wallet.pay_invoice` and `wallet.pay_lnurl` depends on the caller.

- A user route requires `wallet.pay_invoice`.
- User schedules, user-owned socket callbacks, public routes with `ownerContext`
  and invoice-paid events require
  `wallet.pay_invoice_background` and an enabled per-wallet user grant.
  [Background payment checks](../lnbits/core/wasm_ext/api/background_payments.py)
  reject shared wallets and enforce sending rights, amount and destination limits.

For example, a public withdrawal callback can record the wallet, invoice hash
and amount before submitting a payout. The wallet owner can set up a
[user schedule](#scheduled-work) with `scheduler.user` during an authenticated
request. That job can pass the hash as `checking_id` to `wallet.refresh_payment`
and check the recorded payment against the withdrawal. A timeout or missing
record leaves the outcome uncertain. Do not retry the payout on that basis.

#### Onchain checkouts

| Host method                      | Permission                       | Contexts            | Ownership and limits                                                                |
| -------------------------------- | -------------------------------- | ------------------- | ----------------------------------------------------------------------------------- |
| `onchain.reserve_address`        | `onchain.receive`                | User                | Reserves a fresh address for the user's receiving wallet.                           |
| `onchain.reserve_address_public` | `onchain.reserve_address_public` | Public, User, Event | The approved checkout must match the source. Its owner must own the wallet.         |
| `onchain.payment_status`         | `onchain.payments.read`          | Public, User, Event | Requires the bound checkout token and a recent successful scan, even for the owner. |

[Onchain wallet checks](../lnbits/core/wasm_ext/api/onchain.py) require a
configured wallet. If the invocation has an owner, it must match the wallet
owner, including for public reservations and status reads. See
[core onchain checkouts](#core-onchain-checkouts) for the token binding.

#### Image assets

| Host method            | Permission | Contexts             | Ownership and limits                                                    |
| ---------------------- | ---------- | -------------------- | ----------------------------------------------------------------------- |
| `assets.list`          | `assets`   | User route           | Paginated metadata for this user and extension.                         |
| `assets.get`           | `assets`   | User route           | Metadata by owned ID.                                                   |
| `assets.get_data`      | `assets`   | All except Handshake | Public by ID. Private only on a User route for this user and extension. |
| `assets.get_thumbnail` | `assets`   | All except Handshake | Same visibility and ownership checks as the original.                   |
| `assets.upload`        | `assets`   | User route           | Private by default. Shares the core account quota.                      |
| `assets.update`        | `assets`   | User route           | Change name or visibility of an owned image.                            |
| `assets.delete`        | `assets`   | User route           | Delete an owned image.                                                  |

See the [WIT and Rust example](#wit-and-rust) and [browser gallery](#browser-gallery).
Public owner resolution, schedules, events, admin routes and sockets never
supply private image access.

#### Storage

| Host method                    | Permission                  | Contexts               | Ownership and limits                                                     |
| ------------------------------ | --------------------------- | ---------------------- | ------------------------------------------------------------------------ |
| `storage.get`                  | `ext.storage.read`          | All except Public      | Reads one row in the current owner's partition.                          |
| `storage.get_paginated`        | `ext.storage.read`          | All except Public      | Queries rows in the current owner's partition.                           |
| `storage.set`                  | `ext.storage.write`         | User, Event, Extension | Writes a row for the current owner.                                      |
| `storage.delete`               | `ext.storage.write`         | User, Event, Extension | Deletes a row for the current owner.                                     |
| `storage.get_public`           | `ext.storage.read_public`   | All except Handshake   | Returns only the permitted fields of a row in an approved table.         |
| `storage.get_public_paginated` | `ext.storage.read_public`   | All except Handshake   | Requires a source field policy and scopes the query to the given source. |
| `storage.append_public`        | `ext.storage.append_public` | All except Handshake   | The approved source determines the owner. Field and row limits apply.    |
| `storage.start_transaction`    | `ext.storage.transaction`   | User, Event, Extension | Starts one transaction for this owner and invocation.                    |
| `storage.commit_transaction`   | `ext.storage.transaction`   | User, Event, Extension | Commits the active transaction with its matching ID.                     |
| `storage.rollback_transaction` | `ext.storage.transaction`   | User, Event, Extension | Rolls back the active transaction with its matching ID.                  |

During a [storage transaction](#optional-storage-transactions), the
[host runtime](../lnbits/core/wasm_ext/api/runtime.py) permits only `storage.*`,
`system.*`, local Nostr operations, `utils.lightning.*` and `utils.fee_reserve`.
Each call still needs its own permission. A public append must target the
transaction owner.

#### Schedules and notifications

| Host method                            | Permission                                | Contexts                       | Ownership and limits                                                                   |
| -------------------------------------- | ----------------------------------------- | ------------------------------ | -------------------------------------------------------------------------------------- |
| `scheduler.set`                        | `scheduler.user` or `scheduler.extension` | User route, Admin route        | Requires the grant for the requested scope and an approved handler, cron and timezone. |
| `scheduler.list`                       | None                                      | User route, Admin route        | Lists jobs in the authorized scope, even after grant revocation.                       |
| `scheduler.delete`                     | None                                      | User route, Admin route        | Deletes an idle job in that scope, even after grant revocation.                        |
| `notifications.send_user_notification` | `notifications.send_user_notification`    | User, invoice-paid event       | Uses the saved channels of the user or the event wallet's owner.                       |
| `messaging.send_email`                 | `messaging.send_email`                    | User route, invoice-paid event | Up to ten email addresses per call.                                                    |
| `messaging.send_nostr_dm`              | `messaging.send_nostr_dm`                 | User route, invoice-paid event | One npub via the server's configured relays.                                           |
| `messaging.send_telegram_message`      | `messaging.send_telegram_message`         | User route, invoice-paid event | One chat ID or channel username via the server's bot.                                  |

[Schedule management](../lnbits/core/wasm_ext/api/scheduler.py) always checks
the extension and scope. On a user route, an active account can manage its own
jobs. Only an administrator can also manage shared jobs through that route.
An admin route can manage shared jobs only. Scheduled callbacks cannot manage
jobs. See [scheduled work](#scheduled-work) for automatic schedules.

#### Network and WebSockets

| Host method               | Permission                   | Contexts               | Ownership and limits                                                                                      |
| ------------------------- | ---------------------------- | ---------------------- | --------------------------------------------------------------------------------------------------------- |
| `http.request`            | `http.request`               | User, Event, Extension | Approved HTTPS origins or an explicit grant for any public HTTPS destination. Network checks still apply. |
| `extension.api.request`   | `extension.api.request`      | User route             | Requires the user's account token, an enabled WASM target and an approved read/write policy.              |
| `websocket.publish`       | `websocket.publish`          | All except Handshake   | Publishes to an extension-local channel under the approved rate limit.                                    |
| `websocket.open`          | `websocket.connect`          | User, Extension        | Opens or reuses a public WSS connection for this user or the extension.                                   |
| `websocket.open_internal` | `websocket.connect_internal` | User, Extension        | Queues admission to a declared and approved listener on this LNbits server.                               |
| `websocket.send`          | Connection grant             | User, Extension        | Sends on an outbound socket belonging to the same extension and owner.                                    |
| `websocket.close`         | Connection grant             | User, Extension        | Closes an outbound socket belonging to the same extension and owner.                                      |
| `websocket.send_client`   | `websocket.listen`           | Extension              | Sends to an accepted client of this extension.                                                            |
| `websocket.close_client`  | `websocket.listen`           | Extension              | Disconnects an accepted client of this extension.                                                         |

The connection grant is `websocket.connect` for WSS and `websocket.connect_internal`
for an approved local target. Both grants and `websocket.listen` require an
admin-only extension. The host checks these grants dynamically for send and close.
See [networking and live updates](#networking-and-live-updates) for the required
handlers. The host checks [socket ownership](../lnbits/core/wasm_ext/api/websocket_api.py)
and [extension API access](../lnbits/core/wasm_ext/client/extensions.py) separately.

#### System and utilities

| Host method                              | Permission           | Contexts               | Scope                                                                                                |
| ---------------------------------------- | -------------------- | ---------------------- | ---------------------------------------------------------------------------------------------------- |
| `system.settings`                        | None                 | All                    | Public settings everywhere. [User UI settings](#reading-ui-settings) in every context except Public. |
| `system.log`                             | None                 | All                    | Bounded message in the extension log.                                                                |
| `system.now`                             | None                 | All                    | Server Unix timestamp in seconds.                                                                    |
| `system.random_id`                       | None                 | All                    | Random identifier with a supplied prefix.                                                            |
| `utils.fee_reserve`                      | `utils.basic`        | All except Handshake   | [External payment fee reserve](#calculating-a-fee-reserve) in msat, excluding service fees.          |
| `utils.server.health`                    | `utils.basic`        | All except Handshake   | Server time and uptime.                                                                              |
| `utils.currencies.list`                  | `utils.basic`        | All except Handshake   | Currencies supported by the server.                                                                  |
| `utils.currencies.rate`                  | `utils.basic`        | All except Handshake   | Sats per currency unit and BTC price.                                                                |
| `utils.currencies.convert`               | `utils.basic`        | All except Handshake   | Conversion between sats and supported currencies.                                                    |
| `utils.currencies.fiat_to_sats`          | `utils.basic`        | All except Handshake   | Fiat amount converted to sats.                                                                       |
| `utils.currencies.sats_to_fiat`          | `utils.basic`        | All except Handshake   | Sats converted to fiat.                                                                              |
| `utils.lightning.decode_invoice`         | `utils.basic`        | All except Handshake   | Decoded BOLT11 fields.                                                                               |
| `utils.lightning.validate_invoice`       | `utils.basic`        | All except Handshake   | Whether a BOLT11 invoice decodes successfully.                                                       |
| `utils.lightning.invoice_payment_hash`   | `utils.basic`        | All except Handshake   | Invoice payment hash.                                                                                |
| `utils.lightning.invoice_amount_msat`    | `utils.basic`        | All except Handshake   | Invoice amount in millisatoshis.                                                                     |
| `utils.lightning.invoice_expiry`         | `utils.basic`        | All except Handshake   | Invoice expiration time.                                                                             |
| `utils.lightning.invoice_memo`           | `utils.basic`        | All except Handshake   | Invoice memo.                                                                                        |
| `utils.lightning.verify_preimage`        | `utils.basic`        | All except Handshake   | Checks a supplied preimage against a payment hash.                                                   |
| `utils.lightning.random_secret_and_hash` | `utils.basic`        | All except Handshake   | Generates a secret and its SHA-256 hash.                                                             |
| `utils.lnurl.resolve`                    | `wallet.pay_invoice` | User, Event, Extension | Resolves LNURL-pay metadata or a Lightning address without selecting a wallet.                       |

The [utility methods](../lnbits/core/wasm_ext/api/utils.py) have no wallet
ownership check. Resolving an LNURL requires `wallet.pay_invoice` even when
the eventual payment needs a background grant.

#### Nostr

The [Nostr methods](../lnbits/core/wasm_ext/api/nostr.py) use extension-supplied
inputs. Only [publication](#publishing-signed-events) accesses the network.
The extension manages the keys. See
[local Nostr operations](#local-nostr-operations) for SDK inputs and outputs.

| Host method           | Permission      | Contexts                                                            | Scope                                            |
| --------------------- | --------------- | ------------------------------------------------------------------- | ------------------------------------------------ |
| `nostr.publish_event` | `nostr.publish` | User route, invoice-paid event, user schedule or extension schedule | One signed event to up to ten public WSS relays. |

| Host method                  | Permission | Contexts | Scope                                                                 |
| ---------------------------- | ---------- | -------- | --------------------------------------------------------------------- |
| `nostr.generate_keypair`     | None       | All      | Generates a new key pair.                                             |
| `nostr.get_public_key`       | None       | All      | Derives the public key from a private key.                            |
| `nostr.normalize_public_key` | None       | All      | Converts a public key to hex.                                         |
| `nostr.sign_event`           | None       | All      | Signs with the supplied private key.                                  |
| `nostr.verify_event`         | None       | All      | Checks the event ID and signature.                                    |
| `nostr.event_id`             | None       | All      | Computes the canonical event ID.                                      |
| `nostr.gift_wrap`            | None       | All      | Wraps an unsigned event for a recipient.                              |
| `nostr.unwrap_gift`          | None       | All      | Unwraps a gift with the recipient's key and authenticates the sender. |
| `nostr.nip44_encrypt`        | None       | All      | Encrypts for a peer using NIP-44.                                     |
| `nostr.nip44_decrypt`        | None       | All      | Decrypts and authenticates a NIP-44 payload.                          |
| `nostr.nip04_encrypt`        | None       | All      | Encrypts for a peer using legacy NIP-04.                              |
| `nostr.nip04_decrypt`        | None       | All      | Decrypts a legacy NIP-04 payload.                                     |
| `nostr.build_auth_event`     | None       | All      | Builds an unsigned relay authentication event.                        |
| `nostr.decode_nip19`         | None       | All      | Decodes a NIP-19 identifier.                                          |
| `nostr.encode_nip19`         | None       | All      | Encodes a NIP-19 identifier.                                          |

## Storage and concurrency

Tables are described in `storage/schema.json`. Numbered JSON migration files
support `create_table`, `add_field`, and `create_index`. Field types include
strings, integers, numbers, booleans, datetimes, and lists. Complex objects can
be serialized into declared string fields. There is no guest SQL interface,
join API, or compare-and-set operation. Use an explicit transaction for atomic updates.

Core adds the reserved `__lnbits_owner_id__` column and scopes private operations
to the invocation owner. Do not declare or supply that field. Each table's `id`
is nevertheless a **table-wide primary key**, not a key unique only within one
user's partition. Reusing `id: "settings"` for every user can collide and fail to
save the second user's settings. Generate distinct IDs and locate configuration
through an owner-scoped query.

Private storage supports get, upsert, delete, and pagination. Pages are limited
to 1,000 rows, with equality filters, search, and one sort key. A page limit of
zero returns the scoped total without loading record payloads; the same read
permission and owner/public-source restrictions apply. Separate page requests outside a transaction
can see different committed states. Large scans must fit the invocation's
storage-call and response budgets.

Public reads require explicit `public_fields`. Public pagination additionally
requires a configured `source_id_field` and a `sourceId` in the request. Public
append policies restrict the destination table, source table/link, allowed
fields, and rows per source; the host derives ownership and generates the row
ID. Public append is not permission for arbitrary updates or deletions.
Policy keys differ: public-read policies use `table_name`, while public append
and public-invoice policies use `table`. Copy the schema for the actual method.

**There is no shared-storage host API in this checkout.** An extension-wide
schedule does not get access to all users' rows. Do not invent `storage.shared`
or `ext.storage.read_shared` / `ext.storage.write_shared` permissions. A shared
collector can store rows under its extension owner and expose selected fields
to user evaluators through approved public-read policies. The extension owner
is separate from every user's private storage partition.

Multiple invocations can run concurrently. Reading a version or processing flag
and then writing a row is not an atomic lock. Separate writes can partially
complete, and an HTTP timeout does not undo a payment or a stored row. Use
durable operation IDs, immutable receipts where suitable, bounded retries, and
reconciliation. Use a storage transaction when multiple writes need to commit together.

To keep a full read, check, update operation in order, set `"sync": true` on its
export in `config.json`:

```json
{"name": "update-item", "visibility": "authenticated", "sync": true}
```

All marked exports share one lock for the extension and storage owner, across
HTTP requests, events, and schedules. Core takes the lock before the export runs
and holds it until the WASM thread exits, including after a timeout or cancellation.
Waiting calls still count toward runtime concurrency limits. Different owners
and unmarked exports can run concurrently. Mark every export that must share the
same protection. Calls without an owner share the extension's ownerless lock.
This applies within one server process; it does not coordinate multiple processes
or undo partial work after a crash.

Sources: [storage implementation and migrations](../lnbits/core/wasm_ext/storage/crud.py),
[storage policies](../lnbits/core/wasm_ext/api/host.py).

### Optional storage transactions

Use a transaction for a short read, check, and update that must succeed or fail
together. For example, two callers may present the same withdrawal token. If
both check the token before acquiring the lock, both can decide to pay. Start
the transaction **before** reading the claim.

Request the medium-risk permission in `config.json` alongside the permissions
for the actual operations. Administrators can approve or revoke each separately.

```json
{
  "permissions": [
    {"id": "ext.storage.transaction"},
    {"id": "ext.storage.read"},
    {"id": "ext.storage.write"}
  ]
}
```

The transaction grant alone gives no access to rows. Authenticated requests,
payment events, schedules, authorized WebSocket callbacks and public routes
with a resolved `ownerContext` can start a transaction if they have an owner.
Ownerless public requests and WebSocket admission handshakes cannot start one.
The usual table, owner, public field and source policies apply on every call.
A public append in a transaction must target the transaction's owner.

#### Guest interface

Here is a storage subset of `lnbits:extension/host`. Import the methods you
need. Older compiled components keep using their original request records.
To opt in, add `tx-id: option<string>` to each storage request record you use
and rebuild. Bindings may use different local names for these records.

```wit
package lnbits:extension;

interface host {
    record transaction { tx-id: string }
    record outcome { ok: bool }
    record lookup { table: string, id: string, tx-id: option<string> }
    record row { data-json: option<string> }
    record write { table: string, data-json: string, tx-id: option<string> }
    record append {
        table: string, source-id: string, data-json: string, tx-id: option<string>
    }
    record appended { id: string }
    record query {
        table: string, filters-json: string, search: option<string>,
        search-fields-json: string, sort-by: option<string>, descending: bool,
        limit: u32, offset: u32, tx-id: option<string>
    }
    record public-query {
        table: string, source-id: string, filters-json: string, search: option<string>,
        search-fields-json: string, sort-by: option<string>, descending: bool,
        limit: u32, offset: u32, tx-id: option<string>
    }
    record page { rows-json: string, total: u64 }

    storage-start-transaction: func() -> transaction;
    storage-commit-transaction: func(request: transaction) -> outcome;
    storage-rollback-transaction: func(request: transaction) -> outcome;
    storage-get: func(request: lookup) -> row;
    storage-set: func(request: write) -> outcome;
    storage-delete: func(request: lookup) -> outcome;
    storage-get-paginated: func(request: query) -> page;
    storage-get-public: func(request: lookup) -> row;
    storage-get-public-paginated: func(request: public-query) -> page;
    storage-append-public: func(request: append) -> appended;
}
```

The host returns a fresh UUID string. Pass it on **every** storage call until
commit or rollback. The UUID is valid only for this invocation. Omit it outside
a transaction. A successful finish invalidates it immediately. You can start
another transaction afterwards, subject to the same host, storage and execution
budgets. Starting, committing and rolling back each consume one host call and
one storage call. Nested transactions are rejected.

The host rolls back unfinished work on return, trap, cancellation, timeout,
stop or deactivation. A failed transactional storage call, including an invalid
or missing ID, also aborts the transaction. A transactional write or delete
that affects zero rows aborts the whole transaction. For example, an inventory
update rolls back if another owner already uses the history row's ID.
Calls outside a transaction keep their previous behavior.

Host errors can trap the guest.
Cleanup needs no guest calls or remaining budget. Only storage, logging, time,
random IDs, UI settings, fee reserve calculations, local Nostr operations and
local Lightning invoice helpers are available during a transaction. Finish before
calling HTTP, a wallet, onchain services, notifications, a scheduler, WebSockets,
Nostr publication, currency rates or another extension.

#### Contention and limits

Both SQLite and PostgreSQL use a process-local writer lock per extension and
storage owner. A competing transaction or individual write waits up to the
configured lock timeout. Other invocations can read committed rows while a
transaction is open. The transaction sees its own changes on the same connection.
Different owners and extensions have independent locks. SQLite still serializes
database writers and can reject a read-to-write upgrade. A SQLite commit that
would have to wait for another reader fails immediately. PostgreSQL row locks
can also delay writes. If a database conflict aborts the operation, retry the
whole decision with fresh reads and a bounded retry policy.

The storage lock is released on commit or rollback. A `"sync": true` export
retains its separate invocation lock until its thread exits. An unsynchronized
export can still run concurrently. Neither lock coordinates multiple servers.

Set these defaults globally or per installed extension in **Wasm Limit Config**.

| Setting                                    |  Default | Scope                                    |
| ------------------------------------------ | -------: | ---------------------------------------- |
| `wasm_runtime_transaction_timeout_ms`      |   500 ms | 1–3,000 ms from acquiring the owner lock |
| `wasm_runtime_transaction_lock_timeout_ms` | 1,000 ms | Positive wait per acquisition            |
| Active transactions                        |        1 | Fixed per invocation                     |

Neither timeout accepts zero. Waiting for the owner lock uses a separate budget.
After acquisition the monotonic deadline includes connection setup, database
waits and guest computation. Calls do not extend it. An earlier invocation
deadline wins. The host enforces expiration even if the guest stops making calls.

The transaction deadline applies until the host submits the commit to the
database. After submission, the host waits up to one second for confirmation.
An earlier invocation deadline, cancellation or extension stop ends the wait
sooner. None of these can reliably undo a submitted commit.

The same confirmation rules apply to ordinary `storage.set`, `storage.delete`
and `storage.append_public` calls without a transaction permission. Once the
database confirms a write, the host can return success while the connection
closes. The owner lock stays held until cleanup finishes, including when
transaction setup fails.

If the host cannot confirm the commit, it reports an unknown outcome and
never retries the commit. The connection and owner lock stay with the pending
operation until the driver finishes and cleanup runs. If the driver stalls,
other writes for that owner can continue to time out even after the invocation
ends. Reads can still return the previous value while a commit is pending.
Before retrying, acquire a new transaction for the same owner and check the
stored operation ID. Treat a lost response the same way. Retrying
`storage.append_public` can create a duplicate because each call generates
a new row ID.

> **Transactions guarantee atomicity, but do not automatically guarantee
> idempotency.**
>
> Atomicity means all writes in one attempt succeed or fail together.
> Idempotency means retries have the same effect as a single attempt.
>
> When an operation can be retried, generate a unique operation ID before
> the first attempt and reuse it across retries. Operation IDs must be unique
> across storage owners because row IDs are table-wide primary keys.
>
> Inside the transaction, check whether the operation has already been
> processed. If it has, validate that the request matches and return the
> previously stored result.
>
> Remember that `storage.set()` performs an upsert. Writing the same
> operation ID twice can overwrite the original record while applying
> other changes twice.

#### Rust example — claim a single-use withdrawal

With the WIT above, `wit-bindgen` imports take borrowed records. This example
assumes the caller has checked the bearer token and that `claim_id` identifies
its row. Validate the amount, payment destination and current authorization
against the stored row before accepting the claim.

```rust
use bindings::lnbits::extension::host;
use serde_json::Value;

fn claim(claim_id: &str, attempt_id: &str) -> Result<bool, serde_json::Error> {
    let tx = host::storage_start_transaction();
    let row = host::storage_get(&host::Lookup {
        table: "withdrawals".into(),
        id: claim_id.into(),
        tx_id: Some(tx.tx_id.clone()),
    });
    let mut claim: Value = serde_json::from_str(row.data_json.as_deref().unwrap_or("null"))?;
    if claim["state"] != "available" {
        host::storage_rollback_transaction(&tx);
        return Ok(false);
    }
    claim["state"] = "claimed".into();
    claim["attempt_id"] = attempt_id.into();
    host::storage_set(&host::Write {
        table: "withdrawals".into(),
        data_json: claim.to_string(),
        tx_id: Some(tx.tx_id.clone()),
    });
    host::storage_commit_transaction(&tx);
    Ok(true)
}
```

**Rolling back storage cannot reverse a Lightning payment or any external
side effect.** Only initiate payment after `claim` returns `Ok(true)`. Use a
durable attempt ID and persist the payment hash with the claim when available.
The following pseudocode separates payment from the claim.

```text
if claim(claim_id, attempt_id) succeeded and returned true:
    try to pay the validated invoice
    on confirmed success: mark this attempt paid in a new transaction
    on definitive failure: record this attempt as failed for review
    on timeout or unknown result: leave claimed and reconcile by payment hash
```

Reconcile interrupted attempts too. A crash can happen between the payment
and recording its outcome. Never automatically reopen an uncertain claim.

#### TypeScript example — inventory and history

These examples use the generated SDK's `storage` namespace. Raw JavaScript WIT
bindings use `storageStartTransaction()`, `storageSet({table, dataJson, txId})`
and `storageCommitTransaction({txId})`. Serialize rows for those raw bindings.

```ts
async function sellOne(sku: string, operationId: string) {
  const tx = await storage.startTransaction()

  // Check whether this operation was already processed.
  const prior = await storage.get({
    table: 'history',
    id: operationId,
    ...tx
  })

  if (prior.dataJson) {
    await storage.rollbackTransaction(tx)
    const receipt = JSON.parse(prior.dataJson)

    if (receipt.sku !== sku || receipt.delta !== -1) {
      throw new Error('Operation ID already used for a different request')
    }

    return receipt
  }

  const {dataJson} = await storage.get({
    table: 'items',
    id: sku,
    ...tx
  })

  const item = dataJson && JSON.parse(dataJson)

  if (!item || !Number.isSafeInteger(item.stock) || item.stock < 1) {
    await storage.rollbackTransaction(tx)
    return null
  }

  item.stock -= 1

  const receipt = {
    id: operationId,
    sku,
    delta: -1,
    remaining: item.stock
  }

  await storage.set({table: 'items', data: item, ...tx})
  await storage.set({table: 'history', data: receipt, ...tx})

  await storage.commitTransaction(tx)
  return receipt
}
```

Reuse the same `operationId` on every retry. Check `history` inside the
transaction so concurrent retries cannot both decrement stock. A matching
retry returns the original receipt even if stock has since reached zero.
Reusing the ID with a different SKU or quantity must fail.

Keep receipts for as long as retries are possible. Reconcile external side
effects such as Lightning payments separately.

#### JavaScript example — a Nostr event and its tags

Verify the event and prepare the rows before acquiring the lock. Use distinct
row IDs across owners. Keep the tag count within the remaining call budget.

```js
const eventKey = ownerPrefix + event.id
const rows = event.tags.map((tag, index) => ({
  id: eventKey + '-' + index,
  event_id: eventKey,
  tag: JSON.stringify(tag)
}))
const tx = await storage.startTransaction()
await storage.set({
  table: 'events',
  data: {id: eventKey, event_json: JSON.stringify(event)},
  ...tx
})
for (const data of rows) {
  await storage.set({table: 'tags', data, ...tx})
}
await storage.commitTransaction(tx)
```

## Payments, events, and notifications

Public invoice creation uses a configured source row and wallet-field policy;
the caller does not choose an arbitrary wallet. Guest metadata is nested under
`extra_<extension-id>`. Check the actual event fields and units: settled payment
amounts are in millisatoshis, whereas invoice APIs also accept currency-specific
amounts. Do not assume all numeric amounts represent sats.

`wallet.create_invoice` and `wallet.create_invoice_public` accept an optional
`expiry` in whole seconds from 60 to 604800 (seven days). Omit it or pass
`null` to use the instance's `lightning_invoice_expiry` setting. Existing
components can keep their request records unchanged. To request a custom
lifetime, add `expiry: option<u32>` to the corresponding WIT request record.
This example requests a 15-minute invoice with the generated SDK.

```ts
const invoice = await sdk.wallet.createInvoicePublic({
  sourceId: chargeId,
  amount: 100,
  currency: 'sat',
  expiry: 900
})
```

Check the expiry in the returned BOLT11 invoice if the deadline matters.
Funding sources can set a different lifetime. Continue to reconcile payments
that settle after the checkout timer ends.

Both invoice methods accept one optional hex field, `unhashed_description` or
`description_hash` (32-byte SHA-256). The invoice then commits to that hash
instead of the memo, which LNURL-pay (LUD-06) requires: pass the hex-encoded
metadata string as `unhashed_description` so the hash matches the payer's
check. When either field is set, the memo is not stored.

For public invoices with a nonempty `unhashed_description`, the host verifies
the returned BOLT11 description hash against the decoded metadata bytes. An
invalid invoice or a missing or mismatched hash is rejected before the invoice
is returned to the extension. Components that omit both fields retain ordinary
memo invoices.

Tagged invoice events require the immutable `extension_context` written by the
core WASM invoice APIs. Caller-supplied `extension`, `extra.tag`, or source IDs
cannot authenticate an event. Invoices created before that binding was added
no longer trigger tagged WASM events; recreate outstanding extension invoices.
Explicit wallet-watch grants continue to authorize additional incoming events.

`wallet.invoice_status` exposes `invoice-status(payment-hash, source-id)` to
owner-scoped invocations with that permission. The host checks an incoming
payment's immutable extension, owner, wallet and source binding before returning
its stored status. It rejects unrelated invoices and legacy invoices without a
trusted binding. This operation does not query the backend or update payments.
Pending payments are reconciled by core's background processing; an authenticated
wallet user can also request reconciliation with `wallet.refresh_payment` and
the separate `wallet.payments.refresh` permission.
Only `paid`, `pending`, `failed` and `amount-msat` are returned; no keys, preimages,
provider identifiers or arbitrary wallet history are exposed.

After the cashier confirms receipt of cash, call `wallet.record_cash_payment`
from a direct authenticated user POST route with `{"id": "wallet.cash_settlement"}`:

```js
const {paymentHash, status} = await sdk.wallet.recordCashPayment({
  walletId,
  amount: 5.0,
  currency: 'EUR',
  memo: 'Coffee'
})
```

Each call records a new payment. The extension must prevent duplicate submissions.
Only the fiat wallet owner can record cash. Public routes (including
`ownerContext`), delegated cashiers, nested extension calls and background
callbacks are unsupported.

`wallet.create_fiat_invoice_public` permits `create-fiat-invoice-public` from an
owner-scoped invocation. Its policies specify `table`, `wallet_field` and
`provider_field`; both wallet and provider come from that owner's stored source
row. Core verifies wallet ownership, receive permission and the user's enabled
provider allowlist. Requests contain only source, amount, ISO currency and memo.
The host delegates to `create_payment_request`, preserving existing fiat limits,
fees, provider handling and settlement. Responses contain only payment hash,
HTTPS checkout URL, millisatoshi amount and provider name. `list-fiat-providers`
uses the same permission and lists allowed names for an authenticated user.
No provider credentials/options, spending permission or new authentication mode
are introduced. Public routes resolve the source owner through their existing
`ownerContext` policy; they do not accept a caller-supplied owner.

For settlement-driven state changes, verify status/pending state, payment hash,
amount, wallet, source, and the extension's stored invoice binding. Store enough
information before invoice creation to cope with settlement arriving before
that call returns. Treat browser payment/channel messages as UI updates, not
proof that funds were received.

The event dispatcher does not provide a durable application retry queue. Handle
duplicate attempts and recovery explicitly. A processed-hash row helps with
replays, but a separate check and write does not make concurrent side effects
exactly-once. Check `success` / pending status on payment responses rather than
equating `ok` with confirmed settlement.

Background payments, including payments from scheduled callbacks and public
owner-context actions, need the extension permission plus the user's wallet
grant. Grants restrict amount and destination policy; a per-payment cap is not
a daily spending budget. Wallet-watch permission only enables additional incoming
events and does not authorize spending. A shared schedule has no wallet owner.

Core automatically rejects background payments to the sending wallet under
both `own_wallets_only` and `external_allowed`. For `wallet.pay_invoice` and
`wallet.pay_lnurl`, core checks the final invoice payment hash, including after
resolving a Lightning address or LNURL, and compares the underlying wallets.
Fetching an invoice with `fetch_only=true` does not spend funds and keeps its
existing grant and destination checks. Extension developers must still prevent
forwarding loops across multiple wallets, such as A → B → A.

`notifications.send_user_notification` queues a message through core using the
resolved user's saved email, Nostr, or Telegram preferences. It is not an
arbitrary-recipient messaging API. An owner hash alone is not always enough to
resolve a notification recipient; ordinary public owner-context requests lack
the event wallet and logged-in user. A queued response is not a delivery receipt.

Sources: [wallet and notification methods](../lnbits/core/wasm_ext/api/host.py),
[payment events](../lnbits/core/wasm_ext/wasm/events.py).

### Calculating a fee reserve

Use `utils.fee_reserve({amount_msat: u64}) -> {fee_reserve_msat: u64}` to
budget for an external Lightning payment. Both values are in millisatoshis.
The host calls [`fee_reserve(amount_msat)`](../lnbits/core/services/payments.py)
with the current instance settings. Even a zero amount can return the configured
minimum. A reserve that exceeds the unsigned 64-bit range fails the call.

Declare `{"id": "utils.basic"}` in `permissions`. No additional grant, login,
wallet or invoice is needed. The method is available on public, user and
admin routes, in invoice-paid events, user and extension schedules, and
WebSocket callbacks after admission. The inbound handshake excludes this
permission. The calculation reads no wallet data and makes no database or
network calls. It cannot authorize or initiate a payment.

Import `lnbits:extension/utils` in the guest's WIT world.

```wit
package lnbits:extension;

interface utils {
  record fee-reserve-request { amount-msat: u64 }
  record fee-reserve-response { fee-reserve-msat: u64 }
  fee-reserve: func(request: fee-reserve-request) -> fee-reserve-response;
}

world forwarding { import utils; }
```

The generated TypeScript SDK uses `bigint` for both fields. To budget for a
500 sat payment, add the reserve to the proposed amount.

```ts
const amountMsat = 500_000n
const {feeReserveMsat} = await sdk.utils.feeReserve({amountMsat})
const subtotalMsat = amountMsat + feeReserveMsat
```

With Rust bindings, use the same request record.

```rust
use bindings::lnbits::extension::utils;

let reserve = utils::fee_reserve(utils::FeeReserveRequest {
    amount_msat: 500_000,
}).fee_reserve_msat;
```

The reserve covers potential routing fees. LNbits can charge a separate
service fee, which `fee_reserve_total()` includes and this utility excludes.
Allow for that fee separately. The calculation does not reserve funds,
guarantee sufficient wallet balance or guarantee payment success.

### Sending messages

Use `notifications.send_user_notification` for the LNbits user's saved channels.
Use [`messaging`](../lnbits/core/wasm_ext/api/messaging.py) when the extension
chooses the recipient, for example to confirm an order or notify a merchant.
Each method requires its own High-risk permission with the same ID. Request
only the channels you need. The administrator grants them at installation
or in **Extension Permissions**. The server supplies the sender credentials.

Send from an authenticated user route or a wallet-bound invoice-paid event
after committing storage changes. Public routes (including `ownerContext`),
admin routes, scheduled jobs and socket callbacks cannot send. Check that the
recipient belongs to the order and prevent duplicate sends in the extension.
Never expose an unrestricted forwarding endpoint.

```ts
const result = await sdk.messaging.sendEmail({
  to: [order.email],
  subject: 'Order received',
  message: trackingLink
})
if (!result.success) console.warn(result.error)

await sdk.messaging.sendNostrDm({npub: order.npub, message: trackingLink})
await sdk.messaging.sendTelegramMessage({
  chatId: merchant.chatId,
  message: 'New order'
})
```

Import the required functions from `lnbits:extension/messaging`.

```wit
interface messaging {
    record email { to: list<string>, subject: string, message: string }
    record nostr-dm { npub: string, message: string }
    record telegram-message { chat-id: string, message: string }
    record send-response { success: bool, error: option<string> }
    send-email: func(request: email) -> send-response;
    send-nostr-dm: func(request: nostr-dm) -> send-response;
    send-telegram-message: func(request: telegram-message) -> send-response;
}
```

- Enable the corresponding provider under **Admin → Notifications**. For Nostr
  also set **Extension DM relays** (`lnbits_nostr_messaging_relays`). A bare
  npub supplies no relay hints. LNbits sends the configured NIP-17 or NIP-04
  message to up to ten administrator-selected public WSS relays. Choose relays
  the recipient reads. An empty list disables extension DMs.
- Send up to 4,096 characters of plain text. Email accepts a single-line
  subject of up to 200 characters and 1–10 distinct addresses hidden from
  each other. Telegram accepts a numeric chat ID or an `@channel` username.
- Across channels, LNbits allows 12 recipient attempts per owner and 60 per
  extension in a rolling minute, in memory. DMs also count toward the
  [Nostr publication limits](#nostr). Invalid input, missing permissions,
  disallowed contexts and exceeded messaging limits reject the host call.
- The call waits up to five seconds within the invocation budget. Success
  means SMTP accepted every address, Telegram returned `ok`, or at least one
  relay acknowledged the event. Delivery and reading remain unconfirmed.
  Failures return `not_configured`, `send_failed` or `timeout`. Some recipients
  may already have received the message, so avoid automatic retries.

### Reading wallet payment history

Declare `{"id": "wallet.payments.read"}` in the manifest. Call
`wallet.list_payments` from an authenticated user route, user schedule or
user-owned WebSocket callback. Each call checks wallet ownership and
`can_view_payments`. Use the user's local wallet ID for shared wallets.
Watch and refresh permissions alone do not grant history access.

```ts
const query = {walletId, from: 1700000000, limit: 50}
const page = await sdk.wallet.listPayments(query)
if (page.nextCursor) {
  const next = await sdk.wallet.listPayments({
    ...query,
    cursor: page.nextCursor
  })
}
```

Only `wallet_id` is required. The limit defaults to 20 and accepts 1–100.
`from` (inclusive) and `to` (exclusive) are Unix seconds. Filter by exact
`tag`, `direction` (`incoming`, `outgoing`, default `both`) or `status`
(`success`, `pending`, `failed`). Payments are read as stored, without a
status refresh. Outgoing amounts are negative and fees are nonnegative.

Core paginates by the wallet's unique checking IDs, which stay private.
The cursor is an offset. Keep filters fixed between pages and allow for
rows moving when payments change. A null cursor marks the last page.

```wit
package lnbits:extension;

interface host {
    record list-payments-request {
        wallet-id: string,
        limit: option<u32>,
        cursor: option<string>,
        %from: option<u32>,
        to: option<u32>,
        direction: option<string>,
        status: option<string>,
        tag: option<string>,
    }
    record wallet-payment-summary {
        payment-hash: string,
        amount-msat: s64,
        fee-msat: u64,
        status: string,
        timestamp: u32,
        memo: option<string>,
        tag: option<string>,
    }
    record list-payments-response {
        items: list<wallet-payment-summary>,
        next-cursor: option<string>,
    }
    list-payments: func(request: list-payments-request) -> list-payments-response;
}

world history { import host; }
```

## Scheduled work

Use the [core scheduler guide](devs/scheduler.md) for the exact API and supported
cron syntax. The relevant WASM rules are:

- Declare handler, cron expression, and timezone policies at installation for
  administrator approval. Policies alone do not create jobs.
- To start shared work automatically, declare a top-level `schedules` array in
  `config.json`. Each entry has `handler`, `cron_expression`, and `timezone`, and
  must exactly match a granted `scheduler.extension` policy. Handlers must be
  unique event exports; at most 100 automatic schedules are allowed. Core creates
  these jobs on activation and restores missing jobs on server startup. The first
  run follows the cron expression; activation does not invoke the handler directly.
  Existing matching jobs keep their next run, lease, and administrator pause.
- Creating or updating jobs requires `scheduler.user` for personal jobs or
  `scheduler.extension` for shared jobs. See [schedule management by scope](#schedules-and-notifications)
  for route restrictions and how to list or delete jobs after grant revocation.
  Core creates automatic schedules from the approved manifest declaration.
- User jobs are limited per extension, user, and handler by the approved
  `max_jobs_per_user` policy (default 10), including paused jobs. Admins can edit
  this limit without restarting; lowering it blocks new jobs but preserves
  existing jobs and allows updates/deletion. Omit the job ID to create a user job;
  reuse its ID to update it. A job's handler cannot change. Shared extension jobs
  retain one durable job per handler. Core assigns ownership and namespace. Users cannot replace
  the approved cron with a different expression. A callback may inspect internal conditions and
  return without doing its application work.
- Expressions have five fields and minute-or-longer granularity. Lists, ranges,
  steps, month/weekday names, and whole-field `?` in a day field are supported.
  This is not full Quartz: no seconds, years, `L`, `W`, `#`, `H`, `R`, or aliases.
  Weekday numbering and day-field OR semantics follow standard cron.
- Missed ticks are coalesced into one execution. A job does not overlap itself;
  the next occurrence is calculated after completion. Failures wait for the
  normal next occurrence. Different jobs can run concurrently.
- Leases enable recovery, not exactly-once external effects. Disabled extensions,
  disabled owners, and revoked permissions prevent further authorized execution;
  cancellation cannot reverse an already completed side effect.

For a price alert extension, core already exposes `utils.currencies.rate` with
`utils.basic`, including the BTC price for the requested fiat currency. It uses
core's rate provider/cache; it is not a guarantee of a new market quote for each
call. A user job can fetch that rate, maintain owner-scoped history, evaluate an
alert threshold, and request a notification. A shared price collector can use an
automatic extension schedule and publish its extension-owned history through
explicit public-read policies; user jobs evaluate private alerts against it.

Sources: [WASM scheduler API](../lnbits/core/wasm_ext/api/scheduler.py),
[scheduled invocation](../lnbits/core/wasm_ext/wasm/scheduler.py),
[currency helpers](../lnbits/core/wasm_ext/api/utils.py).

## Networking and live updates

`http.request` is server-side, requires an authenticated/event/schedule context,
and accepts only approved HTTPS origins. Origin matching includes the host and
port. URL credentials, localhost, and non-public resolved IP addresses are
rejected; redirects are not followed and proxy environment variables are not
inherited. The request body is text, limited to 65,536 UTF-8 bytes. Cookie and
transport headers are filtered. There is no arbitrary guest socket or browser
fetch access.

By default, `http.request` decodes the response body as text. To fetch binary
data such as a product image, set `response_encoding` to `"base64"` on the
request. The returned `body` contains standard Base64 without a data URL prefix.
The host applies the HTTP response size limit before Base64 encoding and keeps
the original content type.

WIT components can add `response-encoding: option<string>` to the `http-request`
input record. Pass `some("base64")` for binary data or `none` for text. The
generated TypeScript SDK uses `responseEncoding`. Existing components can omit
the field. The only supported values are `"text"` and `"base64"`.

An extension must declare `http.request` to use outbound HTTPS. During installation
or under **Extensions → Installed → Manage → Extension Permissions**, an admin
can expand **Connect to external websites** and add or remove HTTPS origins.
Each origin grants access to every path on that host and port for the whole
extension. For example, enter `https://hooks.example.org:8443` and configure the
webhook path separately in the extension. Never put tokens in the grant.

The host list applies by default. An empty list denies all outbound HTTP requests.
An admin can check **Allow any public HTTPS destination** to let the extension
send data to any public HTTPS server, on any port, for all users. The saved hosts
remain visible but inactive. Unchecking the box restores the list. The network
restrictions above still apply, including DNS and private address checks.

An extension can request this access with
`{"id": "http.request", "allow_any_https": true}` in its manifest permissions.
It can also include `policies` with individual hosts. The installation dialog
shows the request and leaves the box unchecked. The admin must explicitly
enable it. Changes apply to new invocations and leave the packaged manifest
unchanged. Automatic updates require matching hosts and access settings.

Websockets **are supported through core**. Guests can publish with the relevant
permission/rate policy, and the UI can subscribe/send through the parent bridge.
Channels are extension-scoped; item IDs use a restricted character set and
length. Browser relay messages have an 8 KiB limit and a 60 messages/second
per-connection limit. Server publication has a separate approved rate policy.

Channel messages are untrusted input. Browser relay does not invoke guest
validation automatically. Do not send secrets on public channels or authorize
payments from peer messages. The current hub is in-memory and process-local,
not durable storage or a cross-worker message bus. Use authoritative API reads
and polling/reconnection recovery where needed.

### Calling another WASM API

Add a target policy to the caller's `permissions` array. Request only the
operations you need. The administrator must approve them.

```json
{
  "id": "extension.api.request",
  "policies": [{"id": "stockmanager", "access": ["read", "write"]}]
}
```

From an authenticated `auth: "user"` HTTP route with an account token, call
`extension.api.request` with a target-relative path. For example, this request
selects `GET /api/v1/ext/stockmanager/items` inside core.

```json
{"extension_id": "stockmanager", "method": "GET", "path": "/items"}
```

The existing host response carries a status, header pairs and a text body.
For example, the SDK can receive this result.

```json
{
  "statusCode": 200,
  "headers": [["content-type", "application/json"]],
  "body": "{\"items\":[]}"
}
```

Check the status before parsing the body. Core may reject the host call before
dispatch. Route validation and authorization errors can return an empty body.
A peer timeout returns HTTP 504 with an empty body. Only UTF-8 text and JSON
bodies are supported. Core rejects binary downloads such as images and PDFs.

- Use `read` for GET and `write` for POST, PUT, PATCH and DELETE. For POST,
  PUT and PATCH, pass a JSON object encoded as a string in `body` (up to
  65,536 UTF-8 bytes). The usual [payload merge rules](#routes-and-json) apply.
- Use the target's declared `api_routes` path, including its leading slash.
  Use `/` for the root. Query strings are allowed. Path segments may contain
  ASCII letters, digits, dots, underscores, hyphens and tildes. URLs, encoded
  paths, dot segments, fragments, redirects and undeclared routes are rejected.
- Both extensions must be installed, registered, active and enabled for the
  user. Core rechecks the grant, account and target access on each call.
  Target admin checks and public owner rules still apply. The guest receives
  no account token, wallet key or authentication headers from core.
- Public and admin routes, payment events, jobs and WebSocket callbacks cannot
  initiate calls. Only one hop is allowed. Self-calls and calls inside storage
  transactions are prohibited. The caller spends an HTTP call and the target
  runs under its own invocation limits. Busy synchronized exports and a full
  pool of four nested workers fail immediately.

**Breaking change for Python integrations.** Python targets are no longer
supported. Remove calls to Python URLs such as `/api/v1/...`. Migrate to a
WASM target, review its declared paths and payloads, and obtain approval for
the new target ID and access. Checkout's Python Watchonly integration and
InventoryStats' Python Inventory integration require migration. There is no
fallback to loopback HTTP.

### Outbound WebSockets for admin-only extensions

Declare the `websocket.connect` permission and set `events.onWebSocket` to the
name of a WASM export with `event` visibility. Once an administrator grants the
permission, an authenticated action or a scheduled task can open a connection
to a public `wss://` URL. LNbits validates the destination and verifies TLS.

| Host import on `lnbits:extension/host` | Request fields                          | Response field          |
| -------------------------------------- | --------------------------------------- | ----------------------- |
| `websocket-open`                       | `url: string`, `name: option<string>`   | `connection-id: string` |
| `websocket-send`                       | `connection-id: string`, `text: string` | `sent: bool`            |
| `websocket-close`                      | `connection-id: string`                 | `closed: bool`          |

Core keeps each connection open after the invocation returns. Within an
extension and owner, concurrent opens with the same name and URL share a
connection ID. Reusing a live name for a different URL fails. Unnamed opens
create separate connections.

The callback receives one JSON object per event. A text message has this shape.

```json
{"type": "message", "connectionId": "…", "text": "hello"}
```

Messages arrive in order per connection. When all WASM invocation slots are
busy, the listener holds one message and waits before reading the next. The
callback runs with the original owner's current background permissions and
receives no login token. A close event carries `type: "closed"`, `connectionId`,
numeric `code`, and `reason`.
A binary message closes the socket with code 1003. The extension decides
whether to reconnect. A pending close event holds the socket's quota slot
until the callback can run, so the callback can use that slot to reconnect.

Each user gets four open or connecting sockets per extension by default. User
actions and user schedules share that quota. All extension-wide jobs share
one separate quota. Administrators can change the limit in **WASM Limit Config**.
As with other runtime limits, zero removes the cap. Connections are local to
the LNbits process and close on disablement or shutdown.

Sources: [HTTP client](../lnbits/core/wasm_ext/client/http.py),
[extension API client](../lnbits/core/wasm_ext/client/extensions.py),
[websocket channels and limits](../lnbits/core/wasm_ext/api/websockets.py),
[outbound connections](../lnbits/core/wasm_ext/api/outbound_websockets.py),
[parent bridge](../lnbits/static/js/wasm-extension-component.js).

### Internal WebSockets

Use an internal connection to exchange text with a WASM extension running in the
same LNbits process. The caller declares its supported extension IDs in its
manifest and supplies an `events.onWebSocket` export.

```json
{"id": "websocket.connect_internal", "policies": [{"id": "multirelay"}]}
```

Select individual targets during installation or later in **Manage → Permissions**.
The administrator can select only declared IDs. An empty selection denies all
internal opens. The target needs its normal `websocket.listen` grant and
`events.onWebSocketClient` handler. It makes the admission decision. No additional
per-caller grant, network URL, login token or API key is involved.

Import this function on `lnbits:extension/host` alongside the ordinary send and
close imports. The TypeScript SDK exposes it as `websocket.openInternal`.

```wit
record internal-request {
    extension-id: string,
    name: option<string>,
}
record internal-response {
    connection-id: option<string>,
    error: option<string>,
}
websocket-open-internal: func(request: internal-request) -> internal-response;
```

```ts
const {connectionId, error} = await sdk.websocket.openInternal({
  extensionId: 'multirelay',
  name: 'merchant-123'
})
if (connectionId) await sdk.websocket.send({connectionId, text})
```

A successful open reserves both quotas and returns a connection ID **before
admission**. On failure the ID is absent. The error is `unauthorized` for a
missing caller grant or owner access, `unavailable` for a missing, inactive or
unapproved listener, `limit` for either socket quota or `conflict` for a reused
name with a different destination. The host checks authorization before
looking up the target. Invalid invocation contexts still raise a host error.

Caller ownership, names, quotas and callbacks follow the outbound rules above.
User routes, user schedules and user-owned socket callbacks share the user's
connections. Admin routes, shared schedules and extension-owned callbacks use
the extension's connections. Public routes, invoice events and handshakes
cannot open or manage these connections. Self-connections are forbidden.

The receiver gets the [usual client events](#serving-websocket-clients) with
`token: null` during admission and after acceptance. Only internal events have a
top-level `internalExtensionId` supplied by core. The `connected` event also
contains `internalSessionId`, an opaque identifier for the receiving extension's
current listener lifetime. It changes on restart, upgrade or listen revocation.
Use a changed value to invalidate persisted client IDs.
Treat all frame text as untrusted. The receiver uses its own extension storage
and never acquires the caller's user identity or wallet access.

Each direction has an ordered queue of 32 text frames. Sends enqueue without
waiting for another guest. Oversize frames fail the send. Filling the queue
and sending another frame closes the link with code 1013. In that case
`send_client` returns `sent: false` so other clients can continue receiving.
Normal invocation byte limits and the inbound client rate limit apply.
Queued messages wait for admission and available execution capacity. The
handshake times out after ten seconds. A rejected handshake produces an
outbound `closed` event with code 1008. A failed callback closes the link with 1011. Closing discards undelivered frames, so use application acknowledgments
and idempotent retries for important messages.

Revoking a target disconnects that target's connections. Disabling, removing
or upgrading either extension or shutting down LNbits also ends the link.
Callbacks require current grants, so cleanup must tolerate a missing close
event. Closing an ID that no longer exists returns `closed: false` for both
internal and external sockets. Live IDs still require the appropriate grant
and the original owner. Use a scheduled named open to re-establish connections
and subscriptions after a restart.
External WSS connections retain their independent grant, TLS and destination
validation.

### Serving WebSocket clients

An admin-only extension can request the Medium-risk `websocket.listen` permission
and declare an event export in `events.onWebSocketClient`. An instance Admin
grants the permission at installation or in extension settings. Clients connect
to `/api/v1/ext/{extension_id}` or `/api/v1/ext/{extension_id}/{token}`.
The guest decides which endpoints to enable and how to issue and revoke tokens.

The handler receives these events in order for each connection:

| Type        | Payload in addition to `type` and `connectionId` | Handler behavior                                                                                                                            |
| ----------- | ------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `connect`   | `token` (path segment or null)                   | Read admission settings and return exactly `{"accept":true}` to allow the upgrade. Exceptions, missing decisions, and other values deny it. |
| `connected` | `token` (path segment or null)                   | Associate the accepted connection with the client or its subscriptions.                                                                     |
| `message`   | `text`                                           | Process one UTF-8 text frame.                                                                                                               |
| `closed`    | `code`                                           | Release the client's subscription state. Disconnect callbacks require the extension and its grant to remain active.                         |

Callbacks use the extension-wide storage owner. During admission, the only
grant available is `ext.storage.read`, if approved. After acceptance, callbacks
can also use shared upstream sockets with a separate `websocket.connect` grant.
Extension-owned handlers can import `websocket-send-client` with
`{connection-id, text}` or `websocket-close-client` with `{connection-id}`.
Client IDs are process-local. Revoking the listen grant closes connected clients.
Guest code can use the close import to disconnect a client when revoking its token.

The configured WebSocket limit (default four) caps pending and accepted inbound
connections per extension independently of outbound sockets. Each client can send
up to 60 messages per second, subject to the WASM invocation size limit.

For management pages and API routes, declare `"auth":"admin"` in `ui_routes`
or `api_routes`. Instance admins can use these routes. For an admin-only
extension, a regular user with a grant for that extension can also use them
once the extension is enabled for their account. Revoking the grant blocks
further management requests. Admin API handlers use extension-owned storage,
so admins, granted users, and socket callbacks see the same settings. The
guest receives no account token or wallet access from the route.

## Resource limits

These are current **default settings**, not values an extension can promise or
override in `config.json`. Administrators can change defaults and installed
extension overrides. Design bounded work even when a deployment relaxes limits.

| Limit                               | Default                                                        |
| ----------------------------------- | -------------------------------------------------------------- |
| Guest memory                        | 64 MiB                                                         |
| Execution budget                    | 5,000 ms and 100,000,000 fuel                                  |
| Downloaded file                     | 512 KiB maximum, also subject to the invocation response limit |
| Invocation request / response       | 1 MiB each                                                     |
| WASM stack                          | 1 MiB                                                          |
| Component resources                 | 10,000 table elements, 8 instances, 10 tables, 1 memory        |
| Concurrent invocations, per process | 16 globally; 4 per extension; 4 per user                       |
| Outbound WebSockets per extension   | 4 per user and 4 shared by extension-wide jobs                 |
| Host calls per invocation           | 1,000 total; 100 storage; 20 HTTP; 20 wallet                   |
| Outbound HTTP                       | 5,000 ms timeout; 1 MiB response                               |

The HTTP helper's fallback constants differ from the runtime's effective
defaults; the host passes the runtime values. A guest execution deadline is not
a universal wall-clock guarantee for stopping native threads or already-started
host I/O. Unfinished [storage transactions](#optional-storage-transactions) have
their own enforced deadline and automatic rollback.

Sources: [default settings](../lnbits/settings.py),
[limit resolution and monitoring](../lnbits/core/services/extensions.py),
[component execution](../lnbits/core/wasm_ext/wasm/component.py).

## Build, release, and verification

Use the chosen extension's build instructions and pinned dependencies, then
verify against the intended core version. Existing repositories demonstrate
component smoke tests, domain tests, host mocks, frontend bridge tests, and
release-package checks. Mock success alone does not verify WIT imports, host
authorization, browser CSP, or release installation.

For a new extension:

1. Check configuration, WIT, exports, routes, and permission policies against the
   current core contract. Test actual component instantiation and a host call.
2. Check owner isolation with two users, public projections, forged identifiers,
   denied permissions, and unavailable invocation contexts.
3. For payments or stateful events, check duplicates, pending/failed results,
   concurrent attempts, partial completion, and recovery. For schedules, check
   approved expressions, user/shared scope, deactivation, and missed runs.
4. Exercise the UI through the actual LNbits wrapper, including save buttons,
   asset loading, navigation, bridge errors, and CSP console messages.
5. Build and inspect the installable ZIP. Include one top-level extension
   directory containing config, the compiled module, required WIT, UI/assets,
   schema, and migrations. Exclude files the WASM installer rejects.
6. Check installation, approval, migration, activation, and update with the
   target LNbits version. Copying a folder alone does not complete this flow.

WASM extensions live under `LNBITS_WASM_EXTENSIONS_PATH`, defaulting to
`<LNBITS_DATA_FOLDER>/wasm_extensions`. They must remain outside Python-importable
extension and upgrade directories. Old examples using
`lnbits/extensions/<id>` should not be followed for this checkout.

The installer rejects `.py`, `.pyc`, `.pyo`, `.so`, and `.pyd` files anywhere in a
WASM package, including development/test helpers. A repository may contain such
tools, but its automatic GitHub source ZIP can consequently be unsuitable.
For example, the reviewed PaySplit v0.2.2 source tree includes
[`dev/test_notifications.py`](https://github.com/lnbits/paysplit/blob/ae9f3e9c9c33d0f4ab9f2fd595ce22a873498af4/dev/test_notifications.py);
packaging that file would fail this checkout's installer. Inspect the selected
release artifact rather than assuming the source archive is installable.

Registry manifests can describe repository discovery or explicit release
entries. Keep extension identity, release version, package contents, and minimum
core version consistent. A minimum-version string does not prove that an older
WIT contract or copied SDK matches a locally modified host.

Sources: [installer and archive validation](../lnbits/core/models/extensions.py),
[WASM loader](../lnbits/core/wasm_ext/wasm/loader.py),
[host tests](../tests/unit/test_wasm_extension_host_api.py),
[component tests](../tests/unit/test_wasm_extension_component.py),
[frontend contract tests](../tests/unit/test_wasm_extension_frontend.py).

## Differences from older extension documentation

| Statement or copied pattern                                         | Guidance for this checkout                                                          |
| ------------------------------------------------------------------- | ----------------------------------------------------------------------------------- |
| Websockets are unavailable, or a game is only a polling placeholder | Inspect its actual code; core supports mediated channels and several games use them |
| Mount Vue over HTML templates                                       | Use render functions or compile templates during the build                          |
| A normal submit button is sufficient                                | Validate and save through an explicit handler in the sandbox                        |
| Copy SVGs or fetch JSON from `static/`                              | The static suffix allowlist excludes both                                           |
| Install under `lnbits/extensions`                                   | Use the separate WASM directory and normal approval/registration flow               |
| Put runtime limits in extension config                              | Limits come from core settings and installed-extension overrides                    |
| Every user can save the same settings row ID                        | IDs are table-wide; generate distinct IDs                                           |
| A version field or `redeeming` flag provides a lock                 | Read and update the row inside the same explicit storage transaction                |
| A shared scheduled job can read every user's private rows           | It has a separate extension storage owner; cross-owner reads need public policies   |
| HTTP always has a 10-second / 256 KiB limit                         | Runtime defaults passed by core are 5 seconds / 1 MiB                               |

Recheck the linked core code when it changes. Update this guide when a host
capability, permission contract, sandbox policy, scheduler rule, or package
format changes; treat example READMEs as supporting material.

## Review inventory

The table records every registry entry. Where a repository has multiple entries,
the older tagged source was compared with the newest listed release. Code links
point to immutable commits. Documentation was read where present, including
Tips' `agent.md`, Forms' `AGENTS.md` and design notes, and ZapGoals' policy and test
notes. Repositories without a README were reviewed through code and configuration.

| Extension         | All listed releases                                                                                                                                                                                      | Guest      | Reviewed code / documentation                                                                                                                                                                                                                                                                                                                                                                                                         | Useful example                                                                                      |
| ----------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------- |
| battleshipswasm   | [v0.1.2](https://github.com/lnbits/battleshipswasm/tree/ac62fa9b843f4f3e5af8fffc3c3a9801c36ab1b9), [v0.1.6](https://github.com/lnbits/battleshipswasm/tree/b3eec844791624b77388c1da1d623575c4a3d819)     | JavaScript | [code](https://github.com/lnbits/battleshipswasm/blob/b3eec844791624b77388c1da1d623575c4a3d819/dev/src/index.js) · [config](https://github.com/lnbits/battleshipswasm/blob/b3eec844791624b77388c1da1d623575c4a3d819/config.json) · [README.md](https://github.com/lnbits/battleshipswasm/blob/b3eec844791624b77388c1da1d623575c4a3d819/README.md)                                                                                     | Private fleets, paid player access, action IDs, and state-version checks.                           |
| bigpayment        | [v0.1.1](https://github.com/lnbits/bigpayment/tree/d68736e60a1a122af2bea6e3eb03dd39342f4420)                                                                                                             | Rust       | [code](https://github.com/lnbits/bigpayment/blob/d68736e60a1a122af2bea6e3eb03dd39342f4420/dev/src/lib.rs) · [config](https://github.com/lnbits/bigpayment/blob/d68736e60a1a122af2bea6e3eb03dd39342f4420/config.json)                                                                                                                                                                                                                  | Authenticated wallet aggregation and outgoing payment results; partial transfers need handling.     |
| chesswasm         | [v0.1.4](https://github.com/lnbits/chesswasm/tree/f2a6c94477bc0205ff610c46c7a4ee1cc160f34c), [v0.1.7](https://github.com/lnbits/chesswasm/tree/6f0bd55f559daa1a5950a45e39aa0ca8a69c7bb1)                 | JavaScript | [code](https://github.com/lnbits/chesswasm/blob/6f0bd55f559daa1a5950a45e39aa0ca8a69c7bb1/dev/src/index.js) · [config](https://github.com/lnbits/chesswasm/blob/6f0bd55f559daa1a5950a45e39aa0ca8a69c7bb1/config.json) · [README.md](https://github.com/lnbits/chesswasm/blob/6f0bd55f559daa1a5950a45e39aa0ca8a69c7bb1/README.md)                                                                                                       | Guest-side move validation, player authorization, and duplicate-action handling.                    |
| forms             | [v0.2.5](https://github.com/bitkarrot/forms/tree/7930173bb5d3475660af502bdb936ebbd9aa4a14)                                                                                                               | Rust       | [code](https://github.com/bitkarrot/forms/blob/7930173bb5d3475660af502bdb936ebbd9aa4a14/wasm/src/lib.rs) · [config](https://github.com/bitkarrot/forms/blob/7930173bb5d3475660af502bdb936ebbd9aa4a14/config.json) · [README.md](https://github.com/bitkarrot/forms/blob/7930173bb5d3475660af502bdb936ebbd9aa4a14/README.md) · [AGENTS.md](https://github.com/bitkarrot/forms/blob/7930173bb5d3475660af502bdb936ebbd9aa4a14/AGENTS.md) | Validated free/paid submissions, invoice bindings, notifications, and precompiled Vue templates.    |
| giftcardswasm     | [v0.3.0](https://github.com/bitkarrot/giftcardswasm/tree/1fa537459e10966f1542365c49b8dfd1705cb6b4)                                                                                                       | Rust       | [code](https://github.com/bitkarrot/giftcardswasm/blob/1fa537459e10966f1542365c49b8dfd1705cb6b4/wasm/src/lib.rs) · [config](https://github.com/bitkarrot/giftcardswasm/blob/1fa537459e10966f1542365c49b8dfd1705cb6b4/config.json) · [README.md](https://github.com/bitkarrot/giftcardswasm/blob/1fa537459e10966f1542365c49b8dfd1705cb6b4/README.md)                                                                                   | Hashed claim tokens, public owner context, LNURL redemption, and explicit storage-race limitations. |
| inventorystats    | [v0.1.1](https://github.com/lnbits/inventorystats/tree/19050c29b681e051ae38224168e57242768627c8)                                                                                                         | JavaScript | [code](https://github.com/lnbits/inventorystats/blob/19050c29b681e051ae38224168e57242768627c8/dev/src/index.js) · [config](https://github.com/lnbits/inventorystats/blob/19050c29b681e051ae38224168e57242768627c8/config.json) · [README.md](https://github.com/lnbits/inventorystats/blob/19050c29b681e051ae38224168e57242768627c8/README.md)                                                                                        | Legacy Python Inventory calls require migration. See [WASM API calls](#calling-another-wasm-api).   |
| lnq1              | [v0.1.4](https://github.com/lnbits/lnq1/tree/f6a4a46204aa639a345b60f029ba5ce01d8150be), [v0.1.5](https://github.com/lnbits/lnq1/tree/22775d1fcbd8d00cda8a5bd6473b2ab14e4cba11)                           | JavaScript | [code](https://github.com/lnbits/lnq1/blob/22775d1fcbd8d00cda8a5bd6473b2ab14e4cba11/dev/src/index.js) · [config](https://github.com/lnbits/lnq1/blob/22775d1fcbd8d00cda8a5bd6473b2ab14e4cba11/config.json) · [README.md](https://github.com/lnbits/lnq1/blob/22775d1fcbd8d00cda8a5bd6473b2ab14e4cba11/README.md)                                                                                                                      | Browser game integration, player presence, paid gameplay, and parent-bridge channels.               |
| paysplit          | [v0.1.1](https://github.com/lnbits/paysplit/tree/092e8995a2c552612c764e2219f39340e927e648), [v0.2.2](https://github.com/lnbits/paysplit/tree/ae9f3e9c9c33d0f4ab9f2fd595ce22a873498af4)                   | C          | [code](https://github.com/lnbits/paysplit/blob/ae9f3e9c9c33d0f4ab9f2fd595ce22a873498af4/dev/src/paysplit.c) · [config](https://github.com/lnbits/paysplit/blob/ae9f3e9c9c33d0f4ab9f2fd595ce22a873498af4/config.json)                                                                                                                                                                                                                  | Watched wallet events, background LNURL splits, and user notifications.                             |
| pingpong          | [v0.1.1](https://github.com/lnbits/pingpong/tree/6f1f013c62214823e90f870ab6a221348b06d403)                                                                                                               | JavaScript | [code](https://github.com/lnbits/pingpong/blob/6f1f013c62214823e90f870ab6a221348b06d403/dev/src/index.js) · [config](https://github.com/lnbits/pingpong/blob/6f1f013c62214823e90f870ab6a221348b06d403/config.json)                                                                                                                                                                                                                    | Token-authorized public games, invoices, and winner payouts.                                        |
| poker             | [v0.1.2](https://github.com/lnbits/poker/tree/8bbaf5f035268339ff9ac12a8f4cffebf5ba0f7d)                                                                                                                  | JavaScript | [code](https://github.com/lnbits/poker/blob/8bbaf5f035268339ff9ac12a8f4cffebf5ba0f7d/dev/src/index.js) · [config](https://github.com/lnbits/poker/blob/8bbaf5f035268339ff9ac12a8f4cffebf5ba0f7d/config.json) · [README.md](https://github.com/lnbits/poker/blob/8bbaf5f035268339ff9ac12a8f4cffebf5ba0f7d/README.md)                                                                                                                   | Persistent rounds, private hand projections, and payout tracking.                                   |
| popmenu           | [v0.1.0](https://github.com/lnbits/popmenu/tree/42638e8df2efbe3ed4ae17d9030c97b455691c3b)                                                                                                                | JavaScript | [code](https://github.com/lnbits/popmenu/blob/42638e8df2efbe3ed4ae17d9030c97b455691c3b/dev/src/domain.js) · [config](https://github.com/lnbits/popmenu/blob/42638e8df2efbe3ed4ae17d9030c97b455691c3b/config.json) · [README.md](https://github.com/lnbits/popmenu/blob/42638e8df2efbe3ed4ae17d9030c97b455691c3b/README.md)                                                                                                            | Menus, order/payment state, decimal calculations, and separate domain/host/component tests.         |
| satoshisplacewasm | [v0.1.4](https://github.com/lnbits/satoshisplacewasm/tree/971ab69589372d8d47de9a6399c07a7096bdf4e3)                                                                                                      | JavaScript | [code](https://github.com/lnbits/satoshisplacewasm/blob/971ab69589372d8d47de9a6399c07a7096bdf4e3/dev/src/index.js) · [config](https://github.com/lnbits/satoshisplacewasm/blob/971ab69589372d8d47de9a6399c07a7096bdf4e3/config.json) · [README.md](https://github.com/lnbits/satoshisplacewasm/blob/971ab69589372d8d47de9a6399c07a7096bdf4e3/README.md)                                                                               | Paid pixel updates, compact invoice metadata, and public canvas data.                               |
| streetfighterwasm | [v0.1.5](https://github.com/lnbits/streetfighterwasm/tree/62eede95d2287d4aa16eb7580c8d69c7cf5f8e89), [v0.1.6](https://github.com/lnbits/streetfighterwasm/tree/2355a203013ba6b6d25ec7b97e5555a0a9f3c277) | JavaScript | [code](https://github.com/lnbits/streetfighterwasm/blob/2355a203013ba6b6d25ec7b97e5555a0a9f3c277/dev/src/index.js) · [config](https://github.com/lnbits/streetfighterwasm/blob/2355a203013ba6b6d25ec7b97e5555a0a9f3c277/config.json) · [README.md](https://github.com/lnbits/streetfighterwasm/blob/2355a203013ba6b6d25ec7b97e5555a0a9f3c277/README.md)                                                                               | Canvas game, player-token checks, live input/state messaging, and paid matches.                     |
| supportchat       | [v0.2.2](https://github.com/lnbits/supportchat/tree/b0abb1986117ada2a6c31e64627de6a67c7e2b32)                                                                                                            | JavaScript | [code](https://github.com/lnbits/supportchat/blob/b0abb1986117ada2a6c31e64627de6a67c7e2b32/dev/src/index.js) · [config](https://github.com/lnbits/supportchat/blob/b0abb1986117ada2a6c31e64627de6a67c7e2b32/config.json)                                                                                                                                                                                                              | Public append policies, source-scoped conversations, widgets, and live messages.                    |
| tips              | [v0.1.4](https://github.com/lnbits/tips/tree/c7195fbd203c1eb207dd974087b53b20c4596317)                                                                                                                   | JavaScript | [code](https://github.com/lnbits/tips/blob/c7195fbd203c1eb207dd974087b53b20c4596317/dev/src/index.js) · [config](https://github.com/lnbits/tips/blob/c7195fbd203c1eb207dd974087b53b20c4596317/config.json) · [README.md](https://github.com/lnbits/tips/blob/c7195fbd203c1eb207dd974087b53b20c4596317/README.md) · [agent.md](https://github.com/lnbits/tips/blob/c7195fbd203c1eb207dd974087b53b20c4596317/agent.md)                  | Public tip jars, source-bound invoices, declarative migrations, and detailed authoring notes.       |
| zapgoalswasm      | [v0.5.2](https://github.com/bitkarrot/zapgoalswasm/tree/052a7299b5693a7e60afb39043caff0e01d146ba)                                                                                                        | Rust       | [code](https://github.com/bitkarrot/zapgoalswasm/blob/052a7299b5693a7e60afb39043caff0e01d146ba/wasm/src/lib.rs) · [config](https://github.com/bitkarrot/zapgoalswasm/blob/052a7299b5693a7e60afb39043caff0e01d146ba/config.json) · [README.md](https://github.com/bitkarrot/zapgoalswasm/blob/052a7299b5693a7e60afb39043caff0e01d146ba/README.md)                                                                                      | Verified immutable payment receipts, recurring-goal projections, sweeps, and precompiled UI.        |

The older Chess, Battleships, StreetFighter, and LNQ1 entries illustrate the
fixed-settings-ID problem; their newer listed releases generate distinct IDs.
Chess and Battleships also add action IDs/state versions, and PaySplit adds
notification support. Those changes do not supply an atomic storage primitive.

These examples demonstrate possibilities, not guarantees of production safety.
For example, GiftCards explicitly discusses the lack of compare-and-set around
redemption, and multi-wallet or multi-recipient payments can partially complete.
None of the registry examples is the specification for the scheduler or a missing
host capability; use this checkout's core implementation and tests for those.
