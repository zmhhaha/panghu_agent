let root;
export function mount(value){root=value;root.innerHTML='<svg width="640" height="360"><rect x="200" y="328" width="240" height="12" fill="#773cb5"/></svg>';}
export function renderAt(context){root.querySelector('rect').setAttribute('width',240+context.local_frame);}
export function dispose(){root.replaceChildren();root=null;}
