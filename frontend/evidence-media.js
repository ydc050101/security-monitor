'use strict';
(() => {
  const url=raw=>{try{if(!raw)return null;const u=new URL(raw,location.href);return ['http:','https:'].includes(u.protocol)&&u.origin===location.origin?u.href:null;}catch(_){return null;}};
  const el=(tag,cls,text)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(text!=null)n.textContent=text;return n;};
  window.EvidenceMedia={create(event,previous){
    const key=JSON.stringify([event.id,event.snapshot,event.video,event.video_status]);
    if(previous?.dataset.mediaKey===key)return previous;
    const box=el('section','review-media');box.dataset.mediaKey=key;box.setAttribute('aria-label','事件原始影像');
    const snapshot=url(event.snapshot),video=url(event.video);
    if(snapshot){const link=el('a','review-photo-link');link.href=snapshot;link.target='_blank';link.rel='noopener';const image=el('img','review-photo');image.src=snapshot;image.alt='告警发生时的截图';image.loading='eager';image.addEventListener('error',()=>{link.replaceWith(el('p','review-media-missing','原始截图无法读取，可能已过期或被移除。'));});link.append(image);box.append(link,el('span','review-media-caption','事件截图 · 点击查看原图'));}
    if(video){const details=el('details','review-video');details.append(el('summary','','查看事件录像'));const movie=el('video');movie.controls=true;movie.preload='none';movie.src=video;movie.setAttribute('aria-label','事件历史录像');movie.addEventListener('error',()=>movie.replaceWith(el('p','review-media-missing','事件录像暂不可用。')));details.append(movie);box.append(details);}
    if(!snapshot&&!video){const expired=event.video_status==='expired';box.append(el('p','review-media-missing',expired?'这条历史事件的影像已被旧留存策略清理，原图无法恢复。':'本事件尚无可用截图或录像，请按证据不足处理。'));}
    return box;
  }};
})();
