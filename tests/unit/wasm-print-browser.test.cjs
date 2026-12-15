const assert = require('node:assert/strict')
const {test} = require('node:test')
const {chromium} = require('@playwright/test')

test('print sanitizer preserves layout and embedded images without loading remote content', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const requests = []
  await page.route('**/*', route => {
    requests.push(route.request().url())
    return route.abort()
  })
  await page.addScriptTag({path: 'lnbits/static/vendor/purify.js'})
  await page.addScriptTag({
    path: 'lnbits/static/js/wasm-extension-component.js'
  })
  const result = await page.evaluate(async () => {
    const instance = {
      ...window.WasmExtensionComponent.methods,
      bridge: {extensionId: 'demo'},
      confirmDocumentAction: async () => true
    }
    const png = document.createElement('canvas').toDataURL()
    const url = 'https://example.invalid/blocked'
    const rejected = []
    for (const html of [
      '<script>bad()</script>',
      `<img src="${url}">`,
      '<img src="data:image/svg+xml;base64,AAAA">',
      `<img src="${png}">`.repeat(51)
    ]) {
      try {
        instance.sanitizePrintHtml(html)
      } catch {
        rejected.push(html)
      }
    }
    const append = document.body.appendChild.bind(document.body)
    let preview
    document.body.appendChild = frame => {
      append(frame)
      frame.contentWindow.print = () => {
        const doc = frame.contentDocument
        preview = {
          sandbox: frame.getAttribute('sandbox'),
          policy: doc.querySelector('meta').content,
          tags: Array.from(doc.body.querySelectorAll('*'), el => el.tagName),
          text: doc.querySelector('td').textContent,
          style: doc.querySelector('td').style.cssText,
          image: doc.images[0].getAttributeNames(),
          imageWidth: doc.images[0].naturalWidth
        }
      }
      return frame
    }
    await instance.printExtensionDocument({
      html: `<style>@import "${url}";</style><script>bad()</script>
        <meta http-equiv="refresh" content="0;url=${url}"><base href="${url}">
        <iframe src="${url}"></iframe><form action="${url}"><input></form>
        <svg><image href="${url}"/></svg><a href="${url}"></a>
        <table><tr><td style="text-align:right;break-inside:avoid;background-image:url(${url});--bad:url(${url})">A &amp; B</td></tr></table>
        <img src="${png}" srcset="${url}" onload="bad()">`
    })
    return {rejected: rejected.length, ...preview}
  })
  assert.equal(result.rejected, 4)
  assert.equal(result.sandbox, 'allow-same-origin allow-modals')
  assert.match(result.policy, /default-src 'none'/)
  assert.deepEqual(result.tags, ['TABLE', 'TBODY', 'TR', 'TD', 'IMG'])
  assert.deepEqual(result.image, ['src'])
  assert.ok(result.imageWidth > 0)
  assert.equal(result.text, 'A & B')
  assert.match(result.style, /text-align: right/)
  assert.match(result.style, /break-inside: avoid/)
  assert.doesNotMatch(result.style, /url|--bad/)
  assert.deepEqual(requests, [])
})
