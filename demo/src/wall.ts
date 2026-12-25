import {type Room,type Prompt,node,parseFrame,stateLabels,statusLabels,streamUrl} from './shared';

type Identity={clientId:string;nickname:string};

class RoomTile{
  readonly element=node('article','wall-tile');
  private title=node('h2');private badge=node('span','wall-badge');private viewers=node('span','wall-meta');
  private canvas=node('canvas','wall-canvas');private overlay=node('div','wall-overlay','连接中…');
  private ctx=this.canvas.getContext('2d')!;private streamInfo=node('span','wall-meta','等待画面');
  private prompt=node('p','wall-current');private input=node('textarea');private send=node('button','primary-button','发送');
  private sendStatus=node('span','wall-meta');private retry=node('button','quiet-button','重新连接');
  private socket:WebSocket|null=null;private heartbeat:ReturnType<typeof setInterval>|null=null;private reconnect:ReturnType<typeof setTimeout>|null=null;
  private closed=false;private epoch=0;private packet:ArrayBuffer|null=null;private decoding=false;private rendered=0;private firstFrame:number|null=null;private connectedAt=0;
  private sending=false;private pending:{client_id:string;message_id:string;nickname:string;text:string}|null=null;
  private latestPromptId:string|null=null;
  // A terminal socket event can arrive before the submit reply identifies
  // its prompt. Keep only IDs and states for the current, bounded history.
  private terminalStatuses=new Map<string,string>();
  constructor(private room:Room,private identity:()=>Identity,private enter:(id:string)=>void,private notify:(text:string)=>void){
    this.element.dataset.roomId=room.id;
    const head=node('div','wall-tile-head');const left=node('div');left.append(this.title,this.viewers);const open=node('button','quiet-button','进入房间');open.onclick=()=>this.enter(this.room.id);head.append(left,this.badge,open);
    const stage=node('div','wall-stage');this.canvas.width=576;this.canvas.height=320;this.canvas.setAttribute('aria-label',`${room.name} 实时画面`);stage.append(this.canvas,this.overlay);
    const foot=node('div','wall-stream');this.retry.onclick=()=>this.reconnectNow();foot.append(this.streamInfo,this.retry);
    const form=node('form','wall-prompt-form');this.input.rows=2;this.input.maxLength=1500;this.input.placeholder='向此房间发送提示词';this.input.setAttribute('aria-label',`向${room.name}发送提示词`);this.send.type='submit';form.append(this.input,this.send);form.onsubmit=e=>{e.preventDefault();void this.submit();};
    this.element.append(head,stage,foot,this.prompt,form,this.sendStatus);this.update(room);this.connect();
  }
  update(room:Room){
    if(this.closed)return;
    const previous=this.room.state;this.room=room;this.title.textContent=room.name;this.viewers.textContent=`${room.viewers} 人观看 · ${room.backend==='mock'?'Mock 模拟':(room.backend==='scope'||room.backend==='shared')?'真实模型':'未分配实例'}`;
    this.badge.textContent=stateLabels[room.state]||room.state;this.badge.dataset.state=room.state;
    this.prompt.textContent=room.current_prompt?`最新投递：${room.current_prompt}`:'暂无提示词';
    this.send.disabled=room.state!=='LIVE'||this.sending;
    if(room.state==='STARTING'&&previous!=='STARTING'){this.epoch++;this.packet=null;this.firstFrame=null;this.rendered=0;this.canvas.dataset.renderedFrames='0';delete this.canvas.dataset.frameSeq;this.connectedAt=performance.now();this.ctx.clearRect(0,0,this.canvas.width,this.canvas.height);}
    if(room.state!=='LIVE'){
      this.overlay.hidden=false;this.overlay.textContent=room.error||stateLabels[room.state]||room.state;
      if(room.state!=='STARTING'&&previous!==room.state){this.epoch++;this.packet=null;}
    }else if(this.rendered>0&&this.socket?.readyState===WebSocket.OPEN)this.overlay.hidden=true;
  }
  private connect(){
    if(this.closed)return;
    this.connectedAt=performance.now();this.rendered=0;this.firstFrame=null;this.overlay.hidden=false;this.overlay.textContent='连接中…';this.streamInfo.textContent='等待画面';
    const socket=new WebSocket(streamUrl(this.room.id));this.socket=socket;socket.binaryType='arraybuffer';let pingInterval=5000;
    const valid=()=>!this.closed&&this.socket===socket;
    const ping=()=>{if(valid()&&socket.readyState===WebSocket.OPEN)socket.send(JSON.stringify({type:'ping',client_time:performance.now(),rendered_frames:this.rendered,first_frame_ms:this.firstFrame}));};
    const schedule=()=>{if(this.heartbeat)clearInterval(this.heartbeat);this.heartbeat=setInterval(ping,pingInterval);};
    socket.onopen=()=>{if(!valid())return;this.streamInfo.textContent='已连接，等待首帧';ping();schedule();};
    socket.onmessage=e=>{
      if(!valid())return;
      if(e.data instanceof ArrayBuffer){this.packet=e.data;void this.draw();return;}
      try{
        const msg=JSON.parse(e.data);
        if(msg.type==='snapshot'){
          if(typeof msg.heartbeat_interval_s==='number'&&msg.heartbeat_interval_s>0){pingInterval=msg.heartbeat_interval_s*1000;schedule();}
          if(msg.room)this.update(msg.room);
          for(const prompt of (msg.history as Prompt[]|undefined)??[])this.updateStatus(prompt);
        }else if(msg.type==='room_state'||msg.type==='pong'){if(msg.room)this.update(msg.room);}
        else if(msg.type==='viewers')this.update({...this.room,viewers:msg.count});
        else if(msg.type==='prompt_status'){
          this.updateStatus(msg.prompt);
          if(msg.prompt.status==='sent'){this.room.current_prompt=msg.prompt.text;this.prompt.textContent=`最新投递：${msg.prompt.text}`;}
        }else if(msg.type==='error')this.streamInfo.textContent=msg.message||'连接失败';
      }catch{this.streamInfo.textContent='收到无法识别的事件';}
    };
    socket.onclose=e=>{
      if(!valid())return;
      this.epoch++;this.packet=null;if(this.heartbeat)clearInterval(this.heartbeat);this.heartbeat=null;
      this.overlay.hidden=false;this.overlay.textContent='画面连接已断开';this.streamInfo.textContent=e.code===1008?'无法加入，可手动重试':'自动重连中…';
      if(e.code!==1008)this.reconnect=setTimeout(()=>this.connect(),2000);
    };
    socket.onerror=()=>{if(valid())this.streamInfo.textContent='连接异常';};
  }
  private async draw(){
    if(this.decoding)return;this.decoding=true;
    try{
      while(this.packet&&!this.closed){
        const packet=this.packet,epoch=this.epoch;this.packet=null;
        const {meta,image}=parseFrame(packet);if(meta.room_id!==this.room.id)continue;
        const bitmap=await createImageBitmap(image);
        if(this.closed||epoch!==this.epoch){bitmap.close();continue;}
        if(this.room.state!=='LIVE'&&this.room.state!=='STARTING'){bitmap.close();continue;}
        if(this.canvas.width!==bitmap.width||this.canvas.height!==bitmap.height){this.canvas.width=bitmap.width;this.canvas.height=bitmap.height;}
        this.ctx.drawImage(bitmap,0,0);bitmap.close();this.rendered++;
        this.canvas.dataset.roomId=meta.room_id;this.canvas.dataset.frameSeq=String(meta.frame_seq);this.canvas.dataset.renderedFrames=String(this.rendered);
        if(this.firstFrame===null)this.firstFrame=Math.round(performance.now()-this.connectedAt);
        this.overlay.hidden=true;this.streamInfo.textContent=`服务端收图 ${meta.source_fps.toFixed(1)} 帧/秒 · 首帧 ${(this.firstFrame/1000).toFixed(2)} s`;
      }
    }catch{if(!this.closed)this.streamInfo.textContent='等待下一帧';}
    finally{this.decoding=false;if(this.packet&&!this.closed)void this.draw();}
  }
  private updateStatus(prompt:Prompt){
    if(prompt.status!=='accepted'){
      this.terminalStatuses.set(prompt.id,prompt.status);
      if(this.terminalStatuses.size>150)this.terminalStatuses.delete(this.terminalStatuses.keys().next().value!);
    }
    if(prompt.id!==this.latestPromptId)return;
    const status=this.terminalStatuses.get(prompt.id)??prompt.status;
    this.sendStatus.textContent=`${statusLabels[status]||status}${status==='sent'?' · 不代表画面已经改变':''}`;
  }
  private async submit(){
    const text=this.input.value.trim();if(this.closed||!text||this.sending||this.room.state!=='LIVE')return;
    const identity=this.identity();if(!this.pending||this.pending.text!==text)this.pending={client_id:identity.clientId,message_id:crypto.randomUUID(),nickname:identity.nickname,text};
    this.sending=true;this.latestPromptId=null;this.send.disabled=true;this.sendStatus.textContent='正在提交…';
    try{
      const response=await fetch(`/api/v1/rooms/${encodeURIComponent(this.room.id)}/prompts`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(this.pending)});
      const data=await response.json();if(!response.ok)throw new Error(data.error?.message||`HTTP ${response.status}`);
      if(this.closed)return;this.pending=null;this.latestPromptId=data.id;this.updateStatus(data);if(this.input.value.trim()===text)this.input.value='';
      // Only request history if the delivery state is still unknown.
      if(this.terminalStatuses.has(data.id))return;
      try{
        const historyResponse=await fetch(`/api/v1/rooms/${encodeURIComponent(this.room.id)}/history?after_seq=${Math.max(0,data.seq-1)}`);
        if(historyResponse.ok&&!this.closed){const history=await historyResponse.json() as Prompt[];const latest=history.find(p=>p.id===this.latestPromptId);if(latest)this.updateStatus(latest);}
      }catch{/* The prompt was sent. Subsequent events will reconcile its status. */}
    }catch(error){if(!this.closed)this.sendStatus.textContent=`${(error as Error).message} · 可重试`;}
    finally{this.sending=false;this.send.disabled=this.room.state!=='LIVE';}
  }
  private clearSocket(){this.epoch++;this.packet=null;if(this.heartbeat)clearInterval(this.heartbeat);if(this.reconnect)clearTimeout(this.reconnect);this.heartbeat=null;this.reconnect=null;const socket=this.socket;this.socket=null;if(socket){socket.onclose=null;socket.close();}}
  private reconnectNow(){if(!this.closed){this.clearSocket();this.connect();}}
  close(){this.closed=true;this.clearSocket();this.element.remove();}
}

