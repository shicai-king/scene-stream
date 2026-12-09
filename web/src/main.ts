import './style.css';

type Room = {id:string;name:string;color:string;state:string;backend:string|null;viewers:number;current_prompt:string;frame_seq:number;source_frames:number;source_fps:number;first_frame_ms:number|null;error:string|null;prompt_seq:number;persisted:boolean};
type Prompt = {id:string;seq:number;nickname:string;text:string;status:string;accepted_at:string;sent_at:string|null};
type FrameMeta = {room_id:string;frame_seq:number;source_frames:number;source_fps:number;width:number;height:number};
type Slot = {id:string;state:string;room_id:string|null;room_name:string|null;reason:string|null;state_s:number|null};
type CapacityInfo = {total_slots:number;active_sessions:number;reserved_sessions:number;resetting_slots:number;quarantined_slots:number;free_slots:number;available_slots:number;effective_limit:number;reject_reason:string|null;slots:Slot[]};
const el = <T extends HTMLElement=HTMLElement>(id:string) => document.getElementById(id) as T;
const stateLabels:Record<string,string> = {LIVE:'直播中',STARTING:'准备画面中',STOPPED:'未开播',CLOSING:'正在回收资源',FAILED:'连接异常'};
const slotLabels:Record<string,string> = {FREE:'可用',RESERVED:'准备中',BUSY:'生成中',RESETTING:'回收中',QUARANTINED:'已隔离'};
const quarantineLabels:Record<string,string> = {reset_unverified:'清理未通过验证',startup_probe_failed:'启动健康检查失败'};
const rejectLabels:Record<string,string> = {
  ALL_IN_USE:'生成资源都在使用中。',RECLAIMING:'生成资源正在回收，验证完成后才会释放。',
  ALL_QUARANTINED:'生成资源因清理失败被隔离，需要人工检查。',DEGRADED:'部分生成资源因故障被隔离，当前没有空闲资源。',
  GENERATION_LIMIT:'已达到配置的并发生成上限。',SHUTTING_DOWN:'服务正在关闭。',NO_WORKERS:'当前没有配置生成实例。',NO_CAPACITY:'当前没有可用的生成资源。'
};
const statusLabels:Record<string,string> = {accepted:'已提交',superseded:'已被更新的想法替代',sent:'已投递',expired:'已过期',failed:'投递失败'};
const statusExplanations:Record<string,string> = {
  accepted:'已进入房间队列，等待发送给生成服务。',
  superseded:'这条尚未发送的提示词已被更新的想法替代。',
  sent:'已发送给生成服务。画面会随生成进度逐步响应。',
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
let availableSlots = 0, capacity:CapacityInfo|null = null, submitting = false, toastTimer:ReturnType<typeof setTimeout>;
let pendingRequest:{roomId:string;payload:{client_id:string;message_id:string;nickname:string;text:string}}|null = null;
const messages = new Map<string,HTMLElement>();
const canvas = el<HTMLCanvasElement>('video-canvas'), context = canvas.getContext('2d')!;
const input = el<HTMLTextAreaElement>('prompt-input');
el('nickname-label').textContent = nickname;

function toast(message:string){el('toast').textContent=message;el('toast').hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>el('toast').hidden=true,4500);}
async function api<T>(path:string,init?:RequestInit):Promise<T>{
  const response=await fetch(path,{...init,headers:{'Content-Type':'application/json',...init?.headers}});
  const data=await response.json();
  if(!response.ok)throw new Error(data.error?.message||`请求失败 (${response.status})`);
  return data as T;
}
function renderRooms(){
  const list=el('room-list'); list.replaceChildren();
  for(const room of rooms){
    const button=document.createElement('button');button.className=`room-item${room.id===activeRoom?' active':''}`;button.dataset.roomId=room.id;button.setAttribute('aria-current',room.id===activeRoom?'true':'false');
    const thumb=document.createElement('span');thumb.className='room-thumb';thumb.style.setProperty('--room-color',room.color);thumb.textContent='✧';
    const detail=document.createElement('span'),name=document.createElement('strong'),meta=document.createElement('span'),dot=document.createElement('i');
    name.textContent=room.name;meta.className='room-meta';dot.className=`live-dot${room.state==='LIVE'?' on':''}`;meta.append(dot,document.createTextNode(stateLabels[room.state]||room.state));
    if(room.persisted){const saved=document.createElement('span');saved.className='saved-tag';saved.textContent='已保存';saved.title='房间名称与初始描述已保存，服务重启后仍会出现在列表中；视频生成状态不会恢复。';meta.append(saved);}
    detail.append(name,meta);button.append(thumb,detail);button.onclick=()=>selectRoom(room.id);list.append(button);
  }
  el('room-total').textContent=String(rooms.length);
}
function updateRoom(room:Room){
  const at=rooms.findIndex(r=>r.id===room.id);if(at>=0)rooms[at]=room;else rooms.push(room);
  renderRooms();if(room.id!==activeRoom)return;
  el('room-title').textContent=room.name;
  el('current-prompt').textContent=room.current_prompt||'等待第一条提示词';
  el('viewer-count').textContent=`${room.viewers} 人正在观看`;
  el('message-count').textContent=`${room.prompt_seq} 条弹幕`;
  el('live-badge').textContent=stateLabels[room.state]||room.state;
  el('live-badge').classList.toggle('is-live',room.state==='LIVE');
  el('model-badge').textContent=room.backend==='mock'?'MOCK 测试画面':room.backend==='scope'?'AI LIVE':'';
  const toggle=el<HTMLButtonElement>('room-toggle');toggle.disabled=room.state==='CLOSING'||room.state==='STARTING';toggle.textContent=room.state==='LIVE'?'停止直播':room.state==='FAILED'?'重新启动直播':room.state==='STARTING'?'准备中':room.state==='CLOSING'?'正在回收':'开始直播';
  el<HTMLButtonElement>('send-prompt').disabled=room.state!=='LIVE'||submitting;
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
    el('placeholder-detail').textContent=blocked?`${blocked}可等待回收完成，或先停止一个直播间，再开始本房间。`:'选择“开始直播”后，房间观众会共同等待同一条画面流。';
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
  el('capacity-text').textContent=cap.total_slots?`${inUse} / ${cap.effective_limit} 路生成中 · ${cap.free_slots} 路空闲`:'没有可用的生成实例';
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
  const button=el<HTMLButtonElement>('new-room');button.classList.toggle('blocked',availableSlots===0);
  button.setAttribute('aria-disabled',String(availableSlots===0));
  button.title=availableSlots===0?`${resourceBlockedText()}你仍然可以加入已有直播间。`:'创建新的直播间';
}
async function refresh(){
  try{
    const [listing,cap]=await Promise.all([api<{items:Room[]}>('/api/v1/rooms?limit=100'),api<CapacityInfo>('/api/v1/capacity')]);
    rooms=listing.items;renderCapacity(cap);renderRooms();
    if(activeRoom){const room=rooms.find(r=>r.id===activeRoom);if(room)updateRoom(room);}
    else if(rooms.length){const saved=localStorage.getItem('longlive.room');selectRoom(rooms.some(r=>r.id===saved)?saved!:rooms[0].id);}
  }catch{el('capacity-text').textContent='服务连接暂时中断';el('capacity-note').textContent='资源信息暂时不可用，正在重试。';el('capacity-note').dataset.tone='warn';}
}
function clearConnection(){
  if(heartbeat)clearInterval(heartbeat);if(reconnect)clearTimeout(reconnect);
  if(socket){socket.onclose=null;socket.close();socket=null;}
  heartbeat=null;reconnect=null;latestFrame=null;
  el<HTMLButtonElement>('retry-connection').hidden=true;
}
function selectRoom(id:string){
  if(id===activeRoom)return;
  clearConnection();streamGeneration++;activeRoom=id;localStorage.setItem('longlive.room',id);
  firstFrameMs=null;renderedFrames=0;messages.clear();el('messages').replaceChildren();el('danmaku-layer').replaceChildren();
  context.clearRect(0,0,canvas.width,canvas.height);el('stage-placeholder').hidden=false;el('stream-fps').textContent='— fps';el('stream-latency').textContent='共享实时画面';
  const room=rooms.find(r=>r.id===id);if(room)updateRoom(room);connectStream(id,streamGeneration);
}
function connectStream(id:string,generation:number){
  if(generation!==streamGeneration)return;
  connectedAt=performance.now();
  el('stream-status').textContent='正在连接直播画面';
  const ws=new WebSocket(`${location.protocol==='https:'?'wss':'ws'}://${location.host}/api/v1/rooms/${encodeURIComponent(id)}/stream`);
  socket=ws;ws.binaryType='arraybuffer';
  const ping=()=>{if(ws.readyState===WebSocket.OPEN)ws.send(JSON.stringify({type:'ping',client_time:performance.now(),rendered_frames:renderedFrames,first_frame_ms:firstFrameMs}));};
  ws.onopen=()=>{el<HTMLButtonElement>('retry-connection').hidden=true;el('stream-status').textContent='已连接，等待画面';ping();heartbeat=setInterval(ping,5000);};
  ws.onmessage=(event)=>{
    if(generation!==streamGeneration)return;
    if(event.data instanceof ArrayBuffer){latestFrame=event.data;void drawLatest(generation);return;}
    const data=JSON.parse(event.data);
    if(data.type==='snapshot'){
      messages.clear();el('messages').replaceChildren();updateRoom(data.room);for(const item of data.history)appendMessage(item,false);if(!data.history.length)showEmpty();
    }else if(data.type==='prompt'){appendMessage(data.prompt,true);el('message-count').textContent=`${data.prompt.seq} 条弹幕`;}
    else if(data.type==='prompt_status'){appendMessage(data.prompt,false);if(data.prompt.status==='sent')el('current-prompt').textContent=data.prompt.text;}
    else if(data.type==='room_state'){updateRoom(data.room);if(data.room.state==='STARTING'){renderedFrames=0;firstFrameMs=null;connectedAt=performance.now();}}
    else if(data.type==='viewers'){el('viewer-count').textContent=`${data.count} 人正在观看`;}
    else if(data.type==='pong'){if(data.room)updateRoom(data.room);}
    else if(data.type==='error'){el<HTMLButtonElement>('retry-connection').hidden=false;el('stream-status').textContent='房间连接遇到问题，可尝试重新连接';toast(data.message||'房间连接遇到问题，可稍后重试');}
  };
  ws.onclose=()=>{
    if(generation!==streamGeneration)return;
    if(heartbeat)clearInterval(heartbeat);heartbeat=null;el<HTMLButtonElement>('retry-connection').hidden=false;el('stream-status').textContent='画面连接断开，正在自动重试';
    reconnect=setTimeout(()=>connectStream(id,generation),1800);
  };
  ws.onerror=()=>{if(generation!==streamGeneration)return;el<HTMLButtonElement>('retry-connection').hidden=false;el('stream-status').textContent='连接遇到问题，正在恢复';};
}
function retryConnection(){
  if(!activeRoom)return;
  clearConnection();
  connectStream(activeRoom,streamGeneration);
}
async function drawLatest(generation:number){
  if(decoding)return;
  decoding=true;
  try{
    while(latestFrame && generation===streamGeneration){
      const packet=latestFrame;latestFrame=null;
      const size=new DataView(packet).getUint32(0);
      const meta=JSON.parse(new TextDecoder().decode(new Uint8Array(packet,4,size))) as FrameMeta;
      if(meta.room_id!==activeRoom)continue;
      const bitmap=await createImageBitmap(new Blob([packet.slice(4+size)],{type:'image/jpeg'}));
      if(generation!==streamGeneration){bitmap.close();break;}
      if(canvas.width!==bitmap.width||canvas.height!==bitmap.height){canvas.width=bitmap.width;canvas.height=bitmap.height;}
      context.drawImage(bitmap,0,0);bitmap.close();renderedFrames++;
      canvas.dataset.frameSeq=String(meta.frame_seq);canvas.dataset.roomId=meta.room_id;canvas.dataset.renderedFrames=String(renderedFrames);
      if(firstFrameMs===null){firstFrameMs=Math.round(performance.now()-connectedAt);el('stream-latency').textContent=`首帧 ${(firstFrameMs/1000).toFixed(1)}s`;}
      el('stage-placeholder').hidden=true;el('stream-status').textContent='正在接收画面';el('stream-fps').textContent=`${meta.source_fps.toFixed(1)} fps · 源收帧`;
    }
  }catch{el('stream-status').textContent='正在等待下一帧';}
  finally{decoding=false;if(latestFrame)void drawLatest(streamGeneration);}
}
function showEmpty(){const empty=document.createElement('div');empty.className='chat-empty';empty.innerHTML='<span>✧</span><p>灵感从你开始</p><small>发送第一条提示词</small>';el('messages').append(empty);}
function appendMessage(prompt:Prompt,animate:boolean){
  let item=messages.get(prompt.id);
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
  const status=item.querySelector<HTMLElement>('.message-status')!;status.textContent=statusLabels[prompt.status]||prompt.status;status.title=statusExplanations[prompt.status]||'';status.className=`message-status ${prompt.status}`;
}
input.oninput=()=>{el('char-count').textContent=`${input.value.length} / 1500`;};
input.onkeydown=(event)=>{if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){event.preventDefault();el<HTMLFormElement>('prompt-form').requestSubmit();}};
el<HTMLFormElement>('prompt-form').onsubmit=async(event)=>{
  event.preventDefault();const text=input.value.trim(),roomId=activeRoom;if(!text||!roomId||submitting)return;
  if(!pendingRequest||pendingRequest.roomId!==roomId||pendingRequest.payload.text!==text)pendingRequest={roomId,payload:{client_id:clientId,message_id:crypto.randomUUID(),nickname,text}};
  const request=pendingRequest;submitting=true;el<HTMLButtonElement>('send-prompt').disabled=true;
  try{
    const prompt=await api<Prompt>(`/api/v1/rooms/${encodeURIComponent(roomId)}/prompts`,{method:'POST',body:JSON.stringify(request.payload)});
    if(activeRoom===roomId){appendMessage(prompt,false);if(input.value.trim()===text){input.value='';el('char-count').textContent='0 / 1500';}}
    pendingRequest=null;
  }catch(error){toast((error as Error).message+'，可再次发送重试');}
  finally{submitting=false;el<HTMLButtonElement>('send-prompt').disabled=rooms.find(r=>r.id===activeRoom)?.state!=='LIVE';}
};
el('toggle-danmaku').onclick=()=>{danmakuEnabled=!danmakuEnabled;el('toggle-danmaku').textContent=`弹幕 ${danmakuEnabled?'开':'关'}`;el('toggle-danmaku').setAttribute('aria-pressed',String(danmakuEnabled));if(!danmakuEnabled)el('danmaku-layer').replaceChildren();};
el('fullscreen').onclick=()=>{if(document.fullscreenElement)void document.exitFullscreen();else void el('stage').requestFullscreen();};
el('edit-name').onclick=()=>{const value=window.prompt('你的昵称（最多 24 个字）',nickname)?.trim();if(value){nickname=value.slice(0,24);localStorage.setItem('longlive.nickname',nickname);el('nickname-label').textContent=nickname;}};
document.querySelectorAll<HTMLButtonElement>('[data-prompt]').forEach(button=>button.onclick=()=>{input.value=button.dataset.prompt!;input.dispatchEvent(new Event('input'));input.focus();});
el('room-toggle').onclick=async()=>{if(!activeRoom)return;const room=rooms.find(r=>r.id===activeRoom);try{await api(`/api/v1/rooms/${activeRoom}/${room?.state==='LIVE'?'stop':'start'}`,{method:'POST'});await refresh();}catch(error){toast((error as Error).message);}};
el('retry-connection').onclick=retryConnection;
const dialog=el<HTMLDialogElement>('create-dialog');
el('new-room').onclick=()=>{if(availableSlots)dialog.showModal();else toast(`${resourceBlockedText()||'当前没有可用的生成资源。'}你仍然可以加入已有直播间；等待资源回收完成或先停止一个直播间后再试。`);};
el('close-dialog').onclick=()=>dialog.close();
el<HTMLFormElement>('create-form').onsubmit=async(event)=>{
  event.preventDefault();const form=event.currentTarget as HTMLFormElement;const button=form.querySelector<HTMLButtonElement>('[type=submit]')!;button.disabled=true;
  try{const values=Object.fromEntries(new FormData(form));const room=await api<Room>('/api/v1/rooms',{method:'POST',headers:{'Idempotency-Key':crypto.randomUUID()},body:JSON.stringify(values)});rooms.push(room);dialog.close();form.reset();selectRoom(room.id);await refresh();}
  catch(error){toast((error as Error).message);}finally{button.disabled=false;}
};
window.addEventListener('pagehide',clearConnection);
void refresh();setInterval(()=>void refresh(),5000);
