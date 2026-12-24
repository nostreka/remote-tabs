// SPDX-License-Identifier: MPL-2.0
// Files the person gives to the page: an answer to its file picker, or a drop.
// The page gets them only once every byte has reached Firefox. The page stays
// usable meanwhile, so the card never covers or blocks the whole view.
import { t } from './lang.js'
import { $ } from './surface.js'
import { interactive, receives, upload } from './transport.js'

const CHUNK = 64 * 1024,
  WINDOW = 4
const again = t('This page is no longer waiting for files.', 'Strona już nie czeka na pliki.')
const reasons = {
  files: t('You can send up to 500 files at once.', 'Naraz można wysłać najwyżej 500 plików.'),
  size: t('Files can total at most 2 GB.', 'Razem pliki mogą mieć najwyżej 2 GB.'),
  space: t('The computer running this browser is out of space.', 'Na komputerze z tą przeglądarką brakuje miejsca.'),
  multiple: t('This page only accepts one file here.', 'Strona przyjmuje tu tylko jeden plik.'),
  drop: t('This page doesn’t accept files here.', 'Strona nie przyjmuje tu plików.'),
  moved: t('The page moved. Drop the files again.', 'Strona się przesunęła. Upuść pliki jeszcze raz.'),
  dialog: t('Answer the page’s question first.', 'Najpierw odpowiedz na pytanie strony.'),
  unreadable: t('Couldn’t read the file.', 'Nie udało się odczytać pliku.'),
  picker: again,
  changed: again,
  stale: again,
}
// Trying again cannot help with these.
const final = ['files', 'size', 'multiple', 'drop', 'moved', 'picker', 'changed', 'stale']
const card = $('upload'),
  input = $('files')
// Failed tries that a new question of the page took off the card.
const replaced = new Set()
let picker = null,
  job = null,
  refresh

const amount = n =>
  n < 1e6 ? Math.ceil(n / 1000) + ' kB' : (n / 1e6).toFixed(n < 1e8 ? 1 : 0).replace('.', t('.', ',')) + ' MB'

function render() {
  const failed = job?.failed
  card.hidden = !job && !picker
  if (card.hidden) return
  const waiting = !job
  $('uploading').textContent = failed
    ? reasons[failed] || t('Upload interrupted. The page received nothing.', 'Przesyłanie przerwane. Strona nic nie dostała.')
    : !waiting
      ? t('Sending files to the page', 'Przesyłam pliki do strony')
      : !receives
        ? t('This page asks for a file, but this remote browser needs an update to accept it.', 'Strona prosi o plik, ale ta przeglądarka zdalna wymaga aktualizacji, żeby go przyjąć.')
        : picker.multiple
          ? t('This page asks for files.', 'Strona prosi o pliki.')
          : t('This page asks for a file.', 'Strona prosi o plik.')
  const running = !!job && !failed
  $('sent').hidden = $('amount').hidden = !running
  if (running) {
    const { files, total, sent } = job
    let left = sent,
      done = 0
    while (done < files.length && left >= files[done].size) left -= files[done++].size
    $('sent').max = total || 1
    $('sent').value = total ? sent : 1
    $('amount').textContent =
      (files.length > 1 ? done + t(' of ', ' z ') + files.length + ' · ' : '') + amount(sent) + t(' of ', ' z ') + amount(total)
  }
  $('choose').hidden = !receives || running || (failed && final.includes(failed) && !picker)
  $('choose').textContent = failed && !final.includes(failed) ? t('Try again', 'Spróbuj ponownie') : t('Choose files', 'Wybierz pliki')
  $('forget').textContent = failed && !picker ? t('Close', 'Zamknij') : t('Cancel', 'Anuluj')
}

// The files on their way to the page, or those that did not get there. Every
// try is a turn of its own.
export const transfer = () => job && { turn: job.turn, failed: job.failed }
export const failures = () => {
  const turns = [...replaced, ...(job?.failed ? [job.turn] : [])]
  replaced.clear()
  return turns
}

