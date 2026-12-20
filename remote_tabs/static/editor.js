// SPDX-License-Identifier: MPL-2.0
import {$,place,view} from './surface.js'

// The OS handles IME, shortcuts and selection in a real local form control.
// Only send text once Gecko has acknowledged the intended, editable field.
export class Editor {
  constructor(surface,send,report) {
    Object.assign(this,{surface,send,report})
  }
  close() {
    this.el?.remove()
    this.el=null
  }
  start(target) {
    this.close()
    this.open({id:target.id,box:[target.x,target.y,target.w,target.h]},true)
  }
  open(f,optimistic=false) {
    const prior=this.el
    const reuse=prior && f.id===prior.remoteId
    const early=reuse && prior.dirty
    const compatible=reuse && !!f.multi===(prior.tagName==='TEXTAREA')
    if(!compatible){
      this.close()
      const el=document.createElement(f.multi?'textarea':'input')
      el.id='edit'
      el.setAttribute('aria-label','Tekst w zdalnym polu')
      el.autocomplete='off'
      el.spellcheck=false
      el.remoteId=f.id
      el.confirmed=false
      el.oninput=e=>{
        el.dirty=true
        if(!e.isComposing && el.confirmed) this.commit()
      }
      el.oncompositionend=()=>{if(el.confirmed) this.commit()}
      el.onpaste=e=>{
        e.preventDefault()
        const text=e.clipboardData.getData('text/plain')
        if(!text) return
        const insert=f.multi?text.replace(/\r\n?/g,'\n'):text.replace(/[\n\r]/g,'')
        const available=el.maxLength-el.value.length+el.selectionEnd-el.selectionStart
        if(insert.length>available){
          this.report('W tym polu zmieści się jeszcze '+available+' znaków.',true)
          return
        }
        el.setRangeText(insert,el.selectionStart,el.selectionEnd,'end')
        el.dirty=true
        if(el.confirmed) this.commit()
      }
      el.onkeydown=e=>{
        if(e.isComposing || e.altKey) return
        if(e.ctrlKey || e.metaKey){
          if(e.key.toLowerCase()==='a' && !el.confirmed) el.replaceAll=true
          return
        }
        if(['Escape','Tab'].includes(e.key) || (!f.multi && ['Enter','ArrowDown','ArrowUp'].includes(e.key))){
          e.preventDefault()
          if(el.confirmed) this.key(e.key)
          else el.pending=e.key
        }
      }
      $('paper').append(el)
      this.el=el
    }
    const el=this.el
    el.maxLength=f.limit??16000
    el.confirmed=!optimistic
    el.field=f
    this.position()
    el.focus({preventScroll:true})
    if(optimistic) return
    const start=prior?.replaceAll ? 0 : f.start
    const end=prior?.replaceAll ? f.value.length : f.end
    const typed=early?prior.value:''
    el.value=f.value
    el.setSelectionRange(start,end)
    if(early){
      el.setRangeText(typed,start,end,'end')
      if(el.value.length>el.maxLength){
        el.value=f.value
        this.report('Wpisany tekst przekracza limit pola.',true)
      } else this.commit()
    }
    if(reuse && prior.pending) this.key(prior.pending)
  }
  position() {
    if(!this.el) return
    const el=this.el, f=el.field
    const [x,y,w,h]=f.box
    const s=this.surface
    const box=s.scene?.boxes.find(b=>b[0]===f.id)
    const panel=box && s.scene.panels[box[6]]
    const top=panel?s.pinAt(panel,s.y)+box[2]-panel[1]+s.y:y+(el.origin??=s.y)
    place(el,x,top,w,h)
    el.style.fontSize=Math.max(11,Math.min(f.font||15,40))+'px'
    el.style.padding='0 '+Math.min(f.pad??6,w/3)+'px'
  }
  commit() {
    const el=this.el
    if(!el?.confirmed) return
    this.send({op:'edit',id:el.remoteId,value:el.value,start:el.selectionStart,end:el.selectionEnd})
  }
  key(key) {
    const id=this.el.remoteId
    if(['Escape','Tab','Enter'].includes(key)){
      this.close()
      view.focus({preventScroll:true})
    }
    this.send({op:'key',id,key})
  }
}
