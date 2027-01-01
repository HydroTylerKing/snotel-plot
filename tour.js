// Shared first-visit tour: spotlights each control with a short card (Next / Back / Skip; Esc closes).
// Usage: Tour.init(steps, storageKey, readyTest). Steps: {sel?, t, b, opt?}; opt steps are skipped when hidden.
(function(){
  const css=`#tourHole{position:fixed;z-index:2000;border-radius:10px;box-shadow:0 0 0 9999px rgba(10,14,18,.55);pointer-events:none;transition:all .25s ease}
#tourCard{position:fixed;z-index:2001;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:12px;padding:14px 16px 12px;width:min(300px,calc(100vw - 32px));box-shadow:0 8px 28px rgba(0,0,0,.25);font-size:14.5px;line-height:1.45}
#tourCard h3{margin:0 0 6px;font-size:16px}
#tourCard p{margin:0}
#tourCard .tnav{display:flex;align-items:center;gap:8px;margin-top:12px}
#tourCard .tnav span{color:var(--mute);font-size:12.5px;margin-right:auto}
#tourCard button{font:inherit;font-size:14px;border-radius:8px;padding:6px 12px;border:1px solid var(--line);background:transparent;color:var(--ink);cursor:pointer}
#tourCard button.pri{background:var(--accent);color:var(--accent-ink);border-color:var(--accent)}
#tourCard .tskip{border:none;padding:6px 4px;color:var(--mute)}
`;
  let all=[], steps=[], key='', i=0, hole, card;
  const vis=st=>{ const el=st.sel&&document.querySelector(st.sel); return el&&el.getClientRects().length&&!el.closest('[hidden]') };
  function end(){ try{localStorage.setItem(key,'1')}catch(e){} hole&&hole.remove(); card&&card.remove(); hole=card=null; removeEventListener('resize',show); document.removeEventListener('keydown',onKey) }
  function onKey(e){ if(e.key==='Escape') end(); else if(e.key==='ArrowRight') go(1); else if(e.key==='ArrowLeft') go(-1) }
  function go(d){ do{ i+=d }while(i>=0&&i<steps.length&&steps[i].opt&&!vis(steps[i])); if(i<0){ i=0; return show() } if(i>=steps.length) return end(); show() }
  function show(){
    const st=steps[i], el=st.sel&&document.querySelector(st.sel);
    if(el&&el.scrollIntoView&&vis(st)){ const r0=el.getBoundingClientRect(); if(r0.top<0||r0.bottom>innerHeight) el.scrollIntoView({block:'center'}) }
    const r=el&&vis(st)?el.getBoundingClientRect():null, pad=6, vw=innerWidth, vh=innerHeight;
    if(r){ Object.assign(hole.style,{left:r.left-pad+'px',top:Math.max(0,r.top-pad)+'px',width:r.width+2*pad+'px',height:Math.min(r.height+2*pad,vh)+'px'}) }
    else Object.assign(hole.style,{left:vw/2+'px',top:vh/2+'px',width:'0px',height:'0px'});
    const n=steps.filter(x=>!x.opt||vis(x)).length, k=steps.slice(0,i+1).filter(x=>!x.opt||vis(x)).length, last=k>=n;
    card.innerHTML=`<h3>${st.t}</h3><p>${st.b}</p><div class="tnav"><span>${k} of ${n}</span>${last?'':'<button type="button" class="tskip">Skip</button>'}${i?'<button type="button" class="tback">Back</button>':''}<button type="button" class="pri tnext">${last?'Done':'Next'}</button></div>`;
    card.querySelector('.tnext').onclick=()=>go(1); const bk=card.querySelector('.tback'); if(bk) bk.onclick=()=>go(-1); const sk=card.querySelector('.tskip'); if(sk) sk.onclick=end;
    const cw=card.offsetWidth, ch=card.offsetHeight; let x, y;
    if(!r){ x=(vw-cw)/2; y=(vh-ch)/2 }
    else if(r.left>vw*0.55&&r.width<vw*0.3){ x=r.left-pad-12-cw; y=r.top+r.height/2-ch/2 }   // narrow control on the right: card to its left
    else { x=r.left; y=r.bottom+pad+10; if(y+ch>vh-8) y=r.top-pad-10-ch; if(y<8) y=vh-ch-8 }  // else below, above, or at the bottom
    card.style.left=Math.max(8,Math.min(vw-cw-8,x))+'px'; card.style.top=Math.max(8,Math.min(vh-ch-8,y))+'px';
    card.querySelector('.tnext').focus({preventScroll:true});
  }
  function start(){
    if(hole) return; i=0; steps=all.filter(x=>!x.opt||vis(x));
    document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}));
    if(!document.getElementById('tourCss')){ const s=document.createElement('style'); s.id='tourCss'; s.textContent=css; document.head.append(s) }
    hole=document.createElement('div'); hole.id='tourHole';
    card=document.createElement('div'); card.id='tourCard'; card.setAttribute('role','dialog'); card.setAttribute('aria-label','Tour of this page');
    document.body.append(hole,card); addEventListener('resize',show); document.addEventListener('keydown',onKey); show();
  }
  window.Tour={init(st,k,ready){ all=st; key=k; window.startTour=start;
    const want=new URLSearchParams(location.search).get('tour')==='1';
    let tries=0; (function wait(){ if(ready()){ let seen=null; try{seen=localStorage.getItem(key)}catch(e){} if(want||!seen) setTimeout(start,1200) } else if(++tries<100) setTimeout(wait,250) })();
  }, start};
})();
