/* In-memory DOM contract tests: no browser, packages, real DB or network. */
'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
function node(tag='div') {
  return {tagName:tag.toUpperCase(),value:'',checked:false,files:[],hidden:false,disabled:false,children:[],dataset:{},attrs:{},handlers:{},
    classList:{add(){},remove(){},toggle(){}},
    addEventListener(type,fn){(this.handlers[type]??=[]).push(fn);},
    append(...children){this.children.push(...children);},replaceChildren(...children){this.children=children;},
    setAttribute(key,value){this.attrs[key]=value;},removeAttribute(key){delete this.attrs[key];},
    focus(){},setCustomValidity(value){this.validationMessage=value;},reportValidity(){return !this.validationMessage;},
    prepend(...children){this.children.unshift(...children);},
    showModal(){this.open=true;},
    querySelector(){return this.submit;}
  };
}
async function testAdmin() {
  const nodes=new Map();
  for(const match of fs.readFileSync('templates/admin.html','utf8').matchAll(/\bid="([^"]+)"/g))nodes.set(match[1],Object.assign(node(),{id:match[1]}));
  for(const element of nodes.values()){let value='';Object.defineProperty(element,'value',{get:()=>value,set:next=>{value=String(next);}});}
  const get=id=>{assert(nodes.has(id),`Unknown node ${id}`);return nodes.get(id);};
  const submit=node('button');get('editorForm').submit=submit;
  const inputIds=['name','categoryInput','areaInput','recommendedBy','visitStatusInput','tabelogStatusInput','keywordsInput','lunchBudget','dinnerBudget','lunchMin','lunchMax','dinnerMin','dinnerMax','businessHours','tabelogUrl','googleMapsUrl','latitudeInput','longitudeInput','imageUrl','imageFile','comments','newComment'];
  get('editorForm').elements=[...inputIds.map(get),submit];
  const legacy='  legacy\nsecond line\n\n  ';
  const first={id:1,name:'喫茶',category:'咖啡',area:'京都',comments:legacy,tags:['喫茶'],keywords:['喫茶'],comment_items:[{comment:'formal',created_by:'Admin',created_at:'2026-11-21'}],lunch_budget_min:0};
  const shops=[first,{...first,id:2,name:'麺屋'}];
  const requests=[];const confirmations=[];let allowDiscard=false;let pendingPut=null;
  const N={$:get,t:(zh)=>zh,el:(tag,cls,text)=>Object.assign(node(tag),{className:cls,textContent:text}),
    fillSelect(){},comments(){},status(target,text){target.textContent=text;},safeImageUrl:()=>'',safeUrl:()=>'',debounce:fn=>fn,
    json:(method,payload)=>({method,body:JSON.stringify(payload)}),
    async request(url,options={}) {
      requests.push({url,options});
      if(options.method==='PUT'){
        const payload=JSON.parse(options.body);
        await new Promise(resolve=>{pendingPut=resolve;});Object.assign(first,payload);return structuredClone(first);
      }
      if(options.method==='POST' && url==='/api/patrol-tabelog'){
        return {ok:true,checked:3,changed:2,coords_updated:1,closed:[{id:1,name:'閉店拉麵',tabelog_status:'closed',relocated_url:null}],relocated:[{id:2,name:'搬遷壽司',tabelog_status:'relocated',relocated_url:'https://tabelog.com/tokyo/new/'}],paused:[]};
      }
      if(url.startsWith('/api/admin/restaurants?'))return {restaurants:structuredClone(shops),areas:['京都'],categories:['咖啡']};
      if(url.startsWith('/api/admin/restaurants/'))return structuredClone(shops.find(shop=>String(shop.id)===url.split('/').pop()));
      throw new Error(`Unexpected request ${url}`);
    }
  };
  const workbench=node();
  const document={querySelector:()=>workbench,querySelectorAll:()=>get('restaurantList').children,addEventListener(){},createTextNode:text=>({textContent:text})};
  const context={URLSearchParams,Notebook:N,document,window:{addEventListener(){}},location:{replace(){}},confirm:text=>{confirmations.push(text);return allowDiscard;},console};
  vm.runInNewContext(fs.readFileSync('static/js/admin.js','utf8'),context);
  const settle=async()=>{for(let i=0;i<12;i++)await Promise.resolve();};
  async function fire(target,event,extra={}){for(const fn of target.handlers[event]||[])fn({target,preventDefault(){},...extra});await settle();}
  await settle();await fire(get('restaurantList').children[0],'click');
  assert.equal(get('name').value,'喫茶');assert.equal(get('lunchMin').value,'0','Zero budget survives');
  get('newComment').value='unfinished note';get('imageFile').files=[{name:'draft.png'}];
  await fire(get('restaurantList').children[1],'click');
  assert.equal(confirmations.length,1,'Switching with a note/file draft must ask');assert.equal(get('name').value,'喫茶','Cancel preserves current editor');
  get('name').value='Updated';await fire(get('editorForm'),'input',{target:get('name')});
  await fire(get('editorForm'),'submit',{submitter:submit});
  assert(pendingPut,'PUT starts');assert(get('name').disabled&&get('newComment').disabled,'Pending mutation locks fields');
  const put=requests.find(row=>row.options.method==='PUT');const payload=JSON.parse(put.options.body);
  assert(!Object.hasOwn(payload,'comments'),'Editor PUT omits legacy comments');assert.equal(payload.name,'Updated');assert.equal(payload.lunch_budget_min,0);assert.equal(payload.visit_status,'wishlist');assert.equal(payload.tabelog_status,'open');assert.equal(payload.latitude,null);assert.equal(payload.longitude,null);
  pendingPut();await settle();
  assert.equal(get('newComment').value,'unfinished note','Saving fields preserves comment draft');assert.equal(get('imageFile').files.length,1,'Saving fields preserves selected file');
  assert(!get('name').disabled,'Controls restored after success');assert.equal(first.comment_items.length,1,'Save preserves formal comments');
  allowDiscard=true;await fire(get('restaurantList').children[1],'click');assert.equal(get('name').value,'麺屋');assert.equal(get('newComment').value,'');
  get('lunchMin').value='2000';get('lunchMax').value='1000';const count=requests.filter(row=>row.options.method==='PUT').length;
  await fire(get('editorForm'),'submit',{submitter:submit});assert.equal(requests.filter(row=>row.options.method==='PUT').length,count,'Invalid budget range never submits');
  assert(get('lunchMax').validationMessage,'Invalid range explains correction');
  await fire(get('restaurantList').children[0],'click');assert.equal(get('lunchMax').validationMessage,'','Switching shops clears stale validity');
  get('latitudeInput').value='35.6895';get('longitudeInput').value='';
  await fire(get('editorForm'),'submit',{submitter:submit});assert.equal(requests.filter(row=>row.options.method==='PUT').length,count,'Half-filled coordinates never submit');
  assert(get('longitudeInput').validationMessage,'Missing longitude explains paired requirement');
  await fire(get('editorForm'),'input',{target:get('longitudeInput')});assert.equal(get('longitudeInput').validationMessage,'','Input clears coordinate validity');
  get('latitudeInput').value='95';get('longitudeInput').value='139.6917';
  await fire(get('editorForm'),'submit',{submitter:submit});assert.equal(requests.filter(row=>row.options.method==='PUT').length,count,'Out-of-range latitude never submits');
  assert(get('latitudeInput').validationMessage,'Out-of-range latitude sets validity');
  get('visitStatusInput').value='visited';get('tabelogStatusInput').value='relocated';get('latitudeInput').value='35.6895';get('longitudeInput').value='139.6917';
  await fire(get('editorForm'),'submit',{submitter:submit});
  assert.equal(requests.filter(row=>row.options.method==='PUT').length,count+1,'Valid status and paired coordinates submit');
  const secondPut=JSON.parse(requests.filter(row=>row.options.method==='PUT').at(-1).options.body);
  assert.equal(secondPut.visit_status,'visited');assert.equal(secondPut.tabelog_status,'relocated');
  assert.equal(secondPut.latitude,35.6895);assert.equal(secondPut.longitude,139.6917);
  pendingPut();await settle();
  get('visitStatusFilter').value='visited';await fire(get('visitStatusFilter'),'change');
  assert(requests.at(-1).url.includes('visit_status=visited'),'Admin visit status filter sends query param');
  await fire(get('patrolTabelog'),'click');
  const patrolReq=requests.find(row=>row.url==='/api/patrol-tabelog');
  assert(patrolReq&&patrolReq.options.method==='POST','Patrol button posts to /api/patrol-tabelog');
  assert.equal(JSON.parse(patrolReq.options.body).limit,5,'Patrol button uses limit 5');
  assert(get('maintenanceStatus').textContent.includes('已巡檢 3 間'),'Patrol status reports checked count');
  assert(get('maintenanceStatus').textContent.includes('補座標 1 間'),'Patrol status reports coords count');
  assert(get('maintenanceStatus').textContent.includes('閉店拉麵'),'Patrol status lists closed shop name');
  assert(get('maintenanceStatus').textContent.includes('搬遷壽司'),'Patrol status lists relocated shop name');
  console.log('PASS admin: draft guards, omitted legacy payload, zero budget, slow-save lock, draft retention, range, coordinate/status validation and patrol');
}

