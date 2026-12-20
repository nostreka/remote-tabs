// SPDX-License-Identifier: MPL-2.0
// Geometry is a prediction for local cursor feedback. Only interact() authorizes clicks.
function map(q) {
  const state = status()
  const origin = q.top ?? state.y
  const screen = q.top == null
  const delta = origin-state.y
  const boxes = [], panels = [], scrolls = []
  const layers = new Map(), owners = new Map(), seen = new Set()
  const anchors = new Map()
  const nodes = utils.nodesFromRect(0, delta, 0, innerWidth, innerHeight, 0, !screen, true, false)

  function layer(el) {
    if (!el || el === root) return -1
    if (layers.has(el)) return layers.get(el)
    let id = layer(parent(el))
    const style = getComputedStyle(el)
    const pinned = style.position === 'fixed' || (style.position === 'sticky' && style.top !== 'auto')
    if (id === -1 && pinned) {
      const [x,y,w,h] = rect(el.getBoundingClientRect())
      const top = style.position === 'fixed' ? null : parseFloat(style.top)
      if (w >= 2 && h >= 2 && x < innerWidth && x+w > 0) {
        id = panels.length
        const end = top === null ? state.height :
          round((el.offsetParent || el.parentElement || root).getBoundingClientRect().bottom + state.y)
        panels.push([x,y,w,h,top,identity(el),end])
      }
    } else if (id !== -1 && panels[id][4] === null && style.position === 'absolute') {
      // Menus and callouts can extend beyond the fixed navigation bar.
      const [x,y,w,h] = rect(el.getBoundingClientRect())
      const [,py,,ph] = panels[id]
      if (w >= 40 && w < innerWidth && h >= 22 && h < innerHeight &&
          y + h > py + ph + 12 && y < innerHeight && x < innerWidth && x+w > 0) {
        id = panels.length
        panels.push([x,y,w,h,null,identity(el),state.height])
      }
    }
    layers.set(el,id)
    if (scrolls.length < 24 && el.scrollHeight > el.clientHeight + 1 &&
        /^(auto|scroll)$/.test(style.overflowY) && el.clientHeight > 30) {
      const [x,y,w,h] = rect(el.getBoundingClientRect())
      scrolls.push([identity(el),x,y-delta,w,h,el.scrollTop,el.scrollHeight-el.clientHeight,id])
    }
    return id
  }

  function owner(el) {
    if (!owners.has(el)) owners.set(el, action(el))
    return owners.get(el)
  }
  function emit(node, target, panel) {
    if (seen.has(node) || boxes.length >= 1500) return
    seen.add(node)
    for (const r of node.getClientRects()) {
      const l = Math.max(0,round(r.left)), t = Math.max(delta,round(r.top))
      const right = Math.min(innerWidth,round(r.right)), bottom = Math.min(delta+innerHeight,round(r.bottom))
      if (l >= right || t >= bottom) continue
      const center = at((l+right)/2, (t+bottom)/2, !screen)
      if (!center || owner(center) !== target) continue
      boxes.push([identity(target), l, t-delta, right-l, bottom-t, +editable(target), panel])
    }
  }

  for (const node of nodes) {
    if (seen.size > 3200 || boxes.length >= 1500) break
    const el = node.nodeType === 1 ? node : node.parentElement
    if (!el || seen.has(el)) continue
    const panel = layer(el)
    if (!screen && panel !== -1) continue
    if ((!screen || state.y===0) && panel === -1 &&
        /^(a|p|img|h[1-6]|article|li|picture|section)$/.test(el.localName)) {
      const r=el.getBoundingClientRect()
      const band=Math.floor((r.top-delta)/120)
      if (r.width>=30 && r.height>=12 && band>=0 && band<7 &&
          (!anchors.has(band) || el.localName==='img')) {
        anchors.set(band,{el, y:round(r.top+state.y), x:round(r.x), width:round(r.width),
                          image:el.localName==='img' && !el.complete})
      }
    }
    const target = owner(el)
    if (!target || target.hidden || control(target)?.disabled || protectedField(target)) continue
    if (!seen.has(target)) {
      emit(target,target,panel)
      // A stretched ::after link often covers an entire card. Gecko exposes
      // the generated boxes even when the link itself only wraps a heading.
      for (const child of InspectorUtils.getChildrenForNode(target,true,false)) {
        if (child.nodeName === '_moz_generated_content_after' ||
            child.nodeName === '_moz_generated_content_before') emit(child,target,panel)
      }
    }
    if (el !== target) emit(el,target,panel)
  }
  if (screen) {
    // A late banner or font swap can invalidate prefetched strips even if
    // the total page height stays constant. Keep only a handful of anchors.
    state.stale=[]
    for (const [top, records] of store.strips) {
      let moved=0, loaded=false
      for (const a of records) {
        if (!a.el.isConnected) { moved++; continue }
        const r=a.el.getBoundingClientRect()
        if (Math.abs(r.top+state.y-a.y)>3 || Math.abs(r.x-a.x)>3 ||
            Math.abs(r.width-a.width)>3) moved++
        if (a.image && a.el.complete && a.el.naturalWidth) loaded=true
      }
      if (loaded || (moved && moved>=records.length/3)) state.stale.push(top)
    }
    if (store.pointer) {
      const {x,v}=store.pointer
      state.pointer={x,v,...hit(x,v)}
    }
    if (store.editing) {
      const prev=store.editing.id
      const f=field(false)
      if (f && f.id===prev) state.field={id:f.id,box:f.box,font:f.font,pad:f.pad}
    }
  }
  if ((!screen || state.y===0) && anchors.size) {
    store.strips.delete(origin)
    store.strips.set(origin,Array.from(anchors.values()))
    if (store.strips.size>5) store.strips.delete(store.strips.keys().next().value)
  }
  return {...state, boxes, panels: screen ? panels : [], scrolls: screen ? scrolls : []}
}