export class RoomWall{
  private selected=new Set<string>();private tiles=new Map<string,RoomTile>();private rooms:Room[]=[];private visible=false;private selectionInitialized=false;private pickerSignature='';
  private picker=document.getElementById('wall-picker')!;private grid=document.getElementById('wall-grid')!;
  constructor(private identity:()=>Identity,private enter:(id:string)=>void,private notify:(text:string)=>void){}
  show(rooms:Room[]){this.visible=true;this.update(rooms);}
  hide(){this.visible=false;for(const tile of this.tiles.values())tile.close();this.tiles.clear();this.grid.replaceChildren();}
  update(rooms:Room[]){
    this.rooms=rooms;if(!this.visible)return;
    for(const id of this.selected)if(!rooms.some(r=>r.id===id))this.selected.delete(id);
    if(!this.selectionInitialized&&rooms.length){this.selectionInitialized=true;for(const r of [...rooms.filter(r=>r.state==='LIVE'),...rooms.filter(r=>r.state!=='LIVE')].slice(0,2))this.selected.add(r.id);}
    const signature=JSON.stringify(rooms.map(r=>[r.id,r.name]));if(signature!==this.pickerSignature){this.pickerSignature=signature;this.renderPicker();}else this.syncPicker();
    for(const [id,tile] of this.tiles)if(!this.selected.has(id)){tile.close();this.tiles.delete(id);}
    for(const r of rooms){if(!this.selected.has(r.id))continue;const tile=this.tiles.get(r.id);if(tile)tile.update(r);else{const added=new RoomTile(r,this.identity,this.enter,this.notify);this.tiles.set(r.id,added);this.grid.append(added.element);}}
    this.grid.dataset.count=String(this.tiles.size);document.getElementById('wall-empty')!.hidden=this.tiles.size!==0;
  }
  private renderPicker(){
    this.picker.replaceChildren();
    for(const r of this.rooms){const label=node('label','wall-choice'),input=node('input');input.type='checkbox';input.value=r.id;input.checked=this.selected.has(r.id);input.onchange=()=>{if(input.checked){if(this.selected.size>=4){input.checked=false;this.notify('最多同时查看四个房间');return;}this.selected.add(r.id);}else this.selected.delete(r.id);this.update(this.rooms);};label.append(input,document.createTextNode(r.name));this.picker.append(label);}
    this.syncPicker();
  }
  private syncPicker(){for(const input of this.picker.querySelectorAll('input')){input.checked=this.selected.has(input.value);input.disabled=!input.checked&&this.selected.size>=4;}document.getElementById('wall-count')!.textContent=`${this.selected.size} / 4`;}
}