function sharedContext(nodes=new Map()) {
  const document={documentElement:{},body:{dataset:{page:'public'}},
    getElementById:id=>{assert(nodes.has(id),`Unknown node ${id}`);return nodes.get(id);},
    querySelectorAll:()=>[],addEventListener(){},createElement:node,createTextNode:text=>({textContent:text})};
  const context={document,window:{},URL,URLSearchParams,setTimeout,clearTimeout,AbortController,
    location:{href:'http://fixture/',search:'',pathname:'/'},history:{replaceState(){}},console};
  vm.runInNewContext(fs.readFileSync('static/js/notebook.js','utf8'),context);
  context.Notebook=context.window.Notebook;
  return context;
}
const text=node=>[node.textContent||'',...(node.children||[]).map(text)].join('');
async function testShared() {
  const context=sharedContext(), N=context.Notebook;
  for(const url of ['javascript:alert(1)','data:text/html,x','//evil.test','https://','']) {
    const result=N.link('店家連結',url,true);
    assert.equal(result.tagName,'SPAN','Rejected URLs render as plain text');
    assert.equal(result.textContent,'店家連結');
    assert(!('href' in result));assert(!('target' in result));
  }
  for(const url of ['https://example.com/shop','/?shop=1','/map?shop=1']) {
    const result=N.link('Shop',url,true);
    assert.equal(result.tagName,'A');assert.equal(result.href,url);
    assert.equal(result.target,'_blank');assert.equal(result.rel,'noopener noreferrer');
  }
  for(const status of [502,503,200]) {
    context.fetch=async()=>new Response('<html>upstream error</html>',{status});
    await assert.rejects(N.request('/api/restaurants'),error=>{
      assert.equal(error.status,status);
      assert(error.message.includes(`(${status})`),'Invalid JSON shows the response status');
      assert(!error.message.includes('網路'),'An HTTP response is not a network failure');
      return true;
    });
  }
  context.fetch=async()=>new Response(JSON.stringify({detail:'請修正資料'}),{status:400});
  await assert.rejects(N.request('/api/restaurants'),error=>error.status===400&&error.message==='請修正資料');
  context.fetch=async()=>new Response('null',{status:500});
  await assert.rejects(N.request('/api/restaurants'),error=>error.status===500&&error.message.includes('(500)'));
  context.fetch=async()=>new Response(JSON.stringify({restaurants:[]}));
  assert.equal(JSON.stringify(await N.request('/api/restaurants')),'{"restaurants":[]}');
  vm.runInNewContext('fetch=async()=>{throw new TypeError("offline");}',context);
  await assert.rejects(N.request('/api/restaurants'),error=>error.message.includes('網路'));
  vm.runInNewContext('fetch=async()=>{const error=new Error();error.name="AbortError";throw error;}',context);
  await assert.rejects(N.request('/api/restaurants'),error=>error.message.includes('網路'));
  let redirected='';context.location.pathname='/admin';context.location.replace=url=>{redirected=url;};
  context.fetch=async()=>new Response('<html>expired</html>',{status:401});
  await assert.rejects(N.request('/api/admin/restaurants'),error=>error.message.includes('登入已過期'));
  assert.equal(redirected,'/admin');
  console.log('PASS shared: unsafe links become text, safe links survive, HTTP/JSON errors show status, API details and network/session handling');
}
async function testPublic() {
  const nodes=new Map();
  for(const match of fs.readFileSync('templates/public.html','utf8').matchAll(/\bid="([^"]+)"/g))nodes.set(match[1],node());
  const context=sharedContext(nodes), N=context.Notebook, get=N.$;
  const metadata=node();
  const comment={comment:'Note body',created_by:'Private creator',author_label:'friend-ABCDEF',created_at:'2026-11-21'};
  for(const author of ['Private creator','Admin','Google Sheet']) {
    N.comments(metadata,[{...comment,created_by:author}]);
    const meta=metadata.children[0].children[0];
    assert.equal(meta.children.length,1,'Public comment metadata contains only a date');
    assert.equal(meta.children[0].tagName,'TIME');
    assert.equal(text(meta),'2026-11-21');
    assert.equal(meta.children[0].dateTime,'2026-11-21');
  }
  N.comments(metadata,[comment],true);
  assert.equal(text(metadata.children[0].children[0]),'Private creator · 2026-11-21','Admin retains creator');
  const shops=[{id:1,name:'No budgets',visit_status:'wishlist',tabelog_status:'open',is_open_now:true,is_open_sunday:true},
    {id:2,name:'Lunch',lunch_budget_text:'￥1,000',visit_status:'visited',tabelog_status:'closed',is_open_now:false,is_open_sunday:false},
    {id:3,name:'Dinner',dinner_budget_text:'￥2,000',visit_status:'wishlist',tabelog_status:'open',is_open_now:false,is_open_sunday:false},
    {id:4,name:'Both',lunch_budget_text:'￥3,000',dinner_budget_text:'￥4,000',visit_status:'visited',tabelog_status:'open',is_open_now:null,is_open_sunday:null}];
  const publicUrls=[];
  let returnEmpty=false;
  N.request=async url=>{
    publicUrls.push(url);
    if(url.startsWith('/api/restaurants?'))return {restaurants:returnEmpty?[]:shops,areas:[],categories:[]};
    if(url.endsWith('/comments'))return {comments:[comment]};
    return shops.find(shop=>String(shop.id)===url.split('/').pop());
  };
  vm.runInNewContext(fs.readFileSync('static/js/public.js','utf8'),context);
  const settle=async()=>{for(let i=0;i<16;i++)await Promise.resolve();};
  await settle();
  const rows=get('grid').children;
  const prices=rows.map(row=>row.children[2]);
  assert.equal(prices[0].children.length,1,'Missing budgets use one quiet line');
  assert.equal(prices[0].children[0].className,'muted');
  assert.equal(text(prices[0]),'預算未記錄');
  assert.equal(text(prices[1]),'午餐￥1,000晚餐未記錄');
  assert.equal(text(prices[2]),'午餐未記錄晚餐￥2,000');
  assert.equal(text(prices[3]),'午餐￥3,000晚餐￥4,000');
  assert(text(rows[0].children[1]).includes('想去'),'Wishlist badge renders inside shop info');
  assert(text(rows[0].children[1]).includes('營業中'),'Open-now badge renders inside shop info');
  assert(text(rows[0].children[1]).includes('週日有開'),'Sunday-open badge renders inside shop info');
  assert(text(rows[1].children[1]).includes('已吃過'),'Visited badge renders inside shop info');
  assert(text(rows[1].children[1]).includes('閉店'),'Closed Tabelog badge renders inside shop info');
  assert(text(rows[2].children[1]).includes('休息中'),'Closed-now badge renders inside shop info');
  assert(!text(rows[3].children[1]).includes('營業中')&&!text(rows[3].children[1]).includes('休息中'),'Null open status renders no open-hours badge');
  rows[0].handlers.click[0]();await settle();
  const facts=get('detailContent').children.find(child=>child.tagName==='DL');
  assert.equal(facts.children.length,3,'Missing detail budgets share one fact with hours and recommender');
  assert.equal(text(facts.children[0]),'預算未記錄');
  assert(text(get('detailContent')).includes('想去'),'Detail modal renders visit status outside detail-facts');
  assert(text(get('detailContent')).includes('營業中'),'Detail modal renders open-now badge outside detail-facts');
  get('visitStatus').value='visited';for(const fn of get('visitStatus').handlers.change||[])fn();await settle();
  assert(publicUrls.at(-1).includes('visit_status=visited'),'Public visitStatus filter sends query param');
  get('openNow').checked=true;for(const fn of get('openNow').handlers.change||[])fn();await settle();
  assert(publicUrls.at(-1).includes('open_now=1'),'Public openNow checkbox sends open_now=1');
  get('openSunday').checked=true;returnEmpty=true;for(const fn of get('openSunday').handlers.change||[])fn();await settle();
  assert(publicUrls.at(-1).includes('open_sunday=1'),'Public openSunday checkbox sends open_sunday=1');
  const clearBtn=get('listState').children.find(child=>child.tagName==='BUTTON');
  assert(clearBtn,'Empty state renders clear filters button');
  returnEmpty=false;for(const fn of clearBtn.handlers.click||[])fn();await settle();
  assert.equal(get('openNow').checked,false,'Clear button resets openNow');
  assert.equal(get('openSunday').checked,false,'Clear button resets openSunday');
  assert(!publicUrls.at(-1).includes('open_now=')&&!publicUrls.at(-1).includes('open_sunday='),'Cleared request omits open filters');
  console.log('PASS public: date-only comments, admin creators, single missing-budget line, recorded budgets, status/open badges, open filters and detail');
}
function selectNode() {
  const el=node('select');
  let selected='';
  const syncValue=()=>{
    const values=el.children.map(option=>String(option.value??''));
    if(!values.includes(selected))selected=values[0]??'';
  };
  el.replaceChildren=(...children)=>{el.children=children;syncValue();};
  el.append=(...children)=>{el.children.push(...children);};
  Object.defineProperty(el,'value',{
    get:()=>selected,
    set:next=>{
      const candidate=String(next);
      const values=el.children.map(option=>String(option.value??''));
      if(values.includes(candidate))selected=candidate;
      else selected=values[0]??'';
    }
  });
  return el;
}

