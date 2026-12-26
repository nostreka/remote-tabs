// SPDX-License-Identifier: MPL-2.0
// Let the viewer play CSS animations of transform and opacity by itself. It gets
// a picture of the element and numbers. The host masks the element in its own
// pictures, so whatever differs between two of them is a change of the page.
const { remoteTabs: motion } = Cu.getGlobalForObject(Services)
// A viewer that cannot play, or an agent, gets the page as it is for this long.
const PLAIN_MS = 3000
const PLAYED = 8
// Measuring takes a while. On a page that never rests it may use this share of
// the time after a burst. Then the page is shown as it is for a while.
const SHARE = 0.25
const BURST_MS = 500
const MARGIN = 24
const CODES = { translate: 1, scale: 2, rotate: 3, turn: 4, skew: 5, matrix: 6 }
const IDENTITY = { 1: [0, 0], 2: [1, 1], 3: [0], 4: [0, 0, 0], 5: [0, 0], 6: [1, 0, 0, 1, 0, 0] }
const DIRECTIONS = ['normal', 'reverse', 'alternate', 'alternate-reverse']
const JUMPS = { 'jump-start': 0, start: 0, 'jump-end': 1, end: 1, 'jump-none': 2, 'jump-both': 3 }
const EASES = {
  linear: [0],
  ease: [1, 0.25, 0.1, 0.25, 1],
  'ease-in': [1, 0.42, 0, 1, 1],
  'ease-out': [1, 0, 0, 0.58, 1],
  'ease-in-out': [1, 0.42, 0, 0.58, 1],
}

function path(el) {
  const steps = []
  for (let n = el; n !== document.documentElement; n = n.parentElement) {
    let i = 1
    for (let prev = n.previousElementSibling; prev; prev = prev.previousElementSibling) i++
    steps.unshift(':nth-child(' + i + ')')
  }
  return ':root > ' + steps.join(' > ')
}

function easingNumbers(text) {
  if (EASES[text]) return EASES[text]
  const [, name, list] = /^(cubic-bezier|steps)\((.*)\)$/.exec(text) || []
  const parts = list?.split(',').map(s => s.trim())
  if (name === 'cubic-bezier') return [1, ...parts.map(Number)]
  if (name === 'steps') return [2, Number(parts[0]), JUMPS[parts[1] ?? 'end'] ?? NaN]
  return null
}

function transformNumbers(text, width, height) {
  if (text === 'none') return []
  const ops = []
  const rest = text.replace(/([a-z0-9]+)\(([^()]*)\)\s*/gi, (_, name, list) => {
    const args = list.split(',').map(s => s.trim())
    const plain = s => (/^[-+.\de]+$/i.test(s) ? Number(s) : NaN)
    const length = (s = '0', full = NaN) =>
      s === '0' ? 0 : s.endsWith('px') ? plain(s.slice(0, -2)) : s.endsWith('%') ? (plain(s.slice(0, -1)) * full) / 100 : NaN
    const angle = (s = '0') => {
      const [, value, unit] = /^(.*?)(deg|grad|rad|turn)$/.exec(s) || [0, s === '0' ? s : '', 'deg']
      return value === '' ? NaN : plain(value) * { deg: 1, grad: 0.9, rad: 180 / Math.PI, turn: 360 }[unit]
    }
    const [a, b, c] = args
    // The depth only matters with perspective, which is left out below.
    const op = {
      translate: () => [CODES.translate, length(a, width), length(b, height)],
      translatex: () => [CODES.translate, length(a, width), 0],
      translatey: () => [CODES.translate, 0, length(a, height)],
      translate3d: () => [CODES.translate, length(a, width), length(b, height) + (length(c) && NaN)],
      translatez: () => [CODES.translate, 0, length(a) && NaN],
      scale: () => [CODES.scale, plain(a), plain(b ?? a)],
      scalex: () => [CODES.scale, plain(a), 1],
      scaley: () => [CODES.scale, 1, plain(a)],
      scale3d: () => [CODES.scale, plain(a), plain(b) + (plain(c) === 1 ? 0 : NaN)],
      rotate: () => [CODES.rotate, angle(a)],
      rotatez: () => [CODES.rotate, angle(a)],
      rotatex: () => [CODES.turn, 1, 0, angle(a)],
      rotatey: () => [CODES.turn, 0, 1, angle(a)],
      skew: () => [CODES.skew, angle(a), angle(b)],
      skewx: () => [CODES.skew, angle(a), 0],
      skewy: () => [CODES.skew, 0, angle(a)],
      matrix: () => [CODES.matrix, ...args.map(plain)],
    }[name.toLowerCase()]?.()
    ops.push(op ?? [NaN])
    return ''
  })
  return rest.trim() || ops.length > 8 || ops.some(op => !op.every(Number.isFinite)) ? null : ops
}

