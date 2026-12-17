import {download,node} from './shared';
import {deleteAsset,listAssets,readAsset,MAX_ASSETS,MAX_LIBRARY_BYTES,type MediaAsset} from './media-store';

const $=<T extends HTMLElement=HTMLElement>(id:string)=>document.getElementById(id) as T;
const sizeText=(size:number)=>size>=1024*1024?`${(size/1024/1024).toFixed(1)} MB`:`${Math.ceil(size/1024)} KB`;
export class MediaLibrary{
  private visible=false;
  private generation=0;
  private previewGeneration=0;
  private assets:MediaAsset[]=[];
  private urls:string[]=[];
  private previewUrl:string|null=null;
  private dialog=$<HTMLDialogElement>('media-preview');
  constructor(private notify:(message:string)=>void){
    $('library-search').oninput=()=>this.render();
    $('library-filter').onchange=()=>this.render();
    $('library-close').onclick=()=>this.dialog.close();
    this.dialog.onclose=()=>this.clearPreview();
    window.addEventListener('longlive:media-changed',()=>{if(this.visible)void this.refresh();});
  }
  show(){this.visible=true;void this.refresh();}
  hide(){this.visible=false;this.generation++;this.release();if(this.dialog.open)this.dialog.close();else this.clearPreview();}
  private release(){this.urls.forEach(url=>URL.revokeObjectURL(url));this.urls=[];$('library-grid').replaceChildren();}
  private clearPreview(){this.previewGeneration++;const body=$('preview-media');body.querySelector('video')?.pause();body.replaceChildren();if(this.previewUrl)URL.revokeObjectURL(this.previewUrl);this.previewUrl=null;}
  private async refresh(){
    const token=++this.generation;
    $('library-status').textContent='正在读取本地素材…';
    try{
      const assets=await listAssets();
      if(!this.visible||token!==this.generation)return;
      this.assets=assets;$('library-status').textContent=`${assets.length} / ${MAX_ASSETS} 个素材 · ${sizeText(assets.reduce((sum,a)=>sum+a.size+(a.thumbnail?.size||0),0))} / ${MAX_LIBRARY_BYTES/1024/1024} MB`;
      this.render();
    }catch{
      if(this.visible&&token===this.generation){this.assets=[];this.render();$('library-status').textContent='无法读取本地素材库；截图与录像仍可下载。';}
    }
  }
  private render(){
    if(!this.visible)return;
    this.release();
    const query=$<HTMLInputElement>('library-search').value.trim().toLowerCase(),kind=$<HTMLSelectElement>('library-filter').value;
    const filtered=this.assets.filter(asset=>(kind==='all'||asset.kind===kind)&&`${asset.room} ${asset.name}`.toLowerCase().includes(query));
    $('library-empty').hidden=filtered.length>0;
    $('library-empty').textContent=this.assets.length?'没有匹配的素材。':'还没有素材。在直播页截图或录像，素材会自动保存在这里。';
    for(const asset of filtered){
      const card=node('article','asset-card'),visual=node('button','asset-visual');visual.type='button';visual.setAttribute('aria-label',`预览 ${asset.name}`);
      if(asset.thumbnail){const img=node('img');const url=URL.createObjectURL(asset.thumbnail);this.urls.push(url);img.src=url;img.alt='';visual.append(img);}
      else visual.append(node('span','asset-fallback',asset.kind==='video'?'视频':'截图'));
      if(asset.kind==='video')visual.append(node('span','asset-play','▶'));
      visual.append(node('span','asset-type',asset.kind==='video'?`视频 · ${Math.max(1,Math.round((asset.durationMs||0)/1000))}s`:'截图'));
      visual.onclick=()=>void this.preview(asset);
      const body=node('div','asset-body'),title=node('h2','',asset.room),meta=node('p','asset-meta',`${asset.backend==='mock'?'Mock 模拟':asset.backend==='scope'?'真实模型':asset.backend} · ${asset.width} × ${asset.height} · ${sizeText(asset.size)}`);
      const date=node('p','asset-meta',new Date(asset.createdAt).toLocaleString('zh-CN'));
      const actions=node('div','asset-actions'),save=node('button','quiet-button','下载'),remove=node('button','quiet-button danger-button','删除');
      save.onclick=async()=>{try{const blob=await readAsset(asset.id);if(!blob)throw new Error();download(blob,asset.name);}catch{this.notify('素材无法读取，可能已被删除。');}};
      remove.onclick=async()=>{if(!window.confirm(`删除「${asset.room}」的这份本地素材？已下载的文件不受影响。`))return;try{await deleteAsset(asset.id);this.notify('已删除本地素材');}catch{this.notify('删除失败，请稍后重试。');}};
      actions.append(save,remove);body.append(title,meta,date,actions);card.append(visual,body);$('library-grid').append(card);
    }
  }
  private async preview(asset:MediaAsset){
    this.clearPreview();const token=this.previewGeneration;
    try{
      const blob=await readAsset(asset.id);
      if(!this.visible||token!==this.previewGeneration)return;
      if(!blob)throw new Error();
      this.previewUrl=URL.createObjectURL(blob);$('preview-title').textContent=asset.room;
      if(asset.kind==='video'){const media=node('video');media.controls=true;media.playsInline=true;media.src=this.previewUrl;$('preview-media').append(media);}
      else{const media=node('img');media.src=this.previewUrl;media.alt=asset.name;$('preview-media').append(media);}
      if(!this.dialog.open)this.dialog.showModal();
    }catch{if(this.visible&&token===this.previewGeneration)this.notify('无法预览此素材。');}
  }
}