function makePublicRig({initialUrl='http://fixture/',shops=[],areas=['渋谷','新宿'],categories=['咖啡廳','拉麵'],clipboard=null}={}) {
  const nodes=new Map();
  const template=fs.readFileSync('templates/public.html','utf8');
  for(const match of template.matchAll(/<([a-z]+)\b[^>]*\bid="([^"]+)"[^>]*>/gi)) {
    const [,tag,id]=match;
    const item=tag.toLowerCase()==='select'?selectNode():node(tag);
    item.id=id;
    const classes=new Set();
    item.classList={
      add:name=>classes.add(name),
      remove:name=>classes.delete(name),
      toggle:(name,force)=>force===undefined?(classes.has(name)?(classes.delete(name),false):(classes.add(name),true)):(force?(classes.add(name),true):(classes.delete(name),false)),
      contains:name=>classes.has(name)
    };
    const zhMatch=match[0].match(/data-zh="([^"]+)"/);
    const jaMatch=match[0].match(/data-ja="([^"]+)"/);
    if(zhMatch)item.dataset.zh=zhMatch[1];
    if(jaMatch)item.dataset.ja=jaMatch[1];
    if(id==='shopDetail') {
      item.close=()=>{if(!item.open)return;item.open=false;for(const fn of item.handlers.close||[])fn();};
    }
    nodes.set(id,item);
  }
  const initialOption=(value='')=>Object.assign(node('option'),{value});
  nodes.get('area').replaceChildren(initialOption(''));
  nodes.get('category').replaceChildren(initialOption(''));
  nodes.get('visitStatus').replaceChildren(initialOption(''),initialOption('wishlist'),initialOption('visited'));
  const langButtons=['zh','ja'].map(lang=>Object.assign(node('button'),{dataset:{language:lang}}));
  const docHandlers={};
  const winHandlers={};
  const document={
    documentElement:{},body:{dataset:{page:'public'}},
    getElementById:id=>{assert(nodes.has(id),`Unknown node ${id}`);return nodes.get(id);},
    querySelectorAll:selector=>{
      if(selector==='[data-language]')return langButtons;
      if(selector==='[data-zh]')return Array.from(nodes.values()).filter(item=>'zh' in item.dataset);
      if(selector==='[data-testid="shop-open"]')return nodes.get('grid').children;
      return [];
    },
    addEventListener(type,fn){(docHandlers[type]??=[]).push(fn);},
    dispatchEvent(event){for(const fn of docHandlers[event.type]||[])fn(event);},
    createElement:tag=>{
      const created=node(tag);
      const classes=new Set();
      created.classList={
        add:name=>classes.add(name),
        remove:name=>classes.delete(name),
        toggle:(name,force)=>force===undefined?(classes.has(name)?(classes.delete(name),false):(classes.add(name),true)):(force?(classes.add(name),true):(classes.delete(name),false)),
        contains:name=>classes.has(name)
      };
      return created;
    },
    createTextNode:value=>({textContent:value})
  };
  const parsed=new URL(initialUrl);
  const location={href:parsed.href,search:parsed.search,pathname:parsed.pathname};
  const replaceCalls=[];
  const history={
    replaceState(_state,_title,nextUrl){
      const resolved=new URL(String(nextUrl),location.href);
      location.href=resolved.href;
      location.search=resolved.search;
      location.pathname=resolved.pathname;
      replaceCalls.push(resolved.href);
    }
  };
  const timers=new Map();
  let nextTimerId=1;
  const fakeSetTimeout=(fn,delay)=>{
    const id=nextTimerId++;
    timers.set(id,{fn,delay});
    return id;
  };
  const fakeClearTimeout=id=>{timers.delete(id);};
  const flushTimers=()=>{
    for(const [id,entry] of Array.from(timers.entries())){timers.delete(id);entry.fn();}
  };
  const windowObj={
    addEventListener(type,fn){(winHandlers[type]??=[]).push(fn);},
    dispatchPopstate(nextUrl){
      const resolved=new URL(nextUrl,location.href);
      location.href=resolved.href;
      location.search=resolved.search;
      location.pathname=resolved.pathname;
      for(const fn of winHandlers.popstate||[])fn({type:'popstate'});
    }
  };
  const context={
    document,window:windowObj,URL,URLSearchParams,Event,
    setTimeout:fakeSetTimeout,clearTimeout:fakeClearTimeout,AbortController,
    location,history,console
  };
  if(clipboard!==null)context.navigator={clipboard};
  vm.runInNewContext(fs.readFileSync('static/js/notebook.js','utf8'),context);
  context.Notebook=context.window.Notebook;
  context.Notebook.debounce=fn=>fn;
  const requests=[];
  let returnEmpty=false;
  context.Notebook.request=async url=>{
    requests.push(url);
    if(url.startsWith('/api/restaurants?'))return {restaurants:returnEmpty?[]:shops,areas,categories};
    if(url.endsWith('/comments'))return {comments:[]};
    return shops.find(shop=>String(shop.id)===url.split('/').pop());
  };
  vm.runInNewContext(fs.readFileSync('static/js/public.js','utf8'),context);
  const settle=async()=>{for(let i=0;i<16;i++)await Promise.resolve();};
  return {
    context,N:context.Notebook,get:context.Notebook.$,location,replaceCalls,requests,
    langButtons,flushTimers,settle,setEmpty:flag=>{returnEmpty=flag;},
    popstate:url=>windowObj.dispatchPopstate(url)
  };
}