async function run(current) {
  const { files, target } = current
  const live = () => job === current && !current.failed
  current.failed = null
  current.turn = {}
  render()
  const pending = new Set()
  let failure
  try {
    const spec = files.map(({ name, size, lastModified }) => ({ name, size, modified: Math.max(0, lastModified) }))
    const at = await upload({ op: 'upload', step: 'start', ...target, files: spec })
    current.id = at.upload
    current.sent = at.received
    if (!live()) return
    render()
    let { offset } = at
    for (let file = at.file; file < files.length; file++, offset = 0) {
      for (; offset < files[file].size; offset += CHUNK) {
        const bytes = await files[file].slice(offset, offset + CHUNK).arrayBuffer().catch(() => null)
        if (!bytes) throw Error('unreadable')
        while (pending.size >= WINDOW) await Promise.race(pending)
        if (failure) throw failure
        if (!live()) return
        const sending = upload({ op: 'upload', step: 'data', upload: current.id, file, offset }, bytes)
          .then(
            r => {
              current.sent = r.received
              if (live()) render()
            },
            e => (failure ??= e)
          )
          .finally(() => pending.delete(sending))
        pending.add(sending)
      }
    }
    await Promise.all(pending)
    if (failure) throw failure
    if (!live()) return
    await upload({ op: 'upload', step: 'attach', upload: current.id })
    replaced.delete(current.turn)
    if (job !== current) return
    job = picker = null
    render()
    refresh()
  } catch (e) {
    if (!live()) return
    current.failed = e.message
    render()
  }
}

function start(files, target) {
  job = { files, target, sent: 0, total: files.reduce((sum, file) => sum + file.size, 0) }
  void run(job)
}

function cancel() {
  const q = { op: 'upload', step: 'cancel' }
  if (job?.id) q.upload = job.id
  if (picker) q.picker = picker.id
  job = picker = null
  render()
  if (receives) upload(q).then(refresh, () => {})
}

// Every reply names the picker that is open, if any.
export function showPicker(next = null) {
  if (!interactive || next?.id === picker?.id) return
  picker = next
  if (job?.target.picker && !job.failed) job.failed = 'picker'
  if (picker && job?.failed) {
    replaced.add(job.turn)
    job = null
  }
  render()
  if (!picker) return
  input.multiple = picker.multiple
  input.accept = picker.accept
  // The click that opened it usually still counts, so skip the extra step.
  if (!job && receives && navigator.userActivation?.isActive) input.click()
}

// Another document replaced the one that the files were dropped on.
export function pageChanged() {
  if (job?.target.drop && !job.failed) {
    job.failed = 'changed'
    render()
  }
}

export function acceptFiles(locate, report, after) {
  refresh = after
  $('choose').onclick = () => {
    if (job?.failed && !final.includes(job.failed)) void run(job)
    else {
      job = null
      input.click()
    }
  }
  $('forget').onclick = cancel
  input.onchange = () => {
    const files = [...input.files]
    input.value = ''
    if (picker && files.length) start(files, { picker: picker.id })
  }
  input.oncancel = cancel
  // A missed drop must not replace the viewer with the file.
  for (const type of ['dragover', 'drop'])
    document.addEventListener(type, e => {
      if (e.dataTransfer?.types.includes('Files') && !e.defaultPrevented) {
        e.preventDefault()
        e.dataTransfer.dropEffect = 'none'
      }
    })
  $('stage').addEventListener('dragover', e => {
    if (!interactive || !receives || !e.dataTransfer?.types.includes('Files')) return
    e.preventDefault()
    e.dataTransfer.dropEffect = 'copy'
  })
  $('stage').addEventListener('drop', e => {
    if (!interactive || !receives || !e.dataTransfer?.types.includes('Files')) return
    e.preventDefault()
    if (job && !job.failed) return report(t('Wait for the previous files to finish.', 'Poczekaj, aż poprzednie pliki dotrą.'), true)
    const folder = [...e.dataTransfer.items].some(item => item.webkitGetAsEntry?.()?.isDirectory)
    if (folder) return report(t('Folders can’t be sent. Choose files instead.', 'Folderu nie można wysłać. Wybierz pliki.'), true)
    const files = [...e.dataTransfer.files]
    const spot = picker ? null : locate(e)
    if (files.length && (picker || spot)) start(files, picker ? { picker: picker.id } : { drop: spot })
  })
}
