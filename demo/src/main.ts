import './style.css';
import './studio.css';
import {setupPresets} from './presets';

import {type Room,type Prompt,type CapacityInfo,stateLabels,statusLabels,streamUrl,parseFrame} from './shared';
import {MonitorPanel} from './monitor';
import {RoomWall} from './wall';

const el = <T extends HTMLElement=HTMLElement>(id:string) => document.getElementById(id) as T;
const slotLabels:Record<string,string> = {FREE:'空闲',RESERVED:'准备中',BUSY:'生成中',RESETTING:'回收中',QUARANTINED:'已隔离'};
const quarantineLabels:Record<string,string> = {reset_unverified:'清理未通过验证',startup_probe_failed:'启动健康检查失败',source_init_failed:'生成服务初始化失败'};
const rejectLabels:Record<string,string> = {
  ALL_IN_USE:'生成资源都在使用中。',RECLAIMING:'生成资源正在回收，验证完成后才会释放。',
  ALL_QUARANTINED:'全部生成资源已被隔离，需要检查启动和清理记录。',DEGRADED:'部分生成资源因故障被隔离，当前没有空闲资源。',
  POOL_LIMIT:'显存余量不足或读数尚未确认，暂缓新开房。',
  GENERATION_LIMIT:'已达到配置的并发生成上限。',SHUTTING_DOWN:'服务正在关闭。',NO_WORKERS:'当前没有配置生成实例。',NO_CAPACITY:'当前没有可用的生成资源。'
};
const statusExplanations:Record<string,string> = {
  accepted:'已进入房间队列，等待发送给生成服务。',
  superseded:'这条尚未发送的提示词已被更新的想法替代。',
  sent:'已发送给生成服务，不代表视觉变化。画面会随生成进度逐步响应。',
  expired:'等待发送时已过期，没有发送给生成服务。',
  failed:'发送给生成服务失败。'
};
const clientId = localStorage.getItem('longlive.client') || crypto.randomUUID();
localStorage.setItem('longlive.client',clientId);
let nickname = localStorage.getItem('longlive.nickname') || `观众 ${clientId.slice(0,4)}`;
let rooms:Room[] = [], activeRoom:string|null = null, socket:WebSocket|null = null;
let heartbeat:ReturnType<typeof setInterval>|null = null, reconnect:ReturnType<typeof setTimeout>|null = null;
let streamGeneration = 0, connectedAt = 0, firstFrameMs:number|null = null, renderedFrames = 0;
let latestFrame:ArrayBuffer|null = null, decoding = false, danmakuEnabled = true, danmakuLane = 0;
let availableSlots = 0, capacity:CapacityInfo|null = null, submitting = false, toggling=false, toastTimer:ReturnType<typeof setTimeout>;
let page:'live'|'wall'|'monitor'='live', refreshing=false;
let pendingRequest:{roomId:string;payload:{client_id:string;message_id:string;nickname:string;text:string}}|null = null;
let pendingCreate:{body:string;key:string}|null = null;
const messages = new Map<string,HTMLElement>();
const drafts = new Map<string,string>();
const thumbnails=new Map<string,string>();
let lastThumbnailAt=0,roomSignature='';
const canvas = el<HTMLCanvasElement>('video-canvas'), context = canvas.getContext('2d')!;
const input = el<HTMLTextAreaElement>('prompt-input');
el('nickname-label').textContent = nickname;
const capture = el<HTMLButtonElement>('capture-frame');
capture.onclick = () => {
  if (capture.disabled) return;
  const filename = 'longlive-' + Date.now() + '.png';
  canvas.toBlob(blob => {
    if (!blob) return toast('截图失败，请重试。');
    const link = document.createElement('a');
    const url = URL.createObjectURL(blob);
    link.href = url;
    link.download = filename;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  }, 'image/png');
};
const monitor=new MonitorPanel();
const wall=new RoomWall(()=>({clientId,nickname}),id=>selectRoom(id),toast);

