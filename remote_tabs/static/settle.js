// SPDX-License-Identifier: MPL-2.0
// Before a person hands the page back, the application asks whether everything
// they did has arrived. Only this view knows what it still holds or has lost.
import { replies, settled, updates } from './transport.js'
import { transfer } from './uploads.js'

// The application gives up after 20 seconds.
const LIMIT = 19000
const POLL = 20
// Losing one of these loses something that the person typed, chose or answered.
const TYPED = ['edit', 'insert', 'paste', 'key', 'select', 'dialog']
// Looking at the page is nothing that the person did there.
const LOOKS = ['strip', 'hover', 'leave', 'attach', 'reveal']
// The target of a click was gone or took none. The person sees that at once.
const NO_TARGET = ['moved', 'changed', 'stale', 'protected', 'privateCard', 'dialog']

export const isInput = q => !LOOKS.includes(q.op) && (q.op !== 'sync' || !!q.scroll)

// Text that waits in a field until Firefox confirms the click on it.
function waits(draft) {
  if (!draft || draft.confirmed) return false
  return draft.rich ? draft.rich.held.length > 0 : !!(draft.dirty || draft.changes?.length || draft.pending)
}

export class Settle {
  // work() lists what is still on its way, and flush() sends what is held back.
  constructor(work, flush) {
    Object.assign(this, { work, flush, lost: false, asked: null, told: new WeakSet(), running: new Set() })
    updates.addEventListener('settle', ({ detail }) => this.settle(detail))
  }
  async settle(attempt) {
    const asked = (this.asked = { attempt })
    const until = performance.now() + LIMIT
    this.flush()
    for (let left; (left = this.open()).length;) {
      if (performance.now() >= until) {
        // The person hears about these now, so the next attempt needn't wait.
        for (const item of left) this.told.add(item)
        this.lost = true
        break
      }
      await new Promise(resolve => setTimeout(resolve, POLL))
      if (this.asked !== asked) return
    }
    this.asked = null
    const files = transfer()
    if (files?.failed && !this.told.has(files.turn)) {
      this.told.add(files.turn)
      this.lost = true
    }
    settled(attempt, !this.lost)
    this.lost = false
  }
  open() {
    const files = transfer()
    const items = [...this.work(), ...this.running]
    if (files && !files.failed) items.push(files.turn)
    return items.filter(item => !this.told.has(item))
  }
  // Something was lost, unless the person has heard about it.
  lose(item) {
    if (!item || !this.told.has(item)) this.lost = true
  }
  // Wait for this as well.
  during(item, promise) {
    this.running.add(item)
    promise.finally(() => this.running.delete(item))
  }
  // A command from the queue has run. Its reply counts even if the page or the
  // connection has changed since.
  done(item, q) {
    const reply = replies.get(q)
    const refused = reply ? reply.refused : 'connection'
    // A rich text editor lost the focus before the last character.
    const cut = q.op === 'insert' && q.length === undefined && reply?.changed
    if (TYPED.includes(q.op) ? refused || cut : this.missed(q, refused)) this.lose(item)
    if (waits(item.draft)) this.lose(item)
  }
  // A command from the queue will never run.
  dropped(item, reason) {
    if (TYPED.includes(item.op) || waits(item.draft) || this.missed(item, reason)) this.lose(item)
  }
  missed({ op }, refused) {
    return (op === 'point' || op === 'grab') && !!refused && !NO_TARGET.includes(refused)
  }
}
