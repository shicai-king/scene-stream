import {type CapacityInfo,download,node,stateLabels,timestampName} from './shared';

type PromptMetrics={accepted:number;sent:number;superseded:number;expired:number;failed:number;pending:number;send_latency_samples:number;send_latency_mean_ms:number|null;send_latency_p95_ms:number|null};
type RoomPerformance={room_id:string;name:string;backend:string|null;state:string;viewers:number;source_fps:number|null;relay_fps:number|null;viewer_render_fps_mean:number|null;viewer_render_samples:number;relay_frames:number;first_frame_ms:number|null;prompts:PromptMetrics};
type Sample={sampled_at_utc:string;uptime_s:number;active_rooms:number;total_viewers:number;capacity:CapacityInfo;rooms:RoomPerformance[]};
const value=(number:number|null,unit='')=>number===null?'—':`${number.toFixed(1)}${unit}`;
const $=<T extends HTMLElement>(id:string)=>document.getElementById(id) as T;
const colors=['#80dcc2','#b4a0ff','#eebf82'];
const keys=['source_fps','relay_fps','viewer_render_fps_mean'] as const;
const csvCell=(raw:string|number|null)=>{
  let text=String(raw??'');if(typeof raw==='string'&&/^[\s]*[=+\-@]/.test(text))text="'"+text;
  return '"'+text.replace(/"/g,'""')+'"';
};

export class MonitorPanel{
  private samples:Sample[]=[];
  private timer:ReturnType<typeof setInterval>|null=null;
  private request:AbortController|null=null;
  private visible=false;
  private optionSignature='';
  private chart=$<HTMLCanvasElement>('monitor-chart');
  private selector=$<HTMLSelectElement>('monitor-room');
  constructor(){
    this.selector.onchange=()=>this.drawChart();
    $('monitor-export').onclick=()=>this.exportCsv();
    $('monitor-clear').onclick=()=>{this.samples=[];this.render();};
    $('monitor-refresh').onclick=()=>void this.refresh();
    new ResizeObserver(()=>{if(this.visible)this.drawChart();}).observe(this.chart);
  }
  show(){if(this.visible)return;this.visible=true;void this.refresh();this.timer=setInterval(()=>void this.refresh(),2000);}
  hide(){this.visible=false;if(this.timer)clearInterval(this.timer);this.timer=null;this.request?.abort();this.request=null;}
  async refresh(){
    if(!this.visible||this.request)return;
    const req=new AbortController();this.request=req;
    const timeout=setTimeout(()=>req.abort(),8000);
    try{
      const response=await fetch('/api/v1/metrics',{signal:req.signal,cache:'no-store'});
      if(!response.ok)throw new Error(`HTTP ${response.status}`);
      const sample=await response.json() as Sample;
      if(!this.visible||this.request!==req)return;
      const prev=this.samples.at(-1);
      // Do not mix samples from different service incarnations.
      if(prev&&sample.uptime_s<prev.uptime_s)this.samples=[];
      this.samples.push(sample);if(this.samples.length>300)this.samples.shift();
      this.render();
      $('monitor-status').textContent=`更新于 ${new Date(sample.sampled_at_utc).toLocaleTimeString('zh-CN')}`;$('monitor-status').dataset.tone='ok';
    }catch{
      if(this.visible&&this.request===req){$('monitor-status').textContent='暂时无法获取新数据 · 保留已有记录';$('monitor-status').dataset.tone='warn';}
    }finally{clearTimeout(timeout);if(this.request===req)this.request=null;}
  }
  private render(){
    const sample=this.samples.at(-1);
    $('monitor-count').textContent=`已记录 ${this.samples.length} / 300 个采样点`;
    $<HTMLButtonElement>('monitor-export').disabled=!sample;
    const body=$('monitor-rows');body.replaceChildren();
    for(const id of ['monitor-active','monitor-viewers','monitor-uptime','monitor-first','monitor-prompts','monitor-terminal'])$(id).textContent='—';
    $('monitor-capacity').replaceChildren();$('monitor-prompt-bar').replaceChildren();$('monitor-capacity-label').textContent='—';
    if(!sample){this.drawChart();return;}
    const cap=sample.capacity;
    $('monitor-capacity-label').textContent=`${cap.available_slots} 路可分配 / ${cap.effective_limit} 路并发上限`;
    for(const [name,count,tone] of [['空闲',cap.free_slots,'free'],['生成中',cap.active_sessions,'busy'],['准备中',cap.reserved_sessions,'reserved'],['回收中',cap.resetting_slots,'resetting'],['隔离',cap.quarantined_slots,'quarantined']] as const){
      const tile=node('div','capacity-tile');tile.dataset.state=tone;tile.append(node('span','',name),node('strong','',String(count)));$('monitor-capacity').append(tile);
    }
    $('monitor-active').textContent=`${sample.active_rooms} / ${sample.capacity.slots.length}`;
    $('monitor-viewers').textContent=String(sample.total_viewers);
    $('monitor-uptime').textContent=`${Math.floor(sample.uptime_s/60)} 分 ${Math.floor(sample.uptime_s%60)} 秒`;
    const first=sample.rooms.filter(r=>r.state==='LIVE'&&r.first_frame_ms!==null).map(r=>r.first_frame_ms!);
    $('monitor-first').textContent=first.length?value(first.reduce((a,b)=>a+b,0)/first.length/1000,' s'):'—';
    const totals=sample.rooms.reduce((a,r)=>({accepted:a.accepted+r.prompts.accepted,sent:a.sent+r.prompts.sent,superseded:a.superseded+r.prompts.superseded,expired:a.expired+r.prompts.expired,failed:a.failed+r.prompts.failed,pending:a.pending+r.prompts.pending}),{accepted:0,sent:0,superseded:0,expired:0,failed:0,pending:0});
    $('monitor-prompts').textContent=String(totals.accepted);
    const terminal=[['sent',totals.sent],['superseded',totals.superseded],['expired',totals.expired],['failed',totals.failed],['pending',totals.pending]] as const;
    for(const [state,count] of terminal){if(count){const bar=node('span');bar.dataset.state=state;bar.style.flex=String(count);$('monitor-prompt-bar').append(bar);}}
    $('monitor-terminal').textContent=`投递 ${totals.sent} · 替代 ${totals.superseded} · 过期 ${totals.expired} · 失败 ${totals.failed} · 待投递 ${totals.pending}`;
    const signature=JSON.stringify(sample.rooms.map(r=>[r.room_id,r.name]));
    if(signature!==this.optionSignature){
      this.optionSignature=signature;const selected=this.selector.value;
      const options=sample.rooms.map(r=>{const option=node('option','',r.name);option.value=r.room_id;return option;});
      this.selector.replaceChildren(...options);if(options.some(o=>o.value===selected))this.selector.value=selected;
    }
    for(const r of sample.rooms){
      const row=node('tr');row.dataset.roomId=r.room_id;
      const cells=[r.name,`${stateLabels[r.state]||r.state} · ${r.backend==='mock'?'模拟':(r.backend==='scope'||r.backend==='shared')?'真实模型':'—'}`,String(r.viewers),value(r.source_fps),value(r.relay_fps),value(r.viewer_render_fps_mean),r.first_frame_ms===null?'—':value(r.first_frame_ms/1000,' s'),String(r.prompts.accepted),String(r.prompts.sent),value(r.prompts.send_latency_p95_ms,' ms')];
      for(const text of cells)row.append(node('td','',text));body.append(row);
    }
    this.drawChart();
  }
  private drawChart(){
    const width=Math.max(280,this.chart.clientWidth),height=220,ratio=Math.min(window.devicePixelRatio||1,2);
    this.chart.width=Math.round(width*ratio);this.chart.height=Math.round(height*ratio);
    const ctx=this.chart.getContext('2d');if(!ctx)return;ctx.scale(ratio,ratio);
    const roomId=this.selector.value, recent=this.samples.slice(-30),rows=recent.map(s=>s.rooms.find(r=>r.room_id===roomId));
    const maxValue=Math.max(24,...rows.flatMap(r=>r?keys.map(k=>r[k]??0):[]));const top=Math.ceil(maxValue/4)*4;
    const left=40,right=width-12,bottom=height-28,upper=24;ctx.font='11px system-ui';ctx.fillStyle='#a5b2c9';ctx.strokeStyle='#29374c';
    for(let i=0;i<=4;i++){const y=bottom-(bottom-upper)*i/4;ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(right,y);ctx.stroke();ctx.fillText(String(Math.round(top*i/4)),4,y+3);}
    ctx.fillText('帧/秒',4,12);ctx.fillText('最早',left,bottom+20);ctx.fillText('最新',right-26,bottom+20);
    if(rows.length<2){ctx.fillText('等待连续采样…',left+12,upper+26);return;}
    // Keep gaps for missing/inactive/unsupported metrics instead of inventing zeroes.
    for(let k=0;k<keys.length;k++){
      ctx.beginPath();ctx.strokeStyle=colors[k];ctx.setLineDash([[],[7,4],[2,3]][k]);ctx.lineWidth=2;let started=false;
      for(let i=0;i<rows.length;i++){const v=rows[i]?.[keys[k]];if(v==null){started=false;continue;}const x=left+(right-left)*i/(rows.length-1),y=bottom-(bottom-upper)*v/top;if(started)ctx.lineTo(x,y);else{ctx.moveTo(x,y);started=true;}}
      ctx.stroke();
    }
  }
  private exportCsv(){
    if(!this.samples.length)return;
    const headers=['sampled_at_utc','uptime_s','active_rooms','total_viewers','configured_instances','available_slots','room_id','room_name','backend','state','viewers','source_fps','relay_fps','viewer_render_fps_mean','viewer_render_samples','relay_frames','first_frame_ms','prompts_accepted','prompts_sent','prompts_superseded','prompts_expired','prompts_failed','prompts_pending','send_latency_samples','send_latency_mean_ms','send_latency_p95_ms'];
    const lines=[headers.map(csvCell).join(',')];
    for(const s of this.samples)for(const r of s.rooms){const p=r.prompts;lines.push([s.sampled_at_utc,s.uptime_s,s.active_rooms,s.total_viewers,s.capacity.slots.length,s.capacity.available_slots,r.room_id,r.name,r.backend,r.state,r.viewers,r.source_fps,r.relay_fps,r.viewer_render_fps_mean,r.viewer_render_samples,r.relay_frames,r.first_frame_ms,p.accepted,p.sent,p.superseded,p.expired,p.failed,p.pending,p.send_latency_samples,p.send_latency_mean_ms,p.send_latency_p95_ms].map(csvCell).join(','));}
    download(new Blob(['\ufeff'+lines.join('\r\n')+'\r\n'],{type:'text/csv;charset=utf-8'}),`scene-stream-metrics-${timestampName()}.csv`);
  }
}
