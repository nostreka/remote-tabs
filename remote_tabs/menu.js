// SPDX-License-Identifier: MPL-2.0
// What a secondary click found. The person's own screen draws the menu, unless
// the page shows one of its own.
const secure = url => (typeof url === 'string' && url.startsWith('https://') ? url.slice(0, 2048) : '')
const imageAt = (x, v) =>
  [at(x, v), ...document.elementsFromPoint(x, v)].find(
    el => el?.localName === 'img' && el.currentSrc && el.naturalWidth
  )

function menu({ x, v }) {
  const target = hit(x, v)
  let own = false
  const decided = event => (own = event.defaultPreventedByContent)
  window.addEventListener('contextmenu', decided, { mozSystemGroup: true })
  mouse('mousedown', x, v, 2, 1, 2)
  mouse('contextmenu', x, v, 0, 1, 2)
  mouse('mouseup', x, v, 0, 1, 2)
  window.removeEventListener('contextmenu', decided, { mozSystemGroup: true })
  if (own) return { handled: true }
  if (target.blocked) return { menu: {} }
  const image = imageAt(x, v)
  offered = image && { el: image, request: shownBy(image) }
  return {
    menu: {
      id: target.id,
      link: target.url,
      ...(image && { image: { id: identity(image), url: secure(image.currentSrc) } }),
    },
  }
}

const extensions = {
  'image/jpeg': ['jpg', 'jpeg'],
  'image/png': ['png'],
  'image/gif': ['gif'],
  'image/webp': ['webp'],
  'image/avif': ['avif'],
  'image/jxl': ['jxl'],
  'image/svg+xml': ['svg'],
  'image/bmp': ['bmp'],
  'image/x-icon': ['ico'],
}
function fileName(url, type) {
  let name = ''
  try {
    if (/^https?:/.test(url)) name = decodeURIComponent(new URL(url).pathname.split('/').pop())
  } catch {}
  name = name.replace(/[^\p{L}\p{N} ._()-]+/gu, '_').replace(/^\.+/, '')
  const [, stem, extension] = name.match(/^(.*?)(?:\.([a-z0-9]{1,5}))?$/i)
  const fits = extensions[type].find(known => known === extension?.toLowerCase())
  return (stem.slice(-100) || 'image') + '.' + (fits || extensions[type][0])
}

// The image that the last menu offered, as the page showed it then.
let offered = null
const shownBy = el => el.getRequest(Ci.nsIImageLoadingContent.CURRENT_REQUEST)

function original(el, url) {
  const { NetUtil } = ChromeUtils.importESModule('resource://gre/modules/NetUtil.sys.mjs')
  const channel = NetUtil.newChannel({
    uri: url,
    loadingNode: el,
    securityFlags: Ci.nsILoadInfo.SEC_ALLOW_CROSS_ORIGIN_SEC_CONTEXT_IS_NULL,
    contentPolicyType: Ci.nsIContentPolicy.TYPE_INTERNAL_IMAGE,
  })
  channel.loadFlags |= Ci.nsIRequest.LOAD_FROM_CACHE | Ci.nsICachingChannel.LOAD_ONLY_FROM_CACHE
  return new Promise(resolve =>
    NetUtil.asyncFetch(channel, (stream, status) => resolve(Components.isSuccessCode(status) ? stream : null))
  )
}

// Never loads anything again: a second answer could be another picture.
async function image({ id }) {
  if (!offered || identity(offered.el) !== id || shownBy(offered.el) !== offered.request) return { refused: 'moved' }
  const { el, request } = offered
  const url = el.currentSrc
  let type = request.mimeType
  let stream = extensions[type] && (await original(el, url))
  if (!stream) {
    type = 'image/png'
    const tools = Cc['@mozilla.org/image/tools;1'].getService(Ci.imgITools)
    stream = tools.encodeImage(request.image, type)
  }
  const size = stream.available()
  if (!size || size > 16 * 1024 * 1024) return { refused: 'image' }
  const { NetUtil } = ChromeUtils.importESModule('resource://gre/modules/NetUtil.sys.mjs')
  const bytes = NetUtil.readInputStream(stream, size)
  return {
    image: { name: fileName(url, type), type, data: ChromeUtils.base64URLEncode(bytes, { pad: true }) },
  }
}