// Everything the element can touch on its way, and how much it grows. Null if
// that is not certain. Each step widens a box around the origin.
function reach(frames, [x, y, w, h], [ox, oy]) {
  let box = [x - ox, x + w - ox, y - oy, y + h - oy]
  let grown = 1
  const lists = frames.map(f => f[3]).filter(Boolean)
  const shape = lists.find(ops => ops.length) || []
  // A curve can overshoot both of its ends.
  const over = Math.max(0, ...frames.map(({ 1: e }) => (e[0] === 1 ? Math.max(-e[2], -e[4], e[2] - 1, e[4] - 1) : 0)))
  const spread = ([a, b], [c, d]) => [Math.min(a * c, a * d, b * c, b * d), Math.max(a * c, a * d, b * c, b * d)]
  for (let i = shape.length - 1; i >= 0; i--) {
    const [code] = shape[i]
    const steps = []
    for (const ops of lists) {
      if (ops.length && (ops.length !== shape.length || ops[i][0] !== code)) return null
      steps.push(ops.length ? ops[i].slice(1) : IDENTITY[code])
    }
    const ranges = steps[0].map((_, n) => {
      const low = Math.min(...steps.map(s => s[n])), high = Math.max(...steps.map(s => s[n]))
      return [low - (high - low) * over, high + (high - low) * over]
    })
    const fixed = ranges.every(([a, b]) => a === b)
    const [l, r, t, b] = box
    if (code === CODES.translate) box = [l + ranges[0][0], r + ranges[0][1], t + ranges[1][0], b + ranges[1][1]]
    else if (code === CODES.scale) {
      box = [...spread([l, r], ranges[0]), ...spread([t, b], ranges[1])]
      grown *= Math.max(...ranges.flat().map(Math.abs))
    } else if (code === CODES.turn) {
      // Only one step may leave the plane, and only around one axis.
      if (shape.filter(op => op[0] === code).length > 1) return null
      const axes = lists.filter(ops => ops.length).map(ops => ops[i][1])
      if (axes.some(axis => axis !== axes[0])) return null
      const wide = Math.max(Math.abs(l), Math.abs(r)), tall = Math.max(Math.abs(t), Math.abs(b))
      box = axes[0] ? [l, r, -tall, tall] : [-wide, wide, t, b]
    } else if (code === CODES.rotate && !fixed) {
      const far = Math.hypot(Math.max(Math.abs(l), Math.abs(r)), Math.max(Math.abs(t), Math.abs(b)))
      box = [-far, far, -far, far]
    } else {
      if (!fixed) return null
      const [v] = steps
      const rad = v.map(n => (n * Math.PI) / 180)
      const m =
        code === CODES.matrix ? v
        : code === CODES.skew ? [1, Math.tan(rad[1]), Math.tan(rad[0]), 1, 0, 0]
        : [Math.cos(rad[0]), Math.sin(rad[0]), -Math.sin(rad[0]), Math.cos(rad[0]), 0, 0]
      const xs = [], ys = []
      for (const px of [l, r]) for (const py of [t, b]) {
        xs.push(m[0] * px + m[2] * py + m[4])
        ys.push(m[1] * px + m[3] * py + m[5])
      }
      box = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)]
      grown *= Math.max(1, Math.hypot(m[0], m[1]), Math.hypot(m[2], m[3]))
    }
  }
  return { box: outward([box[0] + ox, box[2] + oy, box[1] + ox, box[3] + oy]), grown }
}
const outward = ([l, t, r, b]) => [Math.floor(l) - 1, Math.floor(t) - 1, Math.ceil(r) + 1, Math.ceil(b) + 1]
const common = (a, b) => [Math.max(a[0], b[0]), Math.max(a[1], b[1]), Math.min(a[2], b[2]), Math.min(a[3], b[3])]
const area = ([l, t, r, b]) => Math.max(0, r - l) * Math.max(0, b - t)

