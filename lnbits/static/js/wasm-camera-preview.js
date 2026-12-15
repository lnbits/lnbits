// Static overlays only need the standard connection handshake.
window.parent.postMessage(
  {type: 'lnbits-extension:connect', id: 'camera-preview'},
  new URL(window.location.href).origin,
  [new MessageChannel().port2]
)
