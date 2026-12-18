/* Detection presentation only: never changes backend detection or alert rules. */
'use strict';
((root) => {
  const NORMAL = '#72c6d6';
  const ALARM = '#ff8a78';
  const BODY_EDGES = [[5,6],[5,7],[7,9],[6,8],[8,10],[5,11],[6,12],[11,12],[11,13],[13,15],[12,14],[14,16]];
  const clamp = (n, lo, hi) => Math.max(lo, Math.min(n, hi));
  const valid = (box) => Array.isArray(box) && box.length === 4 && box.every(Number.isFinite) && box[2] > box[0] && box[3] > box[1];
  const intersects = (a, b) => a.x < b.x+b.w+3 && a.x+a.w+3 > b.x && a.y < b.y+b.h+3 && a.y+a.h+3 > b.y;

  function placeLabel(text, box, bounds, used, measure) {
    const w = Math.min(bounds.width - 12, Math.ceil(measure(text)) + 16), h = 20;
    if (w <= 16 || bounds.height < 80) return null;
    const top = 34, bottom = bounds.height - 24 - h;
    const positions = [[box.x, box.y-h-5], [box.x, box.y+box.h+4], [box.x+box.w+5,box.y], [box.x-w-5,box.y], [box.x,box.y+4]];
    for (const [x,y] of positions) {
      const rect = {x: clamp(x,6,bounds.width-w-6), y: clamp(y,top,bottom), w,h};
      if (!used.some((other) => intersects(rect,other))) { used.push(rect); return {...rect,text}; }
    }
    return null;
  }

  function scene({ detection: d, width, height, mode = 'clean', displayBox, now = 0, measure = (s) => s.length * 6 }) {
    const boxes = [], labels = [], used = [];
    if (!d || d.enabled === false || mode === 'off') return {boxes,labels};
    const sx = width/(d.width || width), sy = height/(d.height || height);
    const raw = Array.isArray(d.persons) && d.persons.length ? d.persons : d.person ? [d.person] : [];
    const unique = new Map();
    raw.forEach((p,index) => {
      if (!valid(p.box)) return;
      const key = p.track != null ? `track:${p.track}` : `row:${index}`;
      const previous = unique.get(key);
      if (!previous || p.sleeping || Number(p.score || 0) > Number(previous.score || 0)) unique.set(key,p);
    });
    for (const p of unique.values()) {
      const alarm = p.sleeping === true && p.in_roi !== false;
      if (mode === 'alerts' && !alarm) continue;
      const b = displayBox ? displayBox(p,now) : p.box;
      if (!valid(b)) continue;
      const x = clamp(b[0]*sx, 1, width-1), y = clamp(b[1]*sy,1,height-1);
      const right = clamp(b[2]*sx,1,width-1), bottom = clamp(b[3]*sy,1,height-1);
      if (right-x < 4 || bottom-y < 7) continue;
      boxes.push({x,y,w:right-x,h:bottom-y,p,alarm,kind:'person',color:alarm?ALARM:NORMAL});
    }
    for (const seat of d.seats || []) {
      if (!valid(seat.box)) continue;
      const alarm = Boolean(seat.active && ['absent','sleeping'].includes(seat.state));
      if (!alarm && mode !== 'detail') continue;
      const x = clamp(seat.box[0]*width,1,width-1), y = clamp(seat.box[1]*height,1,height-1);
      const r = clamp(seat.box[2]*width,1,width-1), b = clamp(seat.box[3]*height,1,height-1);
      if (r-x <= 2 || b-y <= 2) continue;
      boxes.push({x,y,w:r-x,h:b-y,kind:'seat',seat,alarm,color:alarm?ALARM:'#8b9aac'});
    }
    let regular = 0;
    for (const box of boxes.slice().sort((a,b) => Number(b.alarm)-Number(a.alarm) || b.w*b.h-a.w*a.h || a.x-b.x)) {
      let text;
      if (box.kind === 'seat') continue;
      else {
        const limit = mode === 'detail' ? 12 : width < 600 ? 2 : 6;
        if (!box.alarm && (regular >= limit || box.h < 24)) continue;
        const p = box.p;
        const id = (p.global_id ? (mode === 'detail' ? String(p.global_id) : String(p.global_id).replace(/^P-0+(?=\d)/,'P-')) : null)
          || (p.track != null ? `目标 ${String(p.track).padStart(2,'0')}` : '人员');
        text = box.alarm ? `${id} · 睡岗候选` : id;
        if (mode === 'detail' && Number.isFinite(p.score)) text += ` ${Math.round(p.score*100)}%`;
      }
      const label = placeLabel(text,box,{width,height},used,measure);
      if (label) { labels.push({...label,color:box.color,alarm:box.alarm}); if (!box.alarm) regular += 1; }
    }
    return {boxes,labels};
  }

  function corners(ctx,box) {
    const {x,y,w,h} = box, leg = Math.min(13,w/3,h/4);
    ctx.beginPath();
    ctx.moveTo(x,y+leg);ctx.lineTo(x,y);ctx.lineTo(x+leg,y);
    ctx.moveTo(x+w-leg,y);ctx.lineTo(x+w,y);ctx.lineTo(x+w,y+leg);
    ctx.moveTo(x,y+h-leg);ctx.lineTo(x,y+h);ctx.lineTo(x+leg,y+h);
    ctx.moveTo(x+w-leg,y+h);ctx.lineTo(x+w,y+h);ctx.lineTo(x+w,y+h-leg);
    ctx.stroke();
  }

  function draw({canvas,ctx,detection,mode,showKeypoints = true,roi,roiMode,roiDrag,displayBox,now}) {
    const W = canvas.width, H = canvas.height;
    if (!W || !H) return;
    ctx.clearRect(0,0,W,H);
    if (mode === 'off' && !roiMode) return;
    if (detection?.enabled === false) detection = null;
    const rect = canvas.getBoundingClientRect();
    const scale = Math.min((rect.width || W)/W,(rect.height || H)/H);
    const width = W*scale, height = H*scale;
    ctx.save();ctx.scale(1/scale,1/scale);
    ctx.font = '500 11px system-ui, sans-serif';ctx.lineJoin = 'round';
    const layout = scene({detection,width,height,mode,displayBox,now,measure:(s)=>ctx.measureText(s).width});
    const region = (r,color,editing=false) => {
      if (!valid(r)) return;
      ctx.strokeStyle = color;ctx.lineWidth = editing ? 1.5 : 1;ctx.setLineDash([5,5]);
      ctx.strokeRect(r[0]*width,r[1]*height,(r[2]-r[0])*width,(r[3]-r[1])*height);ctx.setLineDash([]);
    };
    if ((mode === 'detail' && !(detection?.seats?.length || detection?.workstations_configured)) || roiMode) region(roi,NORMAL,roiMode);
    if (roiMode && roiDrag) {
      const {start:s,cur:c} = roiDrag;
      const r=[Math.min(s[0],c[0]),Math.min(s[1],c[1]),Math.max(s[0],c[0]),Math.max(s[1],c[1])];
      ctx.fillStyle = '#72c6d61a';ctx.fillRect(r[0]*width,r[1]*height,(r[2]-r[0])*width,(r[3]-r[1])*height);region(r,NORMAL,true);
    }
    if (detection && detection.state === 'absent' && !detection.seats?.length && !detection.workstations_configured && mode !== 'off' && valid(roi)) {
      region(roi,ALARM);
    }
    for (const box of layout.boxes) {
      ctx.strokeStyle=box.color;ctx.lineWidth=box.alarm?1.8:1.2;
      if (box.kind === 'seat') {
        ctx.globalAlpha=box.alarm?0.9:0.28;ctx.setLineDash([4,5]);ctx.strokeRect(box.x,box.y,box.w,box.h);ctx.setLineDash([]);ctx.globalAlpha=1;
      } else {
        if (mode === 'detail') ctx.strokeRect(box.x,box.y,box.w,box.h);else corners(ctx,box);
        if (showKeypoints && mode === 'detail' && box.h >= 55 && Array.isArray(box.p.kp)) {
          const sx=width/(detection.width||width),sy=height/(detection.height||height);
          const ox=box.x-box.p.box[0]*sx,oy=box.y-box.p.box[1]*sy;
          ctx.lineWidth=1;ctx.globalAlpha=.7;
          for (const [a,b] of BODY_EDGES) {
            const p=box.p.kp[a],q=box.p.kp[b];
            if (!p || !q || !p.every(Number.isFinite) || !q.every(Number.isFinite) || (p[2]??1)<.5 || (q[2]??1)<.5) continue;
            ctx.beginPath();ctx.moveTo(p[0]*sx+ox,p[1]*sy+oy);ctx.lineTo(q[0]*sx+ox,q[1]*sy+oy);ctx.stroke();
          }
          ctx.globalAlpha=1;
        }
      }
    }
    for (const label of layout.labels) {
      ctx.fillStyle='rgba(9,19,29,.90)';ctx.fillRect(label.x,label.y,label.w,label.h);
      ctx.fillStyle=label.color;ctx.fillRect(label.x,label.y,2,label.h);
      ctx.fillStyle='#e1edf2';ctx.fillText(label.text,label.x+8,label.y+14,label.w-12);
    }
    ctx.restore();
  }
  const api = {scene,draw};
  if (typeof module !== 'undefined' && module.exports) module.exports=api;
  else root.MonitorOverlay=api;
})(typeof window !== 'undefined' ? window : globalThis);