async function testPublicDeepLinkAndShare() {
  const shops=[
    {id:1,name:'新宿拉麵',area:'新宿',category:'拉麵',visit_status:'visited',tabelog_status:'open',is_open_now:true,is_open_sunday:true},
    {id:2,name:'渋谷喫茶',area:'渋谷',category:'咖啡廳',visit_status:'wishlist',tabelog_status:'open',is_open_now:false,is_open_sunday:true}
  ];
  const copied=[];
  const initial='http://fixture/?q=%E6%8B%89%E9%BA%B5&area=%E6%96%B0%E5%AE%BF&category=%E6%8B%89%E9%BA%B5&visit=visited&open_now=1&open_sunday=1&shop=2';
  const rig=makePublicRig({
    initialUrl:initial,
    shops,
    clipboard:{writeText:async value=>{copied.push(value);}}
  });
  await rig.settle();
  const {get,requests,location,replaceCalls,langButtons,flushTimers,settle,setEmpty,popstate}=rig;
  assert.equal(get('keyword').value,'拉麵','Initial q hydrates keyword input');
  assert.equal(get('area').value,'新宿','Initial area survives fillSelect with browser-faithful select');
  assert.equal(get('category').value,'拉麵','Initial category survives fillSelect with browser-faithful select');
  assert.equal(get('visitStatus').value,'visited','Initial visit hydrates visitStatus select');
  assert.equal(get('openNow').checked,true,'Initial open_now hydrates checkbox');
  assert.equal(get('openSunday').checked,true,'Initial open_sunday hydrates checkbox');
  const firstListUrl=new URL(requests[0],'http://fixture');
  assert.equal(firstListUrl.pathname,'/api/restaurants');
  assert.equal(firstListUrl.searchParams.get('keyword'),'拉麵','First list request uses hydrated keyword');
  assert.equal(firstListUrl.searchParams.get('area'),'新宿','First list request uses hydrated area');
  assert.equal(firstListUrl.searchParams.get('category'),'拉麵','First list request uses hydrated category');
  assert.equal(firstListUrl.searchParams.get('visit_status'),'visited','First list request uses hydrated visit_status');
  assert.equal(firstListUrl.searchParams.get('open_now'),'1','First list request uses hydrated open_now');
  assert.equal(firstListUrl.searchParams.get('open_sunday'),'1','First list request uses hydrated open_sunday');
  assert.equal(get('shopDetail').open,true,'Initial shop query opens detail modal');
  assert(requests.includes('/api/restaurants/2'),'Initial shop query fetches matching restaurant');

  get('keyword').value='喫茶';
  for(const fn of get('keyword').handlers.input||[])fn();
  await settle();
  get('area').value='渋谷';
  for(const fn of get('area').handlers.change||[])fn();
  await settle();
  get('category').value='咖啡廳';
  for(const fn of get('category').handlers.change||[])fn();
  await settle();
  get('visitStatus').value='wishlist';
  for(const fn of get('visitStatus').handlers.change||[])fn();
  await settle();
  get('openNow').checked=false;
  for(const fn of get('openNow').handlers.change||[])fn();
  await settle();
  let currentParams=new URL(location.href).searchParams;
  assert.equal(currentParams.get('q'),'喫茶','Keyword input syncs q param');
  assert.equal(currentParams.get('area'),'渋谷','Area change syncs area param');
  assert.equal(currentParams.get('category'),'咖啡廳','Category change syncs category param');
  assert.equal(currentParams.get('visit'),'wishlist','Visit change syncs visit param');
  assert.equal(currentParams.has('open_now'),false,'Unchecked open_now is omitted from URL');
  assert.equal(currentParams.get('open_sunday'),'1','Checked open_sunday remains in URL');
  assert.equal(currentParams.get('shop'),'2','Filter updates preserve open shop param');

  setEmpty(true);
  for(const fn of get('openSunday').handlers.change||[])fn();
  await settle();
  const clearBtn=get('listState').children.find(child=>child.tagName==='BUTTON');
  assert(clearBtn,'Empty state provides clear button');
  setEmpty(false);
  for(const fn of clearBtn.handlers.click||[])fn();
  await settle();
  currentParams=new URL(location.href).searchParams;
  assert.deepEqual(Array.from(currentParams.keys()),['shop'],'Clear filters removes filter params while preserving open shop');
  assert.equal(currentParams.get('shop'),'2','Clear filters keeps active shop id');

  for(const fn of get('closeDetail').handlers.click||[])fn();
  await settle();
  assert.equal(get('shopDetail').open,false,'Close button closes modal');
  assert.equal(location.search,'','Closing detail modal removes shop param');

  const replaceCountBeforePop=replaceCalls.length;
  popstate('http://fixture/?keyword=%E5%92%96%E5%95%A1&area=%E6%B8%8B%E8%B0%B7&visit_status=wishlist&open_sunday=1&shop=1');
  await settle();
  assert.equal(replaceCalls.length,replaceCountBeforePop,'popstate does not duplicate history entries');
  assert.equal(get('keyword').value,'咖啡','popstate restores legacy keyword alias');
  assert.equal(get('area').value,'渋谷','popstate restores area');
  assert.equal(get('visitStatus').value,'wishlist','popstate restores legacy visit_status alias');
  assert.equal(get('openSunday').checked,true,'popstate restores open_sunday');
  assert.equal(get('shopDetail').open,true,'popstate opens detail modal for shop param');
  assert(requests.includes('/api/restaurants/1'),'popstate loads requested shop');

  const listRequestsBeforeShopClose=requests.filter(url=>url.startsWith('/api/restaurants?')).length;
  popstate('http://fixture/?q=%E5%92%96%E5%95%A1&area=%E6%B8%8B%E8%B0%B7&visit=wishlist&open_sunday=1');
  await settle();
  assert.equal(replaceCalls.length,replaceCountBeforePop,'popstate modal close does not push or replace history');
  assert.equal(get('shopDetail').open,false,'popstate without shop closes open modal');
  assert.equal(requests.filter(url=>url.startsWith('/api/restaurants?')).length,listRequestsBeforeShopClose,'popstate changing only shop does not reload list');

  for(const fn of get('copyShareLink').handlers.click||[])fn();
  await settle();
  assert.equal(copied.at(-1),location.href,'Toolbar share button copies current filtered URL');
  assert.equal(get('copyShareLink').textContent,'已複製連結','Toolbar share button shows zh copied text');
  assert(get('copyShareLink').classList.contains('is-copied'),'Toolbar share button marks copied state');

  for(const fn of langButtons[1].handlers.click||[])fn();
  await settle();
  assert.equal(get('copyShareLink').textContent,'コピーしました','Language switch updates active copied text to ja');
  flushTimers();
  assert.equal(get('copyShareLink').textContent,'検索リンクをコピー','Toolbar share button resets to ja label');

  const firstRow=get('grid').children[0];
  for(const fn of firstRow.handlers.click||[])fn();
  await settle();
  const detailLinks=get('detailContent').children.find(child=>child.className==='detail-links');
  const detailShareBtn=detailLinks.children.find(child=>child.dataset?.testid==='copy-shop-link');
  assert(detailShareBtn,'Detail modal renders share button inside .detail-links');
  assert.equal(detailShareBtn.textContent,'お店のリンクをコピー','Detail share button uses ja label');
  for(const fn of detailShareBtn.handlers.click||[])fn();
  await settle();
  assert.equal(copied.at(-1),'http://fixture/?shop=1','Detail share button copies canonical shop URL');
  assert.equal(detailShareBtn.textContent,'コピーしました','Detail share button shows ja copied text');

  for(const fn of langButtons[0].handlers.click||[])fn();
  await settle();
  const zhDetailLinks=get('detailContent').children.find(child=>child.className==='detail-links');
  const zhDetailShareBtn=zhDetailLinks.children.find(child=>child.dataset?.testid==='copy-shop-link');
  assert.equal(zhDetailShareBtn.textContent,'已複製連結','Language switch updates detail copied text to zh');
  flushTimers();
  assert.equal(zhDetailShareBtn.textContent,'複製店家連結','Detail share button resets to zh label');

  const legacyRig=makePublicRig({
    initialUrl:'http://fixture/?keyword=%E5%92%96%E5%95%A1&area=%E6%B2%96%E7%B9%A9&visit=invalid&visit_status=visited',
    shops,
    clipboard:null
  });
  await legacyRig.settle();
  assert.equal(legacyRig.get('keyword').value,'咖啡','Legacy keyword hydrates input');
  assert.equal(legacyRig.get('area').value,'沖繩','Unknown initial area is safely preserved in select');
  assert.equal(legacyRig.get('visitStatus').value,'visited','Invalid visit falls back to valid visit_status');
  for(const fn of legacyRig.get('copyShareLink').handlers.click||[])fn();
  await legacyRig.settle();
  assert.equal(legacyRig.get('shareStatus').hidden,false,'Missing clipboard reveals inline fallback status');
  assert(legacyRig.get('shareStatus').textContent.includes('無法自動複製'),'Fallback status explains manual copy in zh');
  for(const fn of legacyRig.langButtons[1].handlers.click||[])fn();
  await legacyRig.settle();
  assert(legacyRig.get('shareStatus').textContent.includes('自動コピーできませんでした'),'Fallback status switches to ja');

  const rejectingRig=makePublicRig({
    initialUrl:'http://fixture/?shop=1',
    shops,
    clipboard:{writeText:async()=>{throw new Error('denied');}}
  });
  await rejectingRig.settle();
  const rejLinks=rejectingRig.get('detailContent').children.find(child=>child.className==='detail-links');
  const rejBtn=rejLinks.children.find(child=>child.dataset?.testid==='copy-shop-link');
  const rejStatus=rejLinks.children.find(child=>child.className==='share-status');
  for(const fn of rejBtn.handlers.click||[])fn();
  await rejectingRig.settle();
  assert.equal(rejStatus.hidden,false,'Rejected clipboard reveals inline detail fallback status');
  assert(rejStatus.textContent.includes('無法自動複製'),'Rejected clipboard shows zh fallback message');
}

(async()=>{await testAdmin();await testShared();await testPublic();await testPublicDeepLinkAndShare();console.log('PASS public deeplink & share: hydration, select preservation, URL sync, popstate, zh/ja copy & fallback');})().catch(error=>{console.error(error);process.exitCode=1;});