function draw([l, t, r, b], scale) {
  const canvas = document.createElementNS('http://www.w3.org/1999/xhtml', 'canvas')
  canvas.width = Math.round((r - l) * scale)
  canvas.height = Math.round((b - t) * scale)
  const ctx = canvas.getContext('2d', { alpha: false, willReadFrequently: true })
  ctx.scale(scale, scale)
  ctx.drawWindow(window, l + scrollX, t + scrollY, r - l, b - t, 'white')
  return ctx.getImageData(0, 0, canvas.width, canvas.height)
}
// Reading each byte through the wrapper of the page would take far longer.
const bytes = image => Cu.waiveXrays(image).data

// drawWindow is synchronous. The rule is gone before scripts or events can run.
function styled(css, work) {
  const uri = 'data:text/css,' + encodeURIComponent(css)
  utils.loadSheetUsingURIString(uri, utils.USER_SHEET)
  try {
    return work()
  } finally {
    utils.removeSheetUsingURIString(uri, utils.USER_SHEET)
  }
}

// The element in its resting place, above a plane of one colour that hides
// everything below it. Only the element itself gets another style.
function plane({ selector, style, moves }, colour, solid = '') {
  const layers = style.backgroundImage === 'none' ? 0 : style.backgroundImage.match(/(?:url|gradient|image-set|element|image)\(/g).length
  const own = layers ? style.backgroundImage + ',' : ''
  const list = (name, last) => (layers ? style[name] + ',' : '') + last
  // A smoothed corner lets a little through where the box meets its shadow.
  const shadows = Array(solid ? 1 : 8).fill(`0 0 0 ${2 * (innerWidth + innerHeight)}px ${colour}`).join()
  const flat = c => `linear-gradient(${c},${c})`
  return `${selector}{mask-image:none!important;opacity:1!important;${moves ? 'transform:matrix(1,0,0,1,0,0)!important;' : ''}
    background-image:${own}${flat(style.backgroundColor)},${flat(colour)}!important;
    background-position:${list('backgroundPosition', '0 0,0 0')}!important;
    background-size:${list('backgroundSize', 'auto,auto')}!important;
    background-repeat:${list('backgroundRepeat', 'repeat,repeat')}!important;
    background-origin:${list('backgroundOrigin', 'border-box,border-box')}!important;
    background-clip:${layers ? style.backgroundClip + ',' : ''}${style.backgroundClip.split(',').at(-1)},border-box!important;
    box-shadow:${style.boxShadow === 'none' ? '' : style.boxShadow + ','}${shadows}!important;
    ${solid && `border-radius:0!important;filter:${solid}!important`}}`
}
const BLACK = 'rgb(0,0,0)',
  WHITE = 'rgb(255,255,255)'
const DARK = 'brightness(0)',
  LIGHT = 'brightness(0) invert(1)'

// The boxes of the element and everything in it, with text and generated ones.
function boxes(el) {
  const text = document.createRange()
  text.selectNodeContents(el)
  const found = [...text.getClientRects()]
  for (const node of [el, ...el.querySelectorAll('*')]) {
    found.push(node.getBoundingClientRect())
    for (const child of InspectorUtils.getChildrenForNode(node, true, false))
      if (child.nodeName.startsWith('_moz_generated')) found.push(child.getBoundingClientRect())
  }
  return found.filter(r => r.width && r.height)
}

// Whether a scrolled area could end sooner without the element where it is now.
// Firefox would then scroll it back while the element is measured.
function holds(scroller, found) {
  if (!scroller.scrollTop && !scroller.scrollLeft) return false
  const r = scroller === root ? { left: 0, top: 0 } : scroller.getBoundingClientRect()
  const x = scroller.scrollLeft - r.left - (scroller === root ? 0 : scroller.clientLeft),
    y = scroller.scrollTop - r.top - (scroller === root ? 0 : scroller.clientTop)
  return scroller.scrollLeft < 0 || found.some(b => b.right + x >= scroller.scrollWidth - 1 || b.bottom + y >= scroller.scrollHeight - 1)
}

// The element that holds this one on the page, also in a closed shadow root.
function around(el) {
  const node = el.flattenedTreeParentNode
  return node?.nodeType === 1 ? node : null
}

// Do the work for one element. If something scrolled after all, put it back in
// the same task and never measure this element again.
function unmoved(el, work) {
  const places = []
  for (let n = around(el); n; n = around(n))
    if (n.scrollTop || n.scrollLeft) places.push([n, n.scrollTop, n.scrollLeft])
  const result = work()
  root.getBoundingClientRect()
  for (const [n, top, left] of places) {
    if (n.scrollTop === top && n.scrollLeft === left) continue
    n.scrollTo({ top, left, behavior: 'instant' })
    store.restless.add(el)
  }
  return result && !store.restless.has(el)
}

function candidate(anim, all) {
  const el = anim.effect?.target
  if (store.restless.has(el)) return null
  if (!(anim instanceof window.CSSAnimation) || !el?.isConnected || anim.effect.pseudoElement) return null
  if (el.getRootNode() !== document || el === document.documentElement || el === document.body) return null
  if (!(el instanceof window.HTMLElement || (el.localName === 'svg' && !el.ownerSVGElement))) return null
  if (all.some(a => a !== anim && a.effect?.target && (el.contains(a.effect.target) || a.effect.target.contains(el)))) return null
  if (el.getAnimations().length !== 1 || anim.effect.composite !== 'replace' || anim.startTime === null) return null
  if (el.querySelector('iframe,embed,object') || el.querySelectorAll('*').length > 64) return null
  const timing = anim.effect.getComputedTiming()
  const { duration, delay, endDelay, iterations, iterationStart, progress } = timing
  const frames = anim.effect.getKeyframes()
  const easing = easingNumbers(timing.easing)
  if (progress === null || frames.length < 2 || frames.length > 32 || easing?.[0] !== 0) return null
  const known = new Set(['offset', 'computedOffset', 'easing', 'composite', 'transform', 'opacity', 'simulateComputeValuesFailure'])
  if (frames.some(f => Object.keys(f).some(k => !known.has(k)) || !['auto', 'replace'].includes(f.composite))) return null
  const moves = frames.some(f => f.transform !== undefined)
  const style = getComputedStyle(el)
  // Measuring the element would start its transitions.
  if (style.transitionDuration.split(', ').some(t => t !== '0s')) return null
  // These rules win over the animation.
  const rules = [el.style, ...InspectorUtils.getMatchingCSSRules(el).map(rule => rule.style)]
  if (rules.some(s => s?.getPropertyPriority('transform') || s?.getPropertyPriority('opacity'))) return null
  // Its own numbers mean something else then.
  if (el.currentCSSZoom !== 1 || !['view-box', 'border-box'].includes(style.transformBox)) return null
  if (style.animationComposition.split(', ').some(c => c !== 'replace')) return null
  const none = (s, ...names) => names.every(name => s[name] === 'none')
  if (!none(style, 'translate', 'scale', 'rotate', 'offsetPath', 'filter', 'backdropFilter', 'clipPath', 'perspective')) return null
  if (style.mixBlendMode !== 'normal' || style.visibility !== 'visible' || style.display === 'inline' || style.display === 'contents') return null
  if (style.backgroundClip.includes('text') || style.backgroundAttachment.includes('fixed') || style.backfaceVisibility !== 'visible') return null
  if (style.maskImage !== 'none') return null
  // The filter in clear() would give these another parent for their position.
  if (!moves && style.transform === 'none' && Array.prototype.some.call(el.querySelectorAll('*'), n =>
    ['absolute', 'fixed'].includes(getComputedStyle(n).position))) return null
  const found = boxes(el)
  if (holds(root, found)) return null
  let clip = [0, 0, innerWidth, innerHeight]
  for (let n = el; n && n !== document.documentElement; n = around(n)) {
    const s = n === el ? style : getComputedStyle(n)
    if (['fixed', 'sticky'].includes(s.position)) return null
    if (n === el) continue
    if (!none(s, 'transform', 'translate', 'scale', 'rotate', 'offsetPath', 'filter', 'clipPath', 'maskImage', 'perspective')) return null
    if (s.opacity !== '1' || s.mixBlendMode !== 'normal') return null
    if (holds(n, found)) return null
    // The body usually lends its overflow to the page.
    const lent = n === document.body && getComputedStyle(document.documentElement).overflowX === 'visible'
    if (lent || (s.overflowX === 'visible' && s.overflowY === 'visible')) continue
    const r = n.getBoundingClientRect()
    const l = r.left + n.clientLeft, t = r.top + n.clientTop
    clip = common(clip, [l, t, l + n.clientWidth, t + n.clientHeight])
  }
  if (!area(clip)) return null
  const numbers = [
    duration, delay, endDelay, Number.isFinite(iterations) ? iterations : null, iterationStart,
    DIRECTIONS.indexOf(timing.direction), anim.playbackRate, 0,
  ]
  if (!(duration > 0) || !anim.playbackRate || !numbers.every(n => n === null || Number.isFinite(n))) return null
  // The picture is opaque. An opacity that stays the same goes with the keyframes.
  const opacity = frames.some(f => f.opacity !== undefined) ? null : Number(style.opacity)
  return { el, anim, frames, moves, opacity, style, clip, numbers, selector: path(el) }
}

// The element with its alpha, exactly as Firefox draws it.
function picture(item, budget) {
  const { el, frames, moves, style } = item
  const { drawn, spot, density } = styled(plane(item, BLACK), () => {
    const r = el.getBoundingClientRect()
    if (r.width < 1 || r.height < 1) return {}
    const parts = boxes(el)
    const spot = outward([
      Math.min(...parts.map(p => p.left)) - MARGIN, Math.min(...parts.map(p => p.top)) - MARGIN,
      Math.max(...parts.map(p => p.right)) + MARGIN, Math.max(...parts.map(p => p.bottom)) + MARGIN,
    ])
    item.keyframes = frames.map(f => [
      f.computedOffset, easingNumbers(f.easing), f.opacity === undefined ? item.opacity : Number(f.opacity),
      f.transform === undefined ? null : transformNumbers(f.transform, r.width, r.height),
    ])
    const [ox, oy, oz = '0px'] = style.transformOrigin.split(' ')
    item.origin = [r.left + parseFloat(ox), r.top + parseFloat(oy)]
    const bad = item.keyframes.some(([, e, o, t], i) =>
      !e?.every(Number.isFinite) || (o !== null && !(o >= 0 && o <= 1)) || (moves && frames[i].transform !== undefined && !t))
    if (bad || oz !== '0px') return {}
    const grown = reach(item.keyframes, [0, 0, 1, 1], [0, 0])?.grown
    const density = devicePixelRatio * Math.min(3, Math.max(1, Math.ceil(grown)))
    if (!grown || area(spot) * density ** 2 > budget * devicePixelRatio ** 2) return {}
    return { drawn: draw(spot, density), spot, density }
  })
  if (!drawn) return null
  const { width, height } = drawn
  const black = bytes(drawn), white = bytes(styled(plane(item, WHITE), () => draw(spot, density)))
  let l = width, t = height, r = 0, b = 0
  for (let i = 0, n = 0; i < black.length; i += 4, n++) {
    const alpha = 255 - Math.max(0, white[i] - black[i], white[i + 1] - black[i + 1], white[i + 2] - black[i + 2])
    black[i + 3] = alpha
    if (!alpha) continue
    for (let c = 0; c < 3; c++) black[i + c] = Math.min(255, Math.round((black[i + c] * 255) / alpha))
    const x = n % width, y = (n - x) / width
    if (x < l) l = x
    if (x >= r) r = x + 1
    if (y < t) t = y
    if (y >= b) b = y + 1
  }
  // Something reaches further than the space around the element.
  if (r <= l || !l || !t || r === width || b === height) return null
  const canvas = document.createElementNS('http://www.w3.org/1999/xhtml', 'canvas')
  canvas.width = r - l
  canvas.height = b - t
  const ctx = canvas.getContext('2d')
  ctx.putImageData(drawn, -l, -t)
  item.spot = spot
  item.box = [spot[0] + l / density, spot[1] + t / density, (r - l) / density, (b - t) / density]
  item.image = canvas.toDataURL('image/png').split(',')[1]
  return item
}

// Nothing may lie above the element on its way. Paint it over the whole page
// in black and in white. A pixel that is not both belongs to something else.
function clear(item, pinned) {
  const way = reach(item.keyframes, item.box, item.origin)
  if (!way) return false
  item.way = common(way.box, item.clip.map(Math.round))
  const places = [item.spot, item.way].filter(area)
  if (!area(item.way) || places.some(p => area(p) > innerWidth * innerHeight)) return false
  // The viewer draws pinned elements above everything else.
  if (pinned.some(r => area(common(item.way, outward([r.left, r.top, r.right, r.bottom]))))) return false
  const all = (filter, colour, value) =>
    styled(plane(item, colour, filter), () =>
      places.every(place => {
        const data = bytes(draw(place, 1))
        for (let i = 0; i < data.length; i += 4)
          if (data[i] !== value || data[i + 1] !== value || data[i + 2] !== value) return false
        return true
      })
    )
  return all(DARK, BLACK, 0) && all(LIGHT, WHITE, 255)
}

// Everything that is or lies in a pinned element, as map() looks for it.
function pinnedBoxes() {
  const known = new Map([[root, false]])
  const pinned = el => {
    if (!el) return false
    if (!known.has(el)) known.set(el, pinned(parent(el)) || ['fixed', 'sticky'].includes(getComputedStyle(el).position))
    return known.get(el)
  }
  for (const node of utils.nodesFromRect(0, 0, 0, innerWidth, innerHeight, 0, true, true, false))
    pinned(node.nodeType === 1 ? node : parent(node))
  return [...known].filter(([, yes]) => yes).map(([el]) => el.getBoundingClientRect())
}

function above(a, b) {
  const [l, t] = common(a.way, b.way)
  return styled(plane(a, BLACK, DARK) + plane(b, WHITE, LIGHT), () => bytes(draw([l, t, l + 1, t + 1], 1))[0] === 0)
}

function mask(items) {
  const css = items.map(i => i.selector).join(',') + '{mask-image:linear-gradient(transparent,transparent)!important}'
  const uri = items.length ? 'data:text/css,' + encodeURIComponent(css) : null
  if (uri !== store.mask) {
    if (uri) utils.loadSheetUsingURIString(uri, utils.USER_SHEET)
    if (store.mask) utils.removeSheetUsingURIString(store.mask, utils.USER_SHEET)
    store.mask = uri
  }
  const before = store.masked
  store.masked = new Set(items.map(i => i.el))
  // The page can have given an element a transition that also takes a mask.
  for (const el of before)
    if (!store.masked.has(el) && getComputedStyle(el).transitionBehavior.includes('allow-discrete'))
      for (const a of el.getAnimations()) if (a.transitionProperty === 'mask-image') a.cancel()
}

function played(node) {
  for (const el of store.masked) if (el.contains(node.nodeType === 1 ? node : node.parentElement)) return true
  return false
}

// Called right before a picture of the view.
function playback(wanted) {
  const began = ChromeUtils.now()
  const items = play(wanted)
  if (items.length) {
    store.spent = Math.max(0, store.spent - (began - store.measured) * SHARE) + ChromeUtils.now() - began
    store.measured = began
    if (store.spent > BURST_MS) {
      store.plain = Date.now() + PLAIN_MS
      store.spent = 0
    }
  }
  return items
}

function play(wanted) {
  if (!wanted) store.plain = Date.now() + PLAIN_MS
  const all = wanted && !(Date.now() < store.plain) ? motion.running(window) : []
  // The page can have changed the mask itself.
  const masked = !!store.mask
  mask([])
  let items = all.length > 64 ? [] : all.map(anim => candidate(anim, all)).filter(Boolean).slice(0, PLAYED)
  if (!items.length && !masked) return motion.play(window, []), []
  if (items.length) {
    const pinned = pinnedBoxes()
    mask(items)
    let budget = (innerWidth * innerHeight) / 2
    items = items.filter(item => {
      if (!unmoved(item.el, () => picture(item, budget) && clear(item, pinned))) return false
      budget -= area(item.spot)
      return true
    })
    // From the bottom up: next comes one that lies above none of the others.
    const over = new Map(items.map(a => [a, items.filter(b => a !== b && area(common(a.way, b.way)) && above(a, b))]))
    const sorted = []
    while (sorted.length < items.length)
      sorted.push(items.find(a => !sorted.includes(a) && over.get(a).every(b => sorted.includes(b))) ?? items.find(a => !sorted.includes(a)))
    items = sorted
  }
  mask(items)
  root.getBoundingClientRect()
  motion.play(window, items.map(i => i.anim))
  return items.map(({ el, anim, box, origin, clip, numbers, keyframes, image }) => ({
    id: identity(el),
    box,
    origin: [origin[0] - box[0], origin[1] - box[1]],
    clip: [clip[0], clip[1], clip[2] - clip[0], clip[3] - clip[1]],
    timing: [...numbers.slice(0, 7), anim.currentTime],
    // Only changes when the page moves the animation in time.
    clock: anim.startTime,
    keyframes,
    image,
  }))
}
