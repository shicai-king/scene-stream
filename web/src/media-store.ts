/** Browser-local capture catalog. Metadata and binary data commit atomically. */
export type CaptureInfo={name:string;room:string;backend:string;kind:'image'|'video';width:number;height:number;createdAt:number;durationMs?:number};
export type MediaAsset=CaptureInfo&{id:string;size:number;mime:string;thumbnail:Blob|null};
export const MAX_ASSETS=60, MAX_LIBRARY_BYTES=256*1024*1024;

function open():Promise<IDBDatabase>{
  return new Promise((resolve,reject)=>{
    const request=indexedDB.open('longlive-captures',1);
    request.onupgradeneeded=()=>{
      request.result.createObjectStore('catalog',{keyPath:'id'});
      request.result.createObjectStore('files');
    };
    request.onerror=()=>reject(request.error);
    let blocked=false;
    request.onblocked=()=>{blocked=true;reject(new Error('素材库被其他页面占用'));};
    request.onsuccess=()=>{if(blocked)request.result.close();else resolve(request.result);};
  });
}
function requestResult<T>(request:IDBRequest<T>):Promise<T>{
  return new Promise((resolve,reject)=>{request.onsuccess=()=>resolve(request.result);request.onerror=()=>reject(request.error);});
}
function completed(transaction:IDBTransaction):Promise<void>{
  return new Promise((resolve,reject)=>{transaction.oncomplete=()=>resolve();transaction.onabort=()=>reject(transaction.error||new Error('素材库事务已取消'));transaction.onerror=()=>reject(transaction.error||new Error('素材库操作失败'));});
}
export async function listAssets():Promise<MediaAsset[]>{
  const db=await open();
  try{return (await requestResult<MediaAsset[]>(db.transaction('catalog').objectStore('catalog').getAll())).sort((a,b)=>b.createdAt-a.createdAt);}
  finally{db.close();}
}
export async function readAsset(id:string):Promise<Blob|undefined>{
  const db=await open();
  try{return await requestResult<Blob|undefined>(db.transaction('files').objectStore('files').get(id));}
  finally{db.close();}
}
export async function saveAsset(info:CaptureInfo,blob:Blob,thumbnail:Blob|null):Promise<void>{
  const db=await open();
  try{
    const tx=db.transaction(['catalog','files'],'readwrite'),catalog=tx.objectStore('catalog');
    const done=completed(tx);
    const entries=catalog.getAll() as IDBRequest<MediaAsset[]>;
    let limit=false;
    // Keep the quota check and writes inside the same transaction, even across tabs.
    entries.onsuccess=()=>{
      const assets=entries.result;
      if(assets.length>=MAX_ASSETS||assets.reduce((sum,a)=>sum+a.size+(a.thumbnail?.size||0),0)+blob.size+(thumbnail?.size||0)>MAX_LIBRARY_BYTES){
        limit=true;tx.abort();return;
      }
      const id=crypto.randomUUID();
      catalog.add({...info,id,size:blob.size,mime:blob.type,thumbnail});
      tx.objectStore('files').add(blob,id);
    };
    try{await done;}catch(error){if(limit)throw new Error('素材库已满，请删除不需要的素材');throw error;}
    window.dispatchEvent(new Event('longlive:media-changed'));
  }finally{db.close();}
}
export async function deleteAsset(id:string):Promise<void>{
  const db=await open();
  try{
    const tx=db.transaction(['catalog','files'],'readwrite'),done=completed(tx);
    tx.objectStore('catalog').delete(id);tx.objectStore('files').delete(id);
    await done;window.dispatchEvent(new Event('longlive:media-changed'));
  }finally{db.close();}
}
export function canvasThumbnail(canvas:HTMLCanvasElement):Promise<Blob|null>{
  const preview=document.createElement('canvas'),scale=Math.min(1,320/canvas.width,180/canvas.height);
  preview.width=Math.max(1,Math.round(canvas.width*scale));preview.height=Math.max(1,Math.round(canvas.height*scale));
  preview.getContext('2d')?.drawImage(canvas,0,0,preview.width,preview.height);
  return new Promise(resolve=>preview.toBlob(resolve,'image/jpeg',.75));
}