function toast(message:string){el('toast').textContent=message;el('toast').hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>el('toast').hidden=true,4500);}
async function api<T>(path:string,init?:RequestInit):Promise<T>{
  const response=await fetch(path,{...init,headers:{'Content-Type':'application/json',...init?.headers}});
  const data=await response.json();
  if(!response.ok)throw new Error(data.error?.message||`请求失败 (${response.status})`);
  return data as T;
}
function renderRooms(){
  const list=el('room-list'),q=el<HTMLInputElement>('room-search').value.trim().toLowerCase(),filter=el<HTMLSelectElement>('room-filter').value;
  const visible=rooms.filter(r=>r.name.toLowerCase().includes(q)&&(filter==='all'||(filter==='other'?!['LIVE','STOPPED'].includes(r.state):r.state===filter)));
  el('room-total').textContent=String(rooms.length);
  const signature=JSON.stringify([activeRoom,q,filter,visible.map(r=>[r.id,r.name,r.color,r.state,r.persisted,r.viewers,thumbnails.get(r.id)])]);
  if(signature===roomSignature)return;roomSignature=signature;const focused=document.activeElement instanceof HTMLElement?document.activeElement.dataset.roomId:null;list.replaceChildren();
  if(!visible.length){const empty=document.createElement('p');empty.className='room-empty';empty.textContent=rooms.length?'没有匹配的直播间':'暂无直播间';list.append(empty);}
  for(const room of visible){
    const button=document.createElement('button');button.className=`room-item${room.id===activeRoom?' active':''}`;button.dataset.roomId=room.id;button.setAttribute('aria-current',room.id===activeRoom?'true':'false');
    const thumb=document.createElement('span');thumb.className='room-thumb';thumb.style.setProperty('--room-color',room.color);const preview=thumbnails.get(room.id);if(preview){const img=document.createElement('img');img.src=preview;img.alt='';thumb.append(img);}else thumb.textContent='▹';
    const detail=document.createElement('span'),name=document.createElement('strong'),meta=document.createElement('span'),dot=document.createElement('i');
    name.textContent=room.name;meta.className='room-meta';dot.className=`live-dot${room.state==='LIVE'?' on':''}`;meta.append(dot,document.createTextNode(stateLabels[room.state]||room.state));
    if(room.persisted){const saved=document.createElement('span');saved.className='saved-tag';saved.textContent='已保存';saved.title='房间名称与初始描述已保存，服务重启后仍会出现在列表中；视频生成状态不会恢复。';meta.append(saved);}
    const audience=document.createElement('span');audience.className='room-audience';audience.textContent=`${room.viewers} 人观看`;
    detail.append(name,meta,audience);button.append(thumb,detail);button.onclick=()=>selectRoom(room.id);list.append(button);
  }
  if(focused)Array.from(list.querySelectorAll<HTMLButtonElement>('button')).find(b=>b.dataset.roomId===focused)?.focus({preventScroll:true});
}
el('room-search').oninput=renderRooms;el('room-filter').onchange=renderRooms;
function updateRoom(room:Room){
  const at=rooms.findIndex(r=>r.id===room.id);if(at>=0)rooms[at]=room;else rooms.push(room);
  renderRooms();if(room.id!==activeRoom)return;
  el('room-title').textContent=room.name;
  el('current-prompt').textContent=room.current_prompt||'等待第一条提示词';
  el('viewer-count').textContent=`${room.viewers} 人正在观看`;
  el('message-count').textContent=`${room.prompt_seq} 条弹幕`;
  el('live-badge').textContent=stateLabels[room.state]||room.state;
  el('live-badge').classList.toggle('is-live',room.state==='LIVE');
  el('model-badge').textContent=room.backend==='mock'?'MOCK 测试画面':(room.backend==='scope'||room.backend==='shared')?'AI LIVE':'';
  const toggle=el<HTMLButtonElement>('room-toggle');toggle.disabled=toggling||room.state==='CLOSING'||room.state==='STARTING';toggle.textContent=room.state==='LIVE'?'停止直播':room.state==='FAILED'?'重新启动直播':room.state==='STARTING'?'准备中':room.state==='CLOSING'?'正在回收':'开始直播';
  el<HTMLButtonElement>('send-prompt').disabled=room.state!=='LIVE'||submitting;
  capture.disabled = room.state !== 'LIVE' || renderedFrames < 1 || socket?.readyState !== WebSocket.OPEN;
  const reclaiming=capacity?.slots.find(slot=>slot.room_id===room.id&&slot.state==='RESETTING');
  if(room.state==='STARTING'){
    el('stage-placeholder').hidden=false;el('placeholder-title').textContent='正在准备直播画面';
    el('placeholder-detail').textContent='生成资源正在加载并建立画面。留在此房间，画面就绪后会自动出现。';
  }else if(room.state==='CLOSING'){
    el('stage-placeholder').hidden=false;el('placeholder-title').textContent='正在回收生成资源';
    el('placeholder-detail').textContent=`生成资源正在安全清理${reclaiming?`（已等待 ${Math.max(0,Math.round(reclaiming.state_s??0))} 秒）`:''}，验证完成后可以重新开始；其他直播间不受影响。`;
  }else if(room.state==='FAILED'){
    el('stage-placeholder').hidden=false;el('placeholder-title').textContent='直播画面暂时中断';
    el('placeholder-detail').textContent=room.error||(reclaiming?'生成资源正在回收，验证完成后可选择“重新启动直播”。':'生成资源已释放，可选择“重新启动直播”再次尝试。');
  }else if(room.state==='STOPPED'){
    el('stage-placeholder').hidden=false;el('placeholder-title').textContent='直播尚未开始';
    const blocked=resourceBlockedText();
    el('placeholder-detail').textContent=blocked?`${blocked}你仍可以观看已开播的房间。`:'选择“开始直播”后，房间观众会共同等待同一条画面流。';
  }
  if(room.state!=='LIVE' && room.state!=='STARTING'){
    el('stream-status').textContent=stateLabels[room.state]||room.state;
  }else if(renderedFrames===0){
    el('stage-placeholder').hidden=false;el('placeholder-title').textContent=room.state==='STARTING'?'正在准备直播画面':'直播已连接，等待首帧';
    el('placeholder-detail').textContent=room.state==='STARTING'?'生成资源正在加载并建立画面。留在此房间，画面就绪后会自动出现。':'房间正在生成画面，首帧到达后会自动显示。';
  }
}
function resourceBlockedText(){
  const reason=capacity?.reject_reason;
  return reason ? (rejectLabels[reason]||rejectLabels.NO_CAPACITY) : '';
}
function renderCapacity(cap:CapacityInfo){
  capacity=cap;availableSlots=cap.available_slots;
  const inUse=cap.active_sessions+cap.reserved_sessions;
  el('capacity-text').textContent=`占用 ${inUse} 路 · 还可开 ${cap.available_slots} 间`;
  el('capacity-fill').style.width=`${cap.effective_limit?Math.min(100,100*inUse/cap.effective_limit):0}%`;
  const note=el('capacity-note');
  if(cap.reject_reason){note.textContent=resourceBlockedText();note.dataset.tone='warn';}
  else if(cap.resetting_slots){note.textContent=`正在回收 ${cap.resetting_slots} 路生成资源，验证完成后自动释放。`;note.dataset.tone='notice';}
  else if(cap.quarantined_slots){note.textContent=`${cap.quarantined_slots} 路生成资源已隔离，不会自动复用。`;note.dataset.tone='notice';}
  else{note.textContent='生成资源可用，可新建直播间。';note.dataset.tone='ok';}
  el('resource-count').textContent=`${cap.slots.length} 个实例`;
  const list=el('resource-slots');list.replaceChildren();
  cap.slots.forEach((slot,index)=>{
    const item=document.createElement('li');item.dataset.state=slot.state;item.title=`生成实例 ${slot.id}`;
    const state=document.createElement('b');state.textContent=slotLabels[slot.state]||slot.state;
    const detail=document.createElement('span');const parts:string[]=[];
    if(slot.room_name)parts.push(slot.room_name);
    if(slot.state==='RESETTING'&&slot.state_s!=null)parts.push(`已等待 ${Math.round(slot.state_s)} 秒`);
    if(slot.state==='QUARANTINED'&&slot.reason)parts.push(quarantineLabels[slot.reason]||slot.reason);
    detail.textContent=parts.join(' · ')||`实例 ${index+1}`;
    item.append(state,detail);list.append(item);
  });
  const button=el<HTMLButtonElement>('new-room');
  const blocked=availableSlots===0&&!pendingCreate;
  button.classList.toggle('blocked',blocked);
  button.setAttribute('aria-disabled',String(blocked));
  button.title=blocked?`${resourceBlockedText()}你仍然可以加入已有直播间。`:pendingCreate?'重试上次创建':'创建新的直播间';
}
async function refresh(){
  if(refreshing)return;refreshing=true;
  try{
    const [listing,cap]=await Promise.all([api<{items:Room[]}>('/api/v1/rooms?limit=100'),api<CapacityInfo>('/api/v1/capacity')]);
    rooms=listing.items;renderCapacity(cap);renderRooms();el('service-status').textContent='服务在线';el('service-status').dataset.tone='ok';
    if(page==='wall')wall.update(rooms);
    if(page==='live'){
      const current=rooms.find(r=>r.id===activeRoom);
      if(current)updateRoom(current);
      else if(rooms.length){
        const saved=localStorage.getItem('longlive.room');
        selectRoom(rooms.some(r=>r.id===saved)?saved!:rooms[0].id);
      }
    }
  }catch{el('service-status').textContent='连接中断';el('service-status').dataset.tone='warn';el('capacity-text').textContent='服务连接暂时中断';el('capacity-note').textContent='资源信息暂时不可用，正在重试。';el('capacity-note').dataset.tone='warn';}
  finally{refreshing=false;}
}
function clearConnection(){
  capture.disabled = true;
  if(heartbeat)clearInterval(heartbeat);if(reconnect)clearTimeout(reconnect);
  if(socket){socket.onclose=null;socket.close();socket=null;}
  heartbeat=null;reconnect=null;latestFrame=null;
  el<HTMLButtonElement>('retry-connection').hidden=true;
}
function selectRoom(id:string){
  if(page!=='live')setPage('live',false);
  if(id===activeRoom&&socket)return;
  if(id!==activeRoom){
    input.value=drafts.get(id)??'';el('char-count').textContent=`${input.value.length} / 1500`;
  }
  clearConnection();streamGeneration++;activeRoom=id;localStorage.setItem('longlive.room',id);
  lastThumbnailAt=0;messages.clear();el('messages').replaceChildren();el('danmaku-layer').replaceChildren();
  resetCanvas();
  const room=rooms.find(r=>r.id===id);if(room)updateRoom(room);connectStream(id,streamGeneration);
}
let canvasEpoch=0;
function resetCanvas(){
  canvasEpoch++;
  latestFrame=null;firstFrameMs=null;renderedFrames=0;connectedAt=performance.now();
  canvas.dataset.renderedFrames='0';delete canvas.dataset.frameSeq;delete canvas.dataset.roomId;
  context.clearRect(0,0,canvas.width,canvas.height);
  el('stage-placeholder').hidden=false;el('stream-fps').textContent='等待画面';el('stream-latency').textContent='共享实时画面';
}
function connectStream(id:string,generation:number){
  if(generation!==streamGeneration)return;
  connectedAt=performance.now();
  el('stream-status').textContent='正在连接直播画面';
  const ws=new WebSocket(streamUrl(id));
  socket=ws;ws.binaryType='arraybuffer';
  const ping=()=>{if(ws.readyState===WebSocket.OPEN)ws.send(JSON.stringify({type:'ping',client_time:performance.now(),rendered_frames:renderedFrames,first_frame_ms:firstFrameMs}));};
  const valid=()=>generation===streamGeneration&&socket===ws&&page==='live';
  const scheduleHeartbeat=(interval:number)=>{if(heartbeat)clearInterval(heartbeat);heartbeat=setInterval(ping,interval);};
  ws.onopen=()=>{if(!valid())return;el<HTMLButtonElement>('retry-connection').hidden=true;el('stream-status').textContent='已连接，等待画面';ping();scheduleHeartbeat(5000);};
  ws.onmessage=(event)=>{
    if(!valid())return;
    if(event.data instanceof ArrayBuffer){latestFrame=event.data;void drawLatest(generation);return;}
    let data;try{data=JSON.parse(event.data);}catch{return;}
    if(data.type==='snapshot'){
      if(typeof data.heartbeat_interval_s==='number'&&data.heartbeat_interval_s>0)scheduleHeartbeat(data.heartbeat_interval_s*1000);
      messages.clear();el('messages').replaceChildren();updateRoom(data.room);for(const item of data.history)appendMessage(item,false);if(!data.history.length)showEmpty();
    }else if(data.type==='prompt'){appendMessage(data.prompt,true);el('message-count').textContent=`${data.prompt.seq} 条弹幕`;}
    else if(data.type==='prompt_status'){appendMessage(data.prompt,false);if(data.prompt.status==='sent')el('current-prompt').textContent=data.prompt.text;}
    else if(data.type==='room_state'){
      if(data.room.state!=='LIVE'){
        capture.disabled = true;
        resetCanvas();
      }
      updateRoom(data.room);
    }
    else if(data.type==='viewers'){el('viewer-count').textContent=`${data.count} 人正在观看`;}
    else if(data.type==='pong'){if(data.room)updateRoom(data.room);}
    else if(data.type==='error'){el<HTMLButtonElement>('retry-connection').hidden=false;el('stream-status').textContent='房间连接遇到问题，可尝试重新连接';toast(data.message||'房间连接遇到问题，可稍后重试');}
  };
  ws.onclose=event=>{
    if(!valid())return;
    clearConnection();streamGeneration++;const next=streamGeneration;renderedFrames=0;firstFrameMs=null;el<HTMLButtonElement>('retry-connection').hidden=false;
    if(event.code===1008){el('stream-status').textContent='暂时无法加入，请稍后手动重试';return;}
    el('stream-status').textContent='画面连接断开，正在自动重试';
    reconnect=setTimeout(()=>connectStream(id,next),1800);
  };
  ws.onerror=()=>{if(!valid())return;el<HTMLButtonElement>('retry-connection').hidden=false;el('stream-status').textContent='连接遇到问题，正在恢复';};
}
function retryConnection(){
  if(!activeRoom)return;
  clearConnection();streamGeneration++;renderedFrames=0;firstFrameMs=null;
  connectStream(activeRoom,streamGeneration);
}
async function drawLatest(generation:number){
  if(decoding)return;
  decoding=true;
  try{
    while(latestFrame && generation===streamGeneration){
      const packet=latestFrame,epoch=canvasEpoch;latestFrame=null;
      const {meta,image}=parseFrame(packet);
      if(meta.room_id!==activeRoom)continue;
      const bitmap=await createImageBitmap(image);
      if(generation!==streamGeneration){bitmap.close();break;}
      if(epoch!==canvasEpoch){bitmap.close();continue;}
      const room=rooms.find(r=>r.id===activeRoom);
      if(!room||!['LIVE','STARTING'].includes(room.state)){bitmap.close();continue;}
      if(canvas.width!==bitmap.width||canvas.height!==bitmap.height){canvas.width=bitmap.width;canvas.height=bitmap.height;}
      context.drawImage(bitmap,0,0);bitmap.close();renderedFrames++;
      const note=document.querySelector<HTMLElement>('.prompt-footnote');
      if(note && room.backend==='shared' && meta.scans!==undefined){
        const summary=`本场累计 · 检查 ${meta.scans} 张 · 纠偏 ${meta.corrections} 次 · 更换开头参考 ${meta.openings} 次`;
        if(note.textContent!==summary)note.textContent=summary;
      }
      if(renderedFrames===1||performance.now()-lastThumbnailAt>=10000){
        lastThumbnailAt=performance.now();
        try{const miniature=document.createElement('canvas');miniature.width=120;miniature.height=68;miniature.getContext('2d')?.drawImage(canvas,0,0,120,68);thumbnails.set(room.id,miniature.toDataURL('image/jpeg',.65));if(thumbnails.size>100)thumbnails.delete(thumbnails.keys().next().value!);renderRooms();}catch{/* A thumbnail is optional. */}
      }
      capture.disabled = room.state !== 'LIVE';
      canvas.dataset.frameSeq=String(meta.frame_seq);canvas.dataset.roomId=meta.room_id;canvas.dataset.renderedFrames=String(renderedFrames);
      if(firstFrameMs===null){firstFrameMs=Math.round(performance.now()-connectedAt);el('stream-latency').textContent=`首帧 ${(firstFrameMs/1000).toFixed(1)}s`;}
      el('stage-placeholder').hidden=true;el('stream-status').textContent='正在接收画面';el('stream-fps').textContent=`服务端收图 ${meta.source_fps.toFixed(1)} 帧/秒`;
    }
  }catch{if(generation===streamGeneration)el('stream-status').textContent='正在等待下一帧';}
  finally{decoding=false;if(latestFrame)void drawLatest(streamGeneration);}
}
function showEmpty(){const empty=document.createElement('div');empty.className='chat-empty';empty.innerHTML='<span>✧</span><p>暂无弹幕</p><small>发送第一条提示词</small>';el('messages').append(empty);}
function appendMessage(prompt:Prompt,animate:boolean){
  let item=messages.get(prompt.id);
  // A terminal socket event can precede the response to the prompt request.
  if(item && prompt.status==='accepted' && item.dataset.terminal==='true')return;
  if(!item){
    el('messages').querySelector('.chat-empty')?.remove();
    item=document.createElement('article');item.className='chat-message';item.dataset.messageId=prompt.id;
    const top=document.createElement('div');top.className='message-top';
    const avatar=document.createElement('span');avatar.className='message-avatar';avatar.textContent=prompt.nickname.slice(0,1);
    const name=document.createElement('span');name.className='message-name';name.textContent=prompt.nickname;
    const time=document.createElement('span');time.className='message-time';time.textContent=new Date(prompt.accepted_at).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'});
    top.append(avatar,name,time);
    const text=document.createElement('p');text.textContent=prompt.text;
    const status=document.createElement('span');status.className='message-status';item.append(top,text,status);messages.set(prompt.id,item);el('messages').append(item);
    if(messages.size>150){const key=messages.keys().next().value!;messages.get(key)?.remove();messages.delete(key);}
    el('messages').scrollTop=el('messages').scrollHeight;
    if(animate&&danmakuEnabled){
      const line=document.createElement('span');line.className=`danmaku${prompt.nickname===nickname?' own':''}`;line.textContent=prompt.text.slice(0,90);
      line.style.top=`${(danmakuLane++%5)*22}px`;line.style.setProperty('--stage-width',`${el('stage').clientWidth}px`);
      const layer=el('danmaku-layer');while(layer.children.length>=30)layer.firstChild?.remove();layer.append(line);line.onanimationend=()=>line.remove();
    }
  }
  item.dataset.terminal=String(prompt.status!=='accepted');
  const status=item.querySelector<HTMLElement>('.message-status')!;status.textContent=statusLabels[prompt.status]||prompt.status;status.title=statusExplanations[prompt.status]||'';status.className=`message-status ${prompt.status}`;
}
input.oninput=()=>{
  el('char-count').textContent=`${input.value.length} / 1500`;
  if(!activeRoom)return;
  if(input.value)drafts.set(activeRoom,input.value);else drafts.delete(activeRoom);
  if(drafts.size>100)drafts.delete(drafts.keys().next().value!);
};
input.onkeydown=(event)=>{if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){event.preventDefault();el<HTMLFormElement>('prompt-form').requestSubmit();}};
el<HTMLFormElement>('prompt-form').onsubmit=async(event)=>{
  event.preventDefault();const text=input.value.trim(),roomId=activeRoom;if(!text||!roomId||submitting)return;
  if(!pendingRequest||pendingRequest.roomId!==roomId||pendingRequest.payload.text!==text)pendingRequest={roomId,payload:{client_id:clientId,message_id:crypto.randomUUID(),nickname,text}};
  const request=pendingRequest;submitting=true;el<HTMLButtonElement>('send-prompt').disabled=true;
  try{
    const prompt=await api<Prompt>(`/api/v1/rooms/${encodeURIComponent(roomId)}/prompts`,{method:'POST',body:JSON.stringify(request.payload)});
    if(drafts.get(roomId)?.trim()===text)drafts.delete(roomId);
    if(activeRoom===roomId){appendMessage(prompt,false);if(input.value.trim()===text){input.value='';el('char-count').textContent='0 / 1500';}}
    pendingRequest=null;
  }catch(error){toast((error as Error).message+'，可再次发送重试');}
  finally{submitting=false;el<HTMLButtonElement>('send-prompt').disabled=rooms.find(r=>r.id===activeRoom)?.state!=='LIVE';}
};
el('toggle-danmaku').onclick=()=>{danmakuEnabled=!danmakuEnabled;el('toggle-danmaku').textContent=`弹幕 ${danmakuEnabled?'开':'关'}`;el('toggle-danmaku').setAttribute('aria-pressed',String(danmakuEnabled));if(!danmakuEnabled)el('danmaku-layer').replaceChildren();};
el('fullscreen').onclick=async()=>{try{if(document.fullscreenElement)await document.exitFullscreen();else await el('stage').requestFullscreen();}catch{toast('当前浏览器无法进入全屏。');}};
el('edit-name').onclick=()=>{const value=window.prompt('你的昵称（最多 24 个字）',nickname)?.trim();if(value){nickname=value.slice(0,24);localStorage.setItem('longlive.nickname',nickname);el('nickname-label').textContent=nickname;}};
setupPresets();
document.querySelectorAll<HTMLButtonElement>('[data-prompt]').forEach(button=>button.onclick=()=>{input.value=button.dataset.prompt!;input.dispatchEvent(new Event('input'));input.focus();});
el('room-toggle').onclick=async()=>{
  if(!activeRoom||toggling)return;const room=rooms.find(r=>r.id===activeRoom);if(!room)return;
  toggling=true;el<HTMLButtonElement>('room-toggle').disabled=true;
  try{const updated=await api<Room>(`/api/v1/rooms/${encodeURIComponent(room.id)}/${room.state==='LIVE'?'stop':'start'}`,{method:'POST'});updateRoom(updated);await refresh();}
  catch(error){toast((error as Error).message);}
  finally{toggling=false;const selected=rooms.find(r=>r.id===activeRoom);if(selected)updateRoom(selected);}
};
el('retry-connection').onclick=retryConnection;
const dialog=el<HTMLDialogElement>('create-dialog');
el('new-room').onclick=()=>{if(availableSlots||pendingCreate)dialog.showModal();else toast(`${resourceBlockedText()||'当前没有可用的生成资源。'}仍可加入已有直播间。`);};
el('close-dialog').onclick=()=>dialog.close();
el<HTMLFormElement>('create-form').onsubmit=async(event)=>{
  event.preventDefault();
  const form=event.currentTarget as HTMLFormElement;
  const button=form.querySelector<HTMLButtonElement>('[type=submit]')!;
  if(button.disabled)return;
  const body=JSON.stringify(Object.fromEntries(new FormData(form)));
  // A response can be lost after the server has allocated the last free slot.
  if(pendingCreate?.body!==body)pendingCreate={body,key:crypto.randomUUID()};
  button.disabled=true;
  try{
    const room=await api<Room>('/api/v1/rooms',{method:'POST',headers:{'Idempotency-Key':pendingCreate.key},body});
    pendingCreate=null;
    updateRoom(room);
    dialog.close();form.reset();selectRoom(room.id);
    if(!room.persisted)toast('房间已创建，但目录未保存，重启后可能丢失。');
    await refresh();
  }
  catch(error){toast((error as Error).message);}finally{button.disabled=false;}
};
function setPage(next:typeof page,openRoom=true){
  if(page===next)return;
  if(page==='live'){clearConnection();streamGeneration++;activeRoom=null;}
  if(page==='wall')wall.hide();
  if(page==='monitor')monitor.hide();
  page=next;
  for(const name of ['live','wall','monitor']){
    el(`${name}-view`).hidden=name!==page;const button=el(`nav-${name}`);button.classList.toggle('active',name===page);
    if(name===page)button.setAttribute('aria-current','page');else button.removeAttribute('aria-current');
  }
  if(page==='wall')wall.show(rooms);
  else if(page==='monitor')monitor.show();
  else if(openRoom&&rooms.length){const saved=localStorage.getItem('longlive.room');selectRoom(rooms.some(r=>r.id===saved)?saved!:rooms[0].id);}
  renderRooms();
}
el('nav-live').onclick=()=>setPage('live');
el('nav-wall').onclick=()=>setPage('wall');
el('nav-monitor').onclick=()=>setPage('monitor');
el('wall-layout').onchange=()=>{el('wall-grid').dataset.layout=el<HTMLSelectElement>('wall-layout').value;};
window.addEventListener('pagehide',()=>{clearConnection();streamGeneration++;wall.hide();monitor.hide();});
window.addEventListener('pageshow',event=>{if(event.persisted){if(page==='wall')wall.show(rooms);else if(page==='monitor')monitor.show();else if(activeRoom)selectRoom(activeRoom);}});
void refresh();setInterval(()=>void refresh(),5000);
