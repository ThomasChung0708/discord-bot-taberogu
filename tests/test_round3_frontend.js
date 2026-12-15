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
(async()=>{await testAdmin();await testShared();await testPublic();})().catch(error=>{console.error(error);process.exitCode=1;});

