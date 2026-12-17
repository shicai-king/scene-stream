import {download,safeFileName,timestampName} from './shared';
import {canvasThumbnail,saveAsset,type CaptureInfo} from './media-store';

const MAX_SECONDS=120, MAX_BYTES=64*1024*1024;
export class CanvasCapture{
  private recorder:MediaRecorder|null=null;
  private stream:MediaStream|null=null;
  private chunks:Blob[]=[];
  private bytes=0;
  private timer:ReturnType<typeof setInterval>|null=null;
  private started=0;
  private ready=false;
  private name='room';
  private backend='unknown';
  private record:HTMLButtonElement;
  private snapshot:HTMLButtonElement;
  private status:HTMLElement;
  constructor(private canvas:HTMLCanvasElement,private notify:(text:string)=>void){
    this.record=document.getElementById('record-video') as HTMLButtonElement;
    this.snapshot=document.getElementById('capture-frame') as HTMLButtonElement;
    this.status=document.getElementById('recording-status')!;
    this.record.onclick=()=>{if(this.recorder)this.stop();else this.start();};
    this.snapshot.onclick=()=>this.takeSnapshot();
    this.update();
  }
  setReady(ready:boolean,name:string,backend:string|null){
    if(!ready&&this.recorder?.state==='recording')this.stop('直播或观看状态变化，已结束录制');
    const changed=this.ready!==ready;this.ready=ready;this.name=name;this.backend=backend||'unknown';if(changed)this.update();
  }
  private get supported(){return typeof MediaRecorder!=='undefined'&&typeof this.canvas.captureStream==='function';}
  private update(){
    const recording=this.recorder?.state==='recording';this.record.textContent=recording?'结束录制':'开始录制';this.record.dataset.recording=String(recording);
    this.record.disabled=recording?false:!this.ready||!this.supported||!!this.recorder;
    this.snapshot.disabled=!this.ready;this.record.title=this.supported?'录制本浏览器 Canvas 画面（无声）':'当前浏览器不支持 Canvas 视频录制';
    if(!this.supported)this.status.textContent='当前浏览器不支持视频录制，可使用截图。';
  }
  private start(){
    if(!this.ready||!this.supported||this.recorder)return;
    this.chunks=[];this.bytes=0;
    const base=`${safeFileName(this.name)}-${this.backend}-${timestampName()}`;
    try{
      const info:CaptureInfo={name:base,room:this.name,backend:this.backend,kind:'video',width:this.canvas.width,height:this.canvas.height,createdAt:Date.now()};
      const thumbnail=canvasThumbnail(this.canvas).catch(()=>null);
      this.stream=this.canvas.captureStream(24);
      const candidate=['video/webm;codecs=vp8','video/webm','video/mp4'].find(t=>MediaRecorder.isTypeSupported(t));
      const recorder=new MediaRecorder(this.stream,candidate?{mimeType:candidate,videoBitsPerSecond:2_000_000}:{videoBitsPerSecond:2_000_000});this.recorder=recorder;
      recorder.ondataavailable=e=>{if(this.recorder===recorder&&e.data.size){this.chunks.push(e.data);this.bytes+=e.data.size;if(this.bytes>=MAX_BYTES)this.stop('录像大小达到上限，已结束录制');}};
      recorder.onstop=()=>{
        if(this.recorder!==recorder)return;
        const type=recorder.mimeType||this.chunks[0]?.type||'video/webm';
        const result=new Blob(this.chunks,{type});info.durationMs=performance.now()-this.started;this.cleanup();
        if(result.size){info.name=`${base}.${type.includes('mp4')?'mp4':'webm'}`;download(result,info.name);this.status.textContent='录像已生成，正在保存到本地素材库…';void this.archive(info,result,thumbnail);}
        else this.status.textContent='没有可保存的画面，请重新录制。';
      };
      recorder.onerror=()=>{if(this.recorder!==recorder)return;this.notify('录制遇到错误，已停止');this.cleanup();this.status.textContent='录制失败，请重新尝试。';};
      recorder.start(1000);this.started=performance.now();this.status.textContent='录制中 · 0 秒';
      this.timer=setInterval(()=>{const seconds=Math.floor((performance.now()-this.started)/1000);this.status.textContent=`录制中 · ${seconds} / ${MAX_SECONDS} 秒`;if(seconds>=MAX_SECONDS)this.stop('录制达到两分钟上限');},1000);
      this.update();
    }catch{this.cleanup();this.notify('无法启动录制，请尝试 Chromium 浏览器。');}
  }
  stop(reason?:string){if(this.recorder?.state==='recording'){if(reason)this.notify(reason);this.recorder.stop();if(this.timer)clearInterval(this.timer);this.timer=null;this.update();}}
  private cleanup(){if(this.timer)clearInterval(this.timer);this.timer=null;this.stream?.getTracks().forEach(t=>t.stop());this.stream=null;this.recorder=null;this.chunks=[];this.bytes=0;this.update();}
  private async archive(info:CaptureInfo,blob:Blob,thumbnail:Promise<Blob|null>){
    try{await saveAsset(info,blob,await thumbnail);this.notify('已下载，并保存到本地素材库');if(!this.recorder)this.status.textContent='已保存至素材库，也可在浏览器下载中查看。';}
    catch(error){this.notify(`已下载，素材库保存失败：${error instanceof Error?error.message:'存储不可用'}`);if(!this.recorder)this.status.textContent='本地素材库保存失败，下载文件不受影响。';}
  }
  private takeSnapshot(){
    if(!this.ready)return;
    const info:CaptureInfo={name:`${safeFileName(this.name)}-${this.backend}-${timestampName()}.png`,room:this.name,backend:this.backend,kind:'image',width:this.canvas.width,height:this.canvas.height,createdAt:Date.now()};
    const thumbnail=canvasThumbnail(this.canvas).catch(()=>null);
    this.canvas.toBlob(blob=>{if(blob){download(blob,info.name);void this.archive(info,blob,thumbnail);}else this.notify('截图失败');},'image/png');
  }
}
