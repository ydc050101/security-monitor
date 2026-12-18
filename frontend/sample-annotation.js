'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const dialog = $('sampleAnnotationDialog'), canvas = $('annotationCanvas'), ctx = canvas.getContext('2d');
  const names = {normal_work:'正常工作',suspected_sleep:'疑似睡岗',post_empty:'岗位无人',uncertain:'无法判断'};
  let sample = null, image = null, imageURL = null, loaded = null, boxes = [], selected = -1;
  let dirty = false, busy = false, generation = 0, gesture = null, undo = [];
  const clone = value => JSON.parse(JSON.stringify(value));
  const message = text => $('annotationMessage').textContent = text;
  function controls() {
    for (const id of ['annotationDraft','annotationComplete','annotationExclude']) $(id).disabled = busy || !loaded;
    $('annotationLoadFrame').disabled = busy || !sample?.media.available;
    $('annotationClose').disabled = busy;
    for (const id of ['annotationSource','annotationScene','annotationEmpty','annotationNote','annotationTool','annotationClear']) $(id).disabled = busy;
    $('annotationBehavior').disabled = busy || selected < 0;
    const video = $('annotationSource').value === 'video_frame';
    $('annotationAt').disabled = busy || !video;
    $('annotationIntervalEnabled').disabled = busy || !video;
    $('annotationStart').disabled = busy || !video || !$('annotationIntervalEnabled').checked;
    $('annotationEnd').disabled = busy || !video || !$('annotationIntervalEnabled').checked;
  }
  function recordUndo() { undo.push(clone(boxes)); if (undo.length > 40) undo.shift(); }
  function changed() { dirty = true; }
  function paint() {
    ctx.clearRect(0,0,canvas.width,canvas.height);
    if (!image) { ctx.fillStyle='#0b151d';ctx.fillRect(0,0,canvas.width,canvas.height);return; }
    ctx.drawImage(image,0,0);
    const width=canvas.width,height=canvas.height,scale=Math.max(1,width/700);
    if (Array.isArray(sample?.roi) && sample.roi.length===4) {
      const [a,b,c,d]=sample.roi;ctx.strokeStyle='#f0cd85';ctx.lineWidth=2*scale;ctx.setLineDash([7*scale,5*scale]);
      ctx.strokeRect(a*width,b*height,(c-a)*width,(d-b)*height);ctx.setLineDash([]);
    }
    function box(coords,color,index) {
      const [a,b,c,d]=coords;ctx.strokeStyle=color;ctx.lineWidth=2*scale;ctx.strokeRect(a*width,b*height,(c-a)*width,(d-b)*height);
      if(index>=0){ctx.font=`${13*scale}px sans-serif`;const label=`${index+1} ${names[boxes[index].behavior]}`;ctx.fillStyle='#0b1a23';ctx.fillRect(a*width,Math.max(0,b*height-21*scale),ctx.measureText(label).width+10*scale,21*scale);ctx.fillStyle=color;ctx.fillText(label,a*width+4*scale,Math.max(16*scale,b*height-5*scale));}
      if(index===selected)for(const [x,y]of[[a,b],[a,d],[c,b],[c,d]]){ctx.fillStyle=color;ctx.fillRect(x*width-4*scale,y*height-4*scale,8*scale,8*scale);}
    }
    boxes.forEach((item,i)=>box(item.box,i===selected?'#ffe29b':'#83e0ba',i));
    if(gesture?.type==='draw')box(ordered(gesture.start,gesture.current),'#ffe29b',-1);
  }
  function boxList() {
    const target=$('annotationBoxes');target.replaceChildren();
    boxes.forEach((item,index)=>{const button=document.createElement('button');button.type='button';button.textContent=`${index+1} · ${names[item.behavior]}`;button.classList.toggle('selected',index===selected);button.addEventListener('click',()=>{selected=index;$('annotationTool').value='select';boxList();paint();});target.append(button);});
    $('annotationBehavior').disabled=selected<0||busy;
    if(selected>=0)$('annotationBehavior').value=boxes[selected].behavior;
    $('annotationDelete').disabled=selected<0||busy;$('annotationUndo').disabled=!undo.length||busy;
  }
  function point(event){const r=canvas.getBoundingClientRect();return [Math.max(0,Math.min(1,(event.clientX-r.left)/r.width)),Math.max(0,Math.min(1,(event.clientY-r.top)/r.height))];}
  function ordered(a,b){return [Math.min(a[0],b[0]),Math.min(a[1],b[1]),Math.max(a[0],b[0]),Math.max(a[1],b[1])];}
  canvas.addEventListener('pointerdown',event=>{
    if(!loaded||busy||event.button!==0)return;event.preventDefault();canvas.focus();
    const p=point(event);canvas.setPointerCapture(event.pointerId);
    if($('annotationTool').value==='draw'){
      if(boxes.length>=100){message('最多标注 100 个人员框。');return;}
      gesture={type:'draw',start:p,current:p};
    }else{
      const rect=canvas.getBoundingClientRect(),dx=10/rect.width,dy=10/rect.height;
      if(selected>=0){const b=boxes[selected].box;for(const [corner,q]of[[0,[b[0],b[1]]],[1,[b[2],b[1]]],[2,[b[2],b[3]]],[3,[b[0],b[3]]]])if(Math.abs(q[0]-p[0])<=dx&&Math.abs(q[1]-p[1])<=dy){recordUndo();gesture={type:'resize',corner,start:p,original:[...b]};break;}}
      if(!gesture){selected=boxes.findLastIndex(item=>{const [a,b,c,d]=item.box;return p[0]>=a&&p[0]<=c&&p[1]>=b&&p[1]<=d;});if(selected>=0){recordUndo();gesture={type:'move',start:p,original:[...boxes[selected].box]};}}
      boxList();
    }
    paint();
  });
  canvas.addEventListener('pointermove',event=>{
    if(!gesture)return;const p=point(event);
    if(gesture.type==='draw')gesture.current=p;
    else if(gesture.type==='move'){
      const b=gesture.original,dx=Math.max(-b[0],Math.min(1-b[2],p[0]-gesture.start[0])),dy=Math.max(-b[1],Math.min(1-b[3],p[1]-gesture.start[1]));
      boxes[selected].box=[b[0]+dx,b[1]+dy,b[2]+dx,b[3]+dy];
    }else{
      const b=[...gesture.original];if([0,3].includes(gesture.corner))b[0]=Math.min(p[0],b[2]-.002);else b[2]=Math.max(p[0],b[0]+.002);if([0,1].includes(gesture.corner))b[1]=Math.min(p[1],b[3]-.002);else b[3]=Math.max(p[1],b[1]+.002);boxes[selected].box=b.map(v=>Math.max(0,Math.min(1,v)));
    }
    paint();
  });
  canvas.addEventListener('pointerup',()=>{
    if(!gesture)return;
    if(gesture.type==='draw'){
      const b=ordered(gesture.start,gesture.current);
      if((b[2]-b[0])*canvas.width>=4&&(b[3]-b[1])*canvas.height>=4){recordUndo();boxes.push({box:b,behavior:'uncertain'});selected=boxes.length-1;$('annotationEmpty').checked=false;changed();}
    }else changed();
    gesture=null;boxList();paint();
  });
  canvas.addEventListener('pointercancel',()=>{if(gesture&&gesture.type!=='draw'&&selected>=0){boxes[selected].box=gesture.original;undo.pop();}gesture=null;boxList();paint();});
  function removeSelected(){if(selected<0||busy)return;recordUndo();boxes.splice(selected,1);selected=-1;changed();boxList();paint();}
  $('annotationDelete').addEventListener('click',removeSelected);
  function revert(){if(!undo.length||busy)return;boxes=undo.pop();selected=-1;changed();boxList();paint();}
  $('annotationUndo').addEventListener('click',revert);
  canvas.addEventListener('keydown',event=>{if(event.key==='Delete'||event.key==='Backspace'){event.preventDefault();removeSelected();}if((event.ctrlKey||event.metaKey)&&event.key.toLowerCase()==='z'){event.preventDefault();revert();}});
  $('annotationClear').addEventListener('click',()=>{if(boxes.length&&!busy){recordUndo();boxes=[];selected=-1;changed();boxList();paint();}});
  $('annotationBehavior').addEventListener('change',()=>{if(selected>=0){recordUndo();boxes[selected].behavior=$('annotationBehavior').value;changed();boxList();paint();}});
  $('annotationEmpty').addEventListener('change',()=>{if($('annotationEmpty').checked&&boxes.length){$('annotationEmpty').checked=false;message('还有人员框，不能选择整幅画面无人。');return;}if($('annotationEmpty').checked)$('annotationScene').value='post_empty';changed();});
  $('annotationScene').addEventListener('change',()=>{if($('annotationScene').value!=='post_empty')$('annotationEmpty').checked=false;changed();});
  for(const id of ['annotationNote','annotationStart','annotationEnd'])$(id).addEventListener('input',changed);
  $('annotationIntervalEnabled').addEventListener('change',()=>{changed();controls();});
  $('annotationSource').addEventListener('change',()=>{controls();message('请点击“载入画面”后再标注或保存。');});
  $('annotationAt').addEventListener('input',()=>message('取帧时间已修改，请点击“载入画面”。'));

  async function errorText(response){try{const data=await response.json();return typeof data.detail==='string'?data.detail:'请求失败，请检查参数和服务。';}catch(_){return '请求失败，请检查服务连接。';}}
  async function loadFrame(preserve=false){
    if(!sample||busy)return;
    if(!preserve&&boxes.length&&!confirm('载入画面会清空当前人员框，是否继续？'))return;
    const source=$('annotationSource').value,at=source==='snapshot'?0:Number($('annotationAt').value),ticket=generation;
    busy=true;controls();message('正在载入证据画面……');
    let url=null;
    try{
      const response=await fetch(`/api/annotations/${encodeURIComponent(sample.request_id)}/frame?source=${source}&at=${at}`,{cache:'no-store',signal:AbortSignal.timeout(25000)});
      if(!response.ok)throw Error(await errorText(response));
      const evidence=response.headers.get('X-Evidence-SHA256'),hash=response.headers.get('X-Image-SHA256');
      url=URL.createObjectURL(await response.blob());const next=new Image();next.src=url;await next.decode();
      if(ticket!==generation){URL.revokeObjectURL(url);return;}
      if(imageURL)URL.revokeObjectURL(imageURL);imageURL=url;url=null;image=next;
      canvas.width=next.naturalWidth;canvas.height=next.naturalHeight;
      loaded={source,at:Math.round(at*1000)/1000,evidence_sha256:evidence,image_sha256:hash};
      if(!preserve){boxes=[];selected=-1;undo=[];dirty=true;$('annotationTool').value='draw';}
      else if(sample.annotation&&(sample.annotation.image_sha256!==hash||sample.annotation.evidence_sha256!==evidence)){
        boxes=[];selected=-1;undo=[];dirty=true;message('原始证据已变化，旧框已清空，请重新核对标注。');
      }
      if(!preserve||!sample.annotation||sample.annotation.image_sha256===hash)message(`画面已载入：${canvas.width} × ${canvas.height}。拖动画框后，选择每个人的行为。`);
      if(source==='snapshot')$('annotationIntervalEnabled').checked=false;
      boxList();paint();
    }catch(error){if(ticket===generation)message(error.message||'画面加载失败');if(url)URL.revokeObjectURL(url);}
    finally{if(ticket===generation){busy=false;controls();}}
  }
  $('annotationLoadFrame').addEventListener('click',()=>loadFrame(false));
  $('annotationUseTime').addEventListener('click',()=>{$('annotationSource').value='video_frame';$('annotationAt').value=$('annotationVideo').currentTime.toFixed(3);controls();loadFrame(false);});
  async function open(id){
    if(dialog.open){message('请先保存或关闭当前标注。');return;}
    generation++;const ticket=generation;sample=null;image=null;loaded=null;boxes=[];selected=-1;undo=[];dirty=false;busy=true;
    $('annotationToken').value='';$('annotationNote').value='';$('annotationTool').value='draw';$('annotationScene').value='uncertain';$('annotationEmpty').checked=false;$('annotationIntervalEnabled').checked=false;
    $('annotationVideo').removeAttribute('src');$('annotationVideo').hidden=true;$('annotationUseTime').hidden=true;
    canvas.width=960;canvas.height=540;paint();boxList();dialog.showModal();message('正在读取样本……');$('annotationTitle').textContent='样本标注';$('annotationMeta').textContent='';controls();
    try{
      const response=await fetch(`/api/annotations/${encodeURIComponent(id)}`,{cache:'no-store',signal:AbortSignal.timeout(15000)});
      if(!response.ok)throw Error(await errorText(response));const data=await response.json();if(ticket!==generation)return;
      sample=data;$('annotationTitle').textContent=`${data.camera_name} · 样本标注`;
      $('annotationMeta').textContent=`事件 ${data.event_id} · ${data.workstation_id==null?'整幅 ROI':`岗位 ${data.workstation_id}`} · 标注版本 ${data.revision}`;
      const saved=data.annotation;
      $('annotationSource').options[0].disabled=!data.media.snapshot;$('annotationSource').options[1].disabled=!data.media.video||!data.media.video_duration_seconds;
      $('annotationSource').value=saved?.source||(data.media.snapshot?'snapshot':'video_frame');$('annotationAt').value=saved?.at||0;
      $('annotationScene').value=saved?.scene_label||'uncertain';$('annotationEmpty').checked=saved?.empty_scene||false;
      $('annotationNote').value=saved?.note||'';boxes=clone(saved?.boxes||[]);selected=boxes.length?0:-1;
      $('annotationIntervalEnabled').checked=!!saved?.interval;$('annotationStart').value=saved?.interval?.start||0;$('annotationEnd').value=saved?.interval?.end||Math.min(1,data.media.video_duration_seconds||1);
      if(data.media.video){$('annotationVideo').src=data.media.video_url;$('annotationVideo').hidden=false;$('annotationUseTime').hidden=false;}
      if(data.media.video_duration_seconds){$('annotationAt').max=Math.max(0,data.media.video_duration_seconds-.001);$('annotationStart').max=data.media.video_duration_seconds;$('annotationEnd').max=data.media.video_duration_seconds;}
      busy=false;controls();boxList();
      if(!data.media.available){message('原始证据已缺失或过期，当前样本不可标注。');return;}
      await loadFrame(true);
    }catch(error){if(ticket===generation){busy=false;controls();message(error.message||'样本加载失败');}}
  }
  window.addEventListener('monitor-annotate-sample',event=>open(event.detail));
  async function save(status){
    if(!sample||!loaded||busy)return;
    if($('annotationSource').value!==loaded.source||(loaded.source==='video_frame'&&Math.abs(Number($('annotationAt').value)-loaded.at)>.0005)){message('取帧来源或时刻已修改，请先载入对应画面。');return;}
    const token=$('annotationToken').value;if(!token){message('请输入人工复核使用的密钥。');$('annotationToken').focus();return;}
    busy=true;controls();message('正在保存标注……');
    const data={revision:sample.revision,status,...loaded,scene_label:$('annotationScene').value,empty_scene:$('annotationEmpty').checked,boxes,
      interval:loaded.source==='video_frame'&&$('annotationIntervalEnabled').checked?{start:Number($('annotationStart').value),end:Number($('annotationEnd').value)}:null,note:$('annotationNote').value};
    try{
      const response=await fetch(`/api/annotations/${encodeURIComponent(sample.request_id)}`,{method:'PUT',headers:{'Content-Type':'application/json',Authorization:`Bearer ${token}`},body:JSON.stringify(data),signal:AbortSignal.timeout(30000)});
      if(!response.ok)throw Error(await errorText(response));const result=await response.json();sample.revision=result.revision;sample.status=result.status;dirty=false;
      $('annotationMeta').textContent=`事件 ${sample.event_id} · 标注版本 ${result.revision}`;
      message(status==='annotated'?'标注已完成，可关闭窗口并导出数据集。':status==='excluded'?'样本已排除，不会进入导出数据集。':'草稿已保存，可稍后继续标注。');
      window.dispatchEvent(new CustomEvent('monitor-annotation-saved',{detail:result}));
    }catch(error){message(error.message||'保存失败；当前标注仍保留在窗口内。');}
    finally{busy=false;controls();}
  }
  $('annotationDraft').addEventListener('click',()=>save('draft'));$('annotationComplete').addEventListener('click',()=>save('annotated'));$('annotationExclude').addEventListener('click',()=>save('excluded'));
  function close(){if(busy){message('正在处理，请稍候。');return;}if(dirty&&!confirm('当前标注尚未保存，关闭会丢失更改。确定关闭？'))return;dialog.close();}
  $('annotationClose').addEventListener('click',close);dialog.addEventListener('cancel',event=>{event.preventDefault();close();});
  dialog.addEventListener('close',()=>{generation++;$('annotationToken').value='';$('annotationVideo').pause();$('annotationVideo').removeAttribute('src');$('annotationVideo').load();if(imageURL)URL.revokeObjectURL(imageURL);imageURL=null;image=null;loaded=null;dirty=false;gesture=null;});
  window.addEventListener('beforeunload',event=>{if(dirty){event.preventDefault();event.returnValue='';}});

  const exportDialog=$('annotationExportDialog');let exporting=false;
  $('annotationExportOpen').addEventListener('click',()=>{$('annotationExportToken').value='';$('annotationExportMessage').textContent='';exportDialog.showModal();});
  function closeExport(){if(!exporting)exportDialog.close();}
  $('annotationExportClose').addEventListener('click',closeExport);exportDialog.addEventListener('cancel',event=>{event.preventDefault();closeExport();});exportDialog.addEventListener('close',()=>$('annotationExportToken').value='');
  $('annotationExportRun').addEventListener('click',async()=>{
    const token=$('annotationExportToken').value,format=$('annotationExportFormat').value;
    if(!token){$('annotationExportMessage').textContent='请输入复核密钥。';return;}if(exporting)return;
    exporting=true;$('annotationExportRun').disabled=true;$('annotationExportClose').disabled=true;$('annotationExportMessage').textContent='正在校验证据并生成 ZIP，请稍候……';
    try{
      const response=await fetch(`/api/annotations/export?format=${format}`,{headers:{Authorization:`Bearer ${token}`}});
      if(!response.ok)throw Error(await errorText(response));const blob=await response.blob(),url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=`annotations-${format}.zip`;a.click();setTimeout(()=>URL.revokeObjectURL(url),5000);
      $('annotationExportMessage').textContent='已生成下载。请检查压缩包内 annotations.json 的 samples 和 skipped 清单；缺失或变化证据的样本不会导出。';
    }catch(error){$('annotationExportMessage').textContent=error.message||'导出失败，请检查服务。';}
    finally{exporting=false;$('annotationExportRun').disabled=false;$('annotationExportClose').disabled=false;}
  });
  controls();paint();
})();
