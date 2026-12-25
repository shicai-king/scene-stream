export type Room = {id:string;name:string;color:string;state:string;backend:string|null;viewers:number;current_prompt:string;frame_seq:number;source_frames:number;source_fps:number;first_frame_ms:number|null;error:string|null;prompt_seq:number;persisted:boolean};
export type Prompt = {id:string;seq:number;nickname:string;text:string;status:string;accepted_at:string;sent_at:string|null};
export type FrameMeta = {room_id:string;frame_seq:number;source_frames:number;source_fps:number;width:number;height:number;scans?:number;corrections?:number;openings?:number;shot?:number};
export type Slot = {id:string;state:string;room_id:string|null;room_name:string|null;reason:string|null;state_s:number|null};
export type CapacityInfo = {total_slots:number;active_sessions:number;reserved_sessions:number;resetting_slots:number;quarantined_slots:number;free_slots:number;available_slots:number;effective_limit:number;reject_reason:string|null;slots:Slot[]};
export const stateLabels:Record<string,string> = {LIVE:'直播中',STARTING:'准备画面中',STOPPED:'未开播',CLOSING:'正在回收资源',FAILED:'连接异常'};
export const statusLabels:Record<string,string> = {accepted:'已提交',superseded:'已被更新的想法替代',sent:'已投递',expired:'已过期',failed:'投递失败'};
export function node<K extends keyof HTMLElementTagNameMap>(tag:K, className='', text=''):HTMLElementTagNameMap[K]{
  const item=document.createElement(tag);if(className)item.className=className;if(text)item.textContent=text;return item;
}
export function streamUrl(id:string){return `${location.protocol==='https:'?'wss':'ws'}://${location.host}/api/v1/rooms/${encodeURIComponent(id)}/stream`;}
export function parseFrame(packet:ArrayBuffer):{meta:FrameMeta;image:Blob}{
  if(packet.byteLength<5)throw new Error('Invalid frame packet');
  const size=new DataView(packet).getUint32(0);
  if(size===0||size>packet.byteLength-5)throw new Error('Invalid frame metadata');
  return {meta:JSON.parse(new TextDecoder().decode(new Uint8Array(packet,4,size))),image:new Blob([packet.slice(4+size)],{type:'image/jpeg'})};
}
export function download(blob:Blob,name:string){
  const url=URL.createObjectURL(blob), anchor=node('a');anchor.href=url;anchor.download=name;document.body.append(anchor);anchor.click();anchor.remove();setTimeout(()=>URL.revokeObjectURL(url),10_000);
}
export function timestampName(){return new Date().toISOString().replace(/[:.]/g,'-');}
export function safeFileName(name:string){return name.replace(/[^\p{L}\p{N}_-]/gu,'_').slice(0,60)||'room';}
