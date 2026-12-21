'use strict';
// 生产进度是人工确认的主档；聊天证据通过明确关联进入，不按关键词自动改状态。
function productionSelect(name, choices, selected){
 const select=node('select',{name});
 for(const choice of choices){const value=Array.isArray(choice)?choice[0]:choice,label=Array.isArray(choice)?choice[1]:choice;select.append(node('option',{value},label));}
 if(selected!==undefined)select.value=selected;
 return select;
}
function productionField(label,control){const field=node('label',{},label);field.append(control);return field;}
function productionFeedback(){return node('p',{class:'small production-feedback',role:'status','aria-live':'polite'});}
function masterEditor(kind,record){
 const order=kind==='order',editor=node('details',{class:'production-master-editor'});
 editor.append(node('summary',{},order?'修改生产单资料':'修改单件资料'));
 const form=node('form',{class:'stage-form'});
 const specs=order?[['title','生产单名称',160],['order_no','正式生产单号',80],['business_contact','业务对接人',80],['received_on','实际收单日期',10],['source_ref','生产单来源',300]]
  :[['piece_label','单件编号',80],['product_name','产品名称',160],['source_ref','单件来源',300]];
 const fields={};
 for(const [name,label,limit] of specs){const input=node('input',{name,maxlength:String(limit),type:name==='received_on'?'date':'text'});input.value=record[name]||'';fields[name]=input;form.append(productionField(label,input));}
 const button=node('button',{class:'primary',type:'submit'},'保存资料'),feedback=productionFeedback();form.append(button,feedback);
 productionSave(form,button,feedback,order?'/api/production/orders/'+encodeURIComponent(record.id):'/api/production/pieces/'+encodeURIComponent(record.id),()=>({...Object.fromEntries(Object.entries(fields).map(([name,input])=>[name,input.value])),expected_updated_at:record.updated_at||''}),order?null:record.id);
 editor.dataset.draftView=kind+':'+record.id;editor.append(form);trackDraft(form,kind+':'+record.id);return editor;
}
async function reloadProduction(openId,form){
 const epoch=invalidatePendingDataRefresh(),session=state.csrf;
 const fresh=await readDashboardPair(epoch,session);
 if(!fresh||epoch!==state.dataEpoch||form&&!draftRequestCurrent(form))return;
 applyDashboardPair(fresh,{force:true,productionOpenId:openId});
}
function productionSave(form,button,feedback,endpoint,body,openId){
 form.addEventListener('submit',async event=>{
  event.preventDefault();const submitted=draftSnapshot(form);button.disabled=true;feedback.textContent='正在保存…';feedback.className='small production-feedback';
  try{await api(endpoint,{method:'PATCH',body:body()});if(!draftRequestCurrent(form))return;acknowledgeDraft(form,submitted,endpoint.endsWith('/delivery')?{note:'',source_ref:''}:{});feedback.textContent='已保存，正在刷新…';try{await reloadProduction(openId,form);if(!draftRequestCurrent(form))return;showError('');}catch(error){feedback.textContent='已保存，但刷新失败：'+error.message+'；请点击刷新重试。';feedback.className='small error';}}
  catch(error){feedback.textContent=error.status===409?(error.message+'（请点上方“刷新”同步最新状态）'):error.message;feedback.className='small error';}
  finally{button.disabled=false;}
 });
}
function stageEditor(piece,stage,editable){
 const row=node('div',{class:'stage-row'});
 const heading=node('div',{class:'stage-heading'});
 heading.append(node('strong',{},stage.stage),node('span',{class:'stage-state','data-state':stage.state},stage.state));
 const latest=stage.updated_at?`${textDate(stage.updated_at)} · ${stage.updated_by||'人工更新'}${stage.basis?' · '+stage.basis:''}`:'尚无人工更新';
 const content=node('div',{class:'stage-content'});
 content.append(node('p',{class:'small muted'},latest));
 if(stage.note)content.append(node('p',{class:'small'},stage.note));
 if(stage.source_ref)content.append(node('p',{class:'small muted'},'依据：'+stage.source_ref));
 row.append(heading,content);
 if(!editable)return row;
 const editor=node('details',{class:'stage-editor'});
 editor.append(node('summary',{},'修改此工序'));
 const form=node('form',{class:'stage-form'});
 const status=productionSelect('state',state.production.states,stage.state);
 const basis=productionSelect('basis',['人工核对','现场进展','业务口头放行','厂内检查'],stage.basis||'人工核对');
 const note=node('textarea',{name:'note',rows:'2',maxlength:'2000',placeholder:'写明哪一件、哪一步、实际结果；合格/返工/暂缓/不适用必填'});note.value=stage.note||'';
 const source=node('input',{name:'source_ref',maxlength:'300',placeholder:'群名＋消息时间或现场记录；业务口头放行必填'});source.value=stage.source_ref||'';
 const fields=node('div',{class:'stage-form-grid'});
 fields.append(productionField('进度',status),productionField('依据类型',basis));
 const button=node('button',{class:'primary',type:'submit'},'保存工序'),feedback=productionFeedback();
 form.append(fields,productionField('具体说明',note),productionField('来源定位',source),button,feedback);
 productionSave(form,button,feedback,'/api/production/pieces/'+encodeURIComponent(piece.id)+'/stage',()=>({stage:stage.stage,state:status.value,basis:basis.value,note:note.value,source_ref:source.value,expected_updated_at:stage.updated_at||''}),piece.id);
 editor.dataset.draftView='stage:'+piece.id+':'+stage.stage;editor.append(form);trackDraft(form,editor.dataset.draftView);row.append(editor);return row;
}
function deliveryEditor(piece,editable){
 const block=node('section',{class:'delivery-block'});
 block.append(node('h4',{},'交付'),node('span',{class:'stage-state','data-state':piece.delivery_state},piece.delivery_state));
 if(!editable)return block;
 const editor=node('details',{class:'stage-editor'});editor.append(node('summary',{},'修改交付状态'));
 const form=node('form',{class:'stage-form'});
 const status=productionSelect('state',state.production.delivery_states,piece.delivery_state);
 const note=node('textarea',{name:'note',rows:'2',maxlength:'2000',placeholder:'填写实际交付凭据、部分交付范围或暂缓原因'});
 const source=node('input',{name:'source_ref',maxlength:'300',placeholder:'出货记录或对应群消息时间'});
 const button=node('button',{class:'primary',type:'submit'},'保存交付'),feedback=productionFeedback();
 form.append(productionField('交付状态',status),productionField('说明',note),productionField('来源定位',source),button,feedback);
 productionSave(form,button,feedback,'/api/production/pieces/'+encodeURIComponent(piece.id)+'/delivery',()=>({state:status.value,note:note.value,source_ref:source.value,expected_updated_at:piece.updated_at||''}),piece.id);
 editor.dataset.draftView='delivery:'+piece.id;editor.append(form);trackDraft(form,editor.dataset.draftView);block.append(editor);return block;
}
function buildLinkChoicesCache(){
 const productionItems=new Map((state.snapshot?.items||[]).map(item=>[item.id,item]));
 const salesItems=new Map((state.snapshot?.after_sales?.cases||[]).map(item=>[item.id,item]));
 const used=new Set((state.production?.orders||[]).flatMap(order=>(order.pieces||[]).flatMap(p=>(p.links||[]).map(link=>link.item_type+':'+link.item_id))));
 const choices=[...productionItems.values()].filter(item=>!used.has('production:'+item.id)).map(item=>['production:'+item.id,'生产 · '+item.title]);
 for(const item of salesItems.values())if(!used.has('after_sales:'+item.id))choices.push(['after_sales:'+item.id,'售后 · '+(item.product||item.observed||item.id)]);
 return {productionItems,salesItems,choices};
}
function linkEditor(piece,editable,cache){
 const block=node('section',{class:'production-links'});block.append(node('h4',{},'关联事项'));
 const {productionItems,salesItems,choices}=cache||buildLinkChoicesCache();
 for(const link of piece.links){const record=(link.item_type==='production'?productionItems:salesItems).get(link.item_id),row=node('div',{class:'production-link-row'});row.append(node('p',{class:'small'},`${link.item_type==='production'?'生产':'售后'} · ${record?.title||record?.observed||record?.product||link.item_id}`));if(editable){const button=node('button',{type:'button'},'解除关联'),feedback=productionFeedback();button.addEventListener('click',async()=>{if(!confirm('解除这条单件关联？原事项和工序记录仍保留。'))return;button.disabled=true;try{await api('/api/production/pieces/'+encodeURIComponent(piece.id)+'/unlink',{method:'PATCH',body:{item_type:link.item_type,item_id:link.item_id}});await reloadProduction(piece.id);}catch(error){feedback.textContent=error.message;feedback.className='small error';}finally{button.disabled=false;}});row.append(button,feedback);}block.append(row);}
 if(!piece.links.length)block.append(node('p',{class:'small muted'},'尚未关联生产或售后事项。'));
 if(!editable)return block;
 if(!choices.length)return block;
 const form=node('form',{class:'link-form'}),select=productionSelect('linked_record',choices),button=node('button',{type:'submit'},'关联到此单件'),feedback=productionFeedback();
 form.append(productionField('选择已有事项',select),button,feedback);
 productionSave(form,button,feedback,'/api/production/pieces/'+encodeURIComponent(piece.id)+'/link',()=>{const [item_type,...parts]=select.value.split(':');return {item_type,item_id:parts.join(':')};},piece.id);
 block.append(form);return block;
}
function productionPieceSummary(piece){
 const stages=piece.stages||[],complete=stages.filter(stage=>stage.state==='合格').length;
 const attentionStates=['待业务确认','返工','暂缓'];
 const blocked=stages.filter(stage=>attentionStates.includes(stage.state));
 const summary=node('summary',{class:'production-piece-summary'});
 summary.append(node('strong',{},piece.piece_label+' · '+piece.product_name),node('span',{class:'small'},`合格 ${complete}/6 · 交付 ${piece.delivery_state}`));
 if(blocked.length)summary.append(node('span',{class:'production-attention'},`${blocked.length} 道待处理`));
 const checkpoints=node('span',{class:'production-checkpoints'});
 for(const status of [...attentionStates,'未核对']){
  const matching=stages.filter(stage=>stage.state===status);
  if(matching.length)checkpoints.append(node('span',{class:'production-checkpoint'+(status==='未核对'?' muted':''),'data-state':status},`${status} ${matching.length} 道：${matching.map(stage=>stage.stage).join('、')}`));
 }
 if(!checkpoints.childNodes.length){
  let description='尚无工序记录';
  if(stages.length&&complete===stages.length)description=`${complete} 道工序均已记录为合格`;
  else if(stages.length)description=['进行中','未开始','不适用'].map(status=>{const count=stages.filter(stage=>stage.state===status).length;return count?`${status} ${count} 道`:'';}).filter(Boolean).join(' · ')||'请展开核对工序记录';
  checkpoints.append(node('span',{class:'production-checkpoint muted'},description));
 }
 summary.append(checkpoints);return summary;
}
const productionAttentionStates=['待业务确认','返工','暂缓','未核对'];
function productionPieceHasAttention(piece,status){return productionAttentionStates.includes(status)&&(piece.stages||[]).some(stage=>stage.state===status);}
function productionOrderAttention(order){return productionAttentionStates.map(status=>({status,count:(order.pieces||[]).filter(piece=>productionPieceHasAttention(piece,status)).length}));}
function productionAttentionPieces(order){
 const attention=state.productionAttention;
 return attention?.orderId===order.id&&productionAttentionStates.includes(attention.status)?order.pieces.filter(piece=>productionPieceHasAttention(piece,attention.status)):order.pieces;
}
// 登录会话内保留筛选；退出时由 clearPrivateView 调用，不写入业务记录或持久存储。
function resetProductionAttentionFilter(){state.productionAttention=null;}
function focusProductionAttention(orderId,pieceId){
 const list=$('production-orders');
 const orderEl=[...list.querySelectorAll('[data-order-id]')].find(detail=>detail.dataset.orderId===orderId);
 if(orderEl){orderEl.open=true;orderEl._ensureRendered?.();}
 const target=pieceId?[...list.querySelectorAll('[data-piece-id]')].find(detail=>detail.dataset.pieceId===pieceId):orderEl;
 const summary=target?.querySelector('summary');
 if(!summary)return;
 target.open=true;target._ensureRendered?.();summary.scrollIntoView({block:'start'});summary.focus({preventScroll:true});
}
function selectProductionAttention(orderId,status){
 const order=state.production?.orders.find(candidate=>candidate.id===orderId);
 if(!order||!productionAttentionStates.includes(status))return;
 clearTimeout(productionSearchTimer);state.productionAttention={orderId,status};
 $('production-filter').value=order.id;
 if(!matchesProductionOrder(order,$('production-search').value))$('production-search').value='';
 const first=productionAttentionPieces(order)[0];renderProduction(first?.id);
 focusProductionAttention(order.id,first?.id);
}
function clearProductionAttention(orderId){
 if(state.productionAttention?.orderId!==orderId)return;
 resetProductionAttentionFilter();renderProduction();focusProductionAttention(orderId);
}
function productionOrderHeader(order){
 const header=node('div',{class:'production-order-header'}),heading=node('div',{class:'production-order-heading'});
 heading.append(node('strong',{},order.order_no||'单号待补'),node('span',{},order.title),node('span',{class:'small muted'},`${order.pieces.length} 条产品记录 · 收单 ${order.received_on||'待补日期'}`));
 header.append(heading);
 const checkpoints=node('div',{class:'production-order-checkpoints',role:'group','aria-label':(order.order_no||order.title)+'按工序状态查看产品记录'});
 for(const {status,count} of productionOrderAttention(order)){
  const selected=state.productionAttention?.orderId===order.id&&state.productionAttention.status===status;
  const button=node('button',{type:'button',class:'production-order-checkpoint','data-state':status,'aria-pressed':String(selected),'aria-label':status+'涉及 '+count+' 条产品记录，查看这一生产单'},`${status} ${count} 条`);
  button.disabled=!count;button.addEventListener('click',()=>selectProductionAttention(order.id,status));checkpoints.append(button);
 }
 header.append(checkpoints,node('p',{class:'small muted production-order-counting-note'},order.pieces.length?'按涉及产品记录计数，同一记录可计入多类。未核对只表示尚无人工核对结论，不代表未开始。':'尚未登记产品记录，暂无可汇总的工序状态。'));
 return header;
}
function normalizeProductionSearch(value){return String(value??'').normalize('NFKC').toLocaleLowerCase().replace(/\s+/gu,'');}
function matchesProductionOrder(order,query){
 const tokens=String(query??'').trim().split(/\s+/u).map(normalizeProductionSearch).filter(Boolean);
 if(!tokens.length)return true;
 const fields=[order.order_no,order.title,order.business_contact,order.source_ref,...(order.search_terms||[]),...(order.pieces||[]).map(piece=>piece.product_name)];
 const text=fields.map(normalizeProductionSearch).join('\n');
 return tokens.every(token=>text.includes(token));
}
function filteredProductionOrders(orders,selected,query){return orders.filter(order=>(selected==='all'||order.id===selected)&&matchesProductionOrder(order,query));}
function renderQualityLabels(){
 const orders=state.production?.orders||[],search=$('quality-search'),select=$('quality-order'),results=$('quality-result');
 const matching=filteredProductionOrders(orders,'all',search.value);
 const order=matching.find(item=>item.id===state.qualityOrderId)||(matching.length===1?matching[0]:null);
 state.qualityOrderId=order?.id||'';
 $('quality-search-clear').hidden=!search.value;
 const placeholder=node('option',{value:''},matching.length?'请选择生产单':'没有可选生产单');placeholder.disabled=matching.length===1;
 clear(select).append(placeholder);
 for(const item of matching)select.append(node('option',{value:item.id},(item.order_no||'未编号')+' · '+item.title));
 select.value=state.qualityOrderId;select.disabled=!matching.length;
 $('quality-count').textContent=`匹配 ${matching.length} / ${orders.length} 张生产单`;
 const viewKey=order?JSON.stringify([order.id,order.order_no,order.title,order.source_ref,Boolean(state.user?.permissions?.can_write)]):null;
 if(viewKey&&results.dataset.orderView===viewKey)return;
 delete results.dataset.orderView;clear(results);
 if(!order){
  results.append(node('p',{class:'empty'},!orders.length?'目前没有登记的生产单。请在生产进度登记后刷新。':!matching.length?'没有匹配的生产单。可更换关键词或清空搜索。':'选择一张生产单后即可查看原单和可用操作。'));
  return;
 }
 results.dataset.orderView=viewKey;
 const title=node('h3',{},(order.order_no||'未编号')+' · '+order.title);
 results.append(title);
 if(!state.user?.permissions?.can_write)results.append(node('p',{class:'small muted'},'当前账号可查看已有资料；生成资料需要编辑权限。'));
 results.append(productionDocumentPanel(order));
}
function renderProduction(openId){
 const data=state.production;if(!data)return;
 const opened=rememberDraftDetails($('production-orders'));
 const orders=data.orders||[];
 if(state.productionAttention&&(!orders.some(order=>order.id===state.productionAttention.orderId)||!productionAttentionStates.includes(state.productionAttention.status)))resetProductionAttentionFilter();
 $('production-admin').hidden=state.user?.role!=='admin';
 $('production-count').textContent=`${orders.length} 张生产单 · ${orders.reduce((sum,order)=>sum+order.pieces.length,0)} 条产品记录`;
 const previousPieceOrder=$('piece-order').value,orderSelect=clear($('piece-order'));
 orderSelect.append(node('option',{value:''},orders.length?'选择生产单':'请先建立生产单'));
 for(const order of orders)orderSelect.append(node('option',{value:order.id},`${order.order_no||'未编号'} · ${order.title}`));
 orderSelect.value=orders.some(order=>order.id===previousPieceOrder)?previousPieceOrder:'';
 $('piece-form').querySelector('button').disabled=!orders.length;
 const filter=$('production-filter'),previous=filter.value;
 clear(filter).append(node('option',{value:'all'},'全部生产单'));
 for(const order of orders)filter.append(node('option',{value:order.id},`${order.order_no||'未编号'} · ${order.title}`));
 filter.value=orders.some(order=>order.id===previous)?previous:'all';
 const search=$('production-search'),target=openId?orders.find(order=>order.pieces.some(piece=>piece.id===openId)):null;
 if(target&&state.productionAttention?.orderId===target.id&&!productionAttentionPieces(target).some(piece=>piece.id===openId))resetProductionAttentionFilter();
 if(target){if(filter.value!=='all'&&filter.value!==target.id)filter.value=target.id;if(!matchesProductionOrder(target,search.value))search.value='';}
 const matching=filteredProductionOrders(orders,filter.value,search.value);
 $('production-search-clear').hidden=!search.value;
 $('production-search-result').textContent=search.value.trim()||filter.value!=='all'?`显示 ${matching.length} / ${orders.length} 张生产单 · ${matching.reduce((sum,order)=>sum+order.pieces.length,0)} 条产品记录`:'';
 $('production-empty-note').textContent=orders.length?'工序状态由授权人员逐件保存，修改历史保留在单件详情。未核对表示尚无人工核对结论，不代表未开始。':'目前没有建立生产单。历史聊天事项尚未逐件归档，不应据此推定生产为零。';
 const list=clear($('production-orders'));
 if(orders.length&&!matching.length)list.append(node('p',{class:'empty'},'没有匹配的生产单。可更换关键词、清空搜索或选择全部生产单。'));
 const hasDraftKey=typeof businessDrafts!=='undefined'&&typeof businessDrafts?.hasKey==='function'?key=>businessDrafts.hasKey(key):()=>false;
 const pieceHasDraft=piece=>hasDraftKey('piece:'+piece.id)||hasDraftKey('delivery:'+piece.id)||(piece.stages||[]).some(stage=>hasDraftKey('stage:'+piece.id+':'+stage.stage));
 const orderHasDraft=(order,pieces)=>hasDraftKey('order:'+order.id)||pieces.some(pieceHasDraft);
 const canManageAll=Boolean(state.user?.permissions?.manage_all);
 const linkCache=canManageAll?buildLinkChoicesCache():null;
 for(const order of matching){
  const group=node('section',{class:'production-order-group'});group.append(productionOrderHeader(order));
  const pieces=productionAttentionPieces(order);
  const wrapper=node('details',{class:'production-order','data-order-id':order.id});
  wrapper.open=filter.value===order.id||orders.length===1||order.pieces.some(piece=>piece.id===openId)||state.productionAttention?.orderId===order.id;
  const summary=node('summary',{class:'production-order-summary'});
  summary.append(node('strong',{},'查看产品与工序'),node('span',{class:'small muted'},`本单 ${order.pieces.length} 条产品记录`));
  wrapper.append(summary);
  if(state.productionAttention?.orderId===order.id){
   const tools=node('div',{class:'production-piece-filter'}),status=node('p',{class:'small',role:'status','aria-live':'polite'},`仅看${state.productionAttention.status}涉及的 ${pieces.length} 条产品记录 · 本单共 ${order.pieces.length} 条`),reset=node('button',{type:'button',class:'production-filter-clear'},'查看全部产品');
   reset.addEventListener('click',()=>clearProductionAttention(order.id));tools.append(status,reset);wrapper.append(tools);
   if(!pieces.length)wrapper.append(node('p',{class:'empty'},'这张生产单当前没有符合该工序状态的产品记录。可点击“查看全部产品”继续查看。'));
  }
  const meta=node('p',{class:'small muted'},`业务对接：${order.business_contact||'待补'} · 建档 ${textDate(order.created_at)}${order.source_ref?' · 来源 '+order.source_ref:''}`);wrapper.append(meta);
  if(typeof productionDocumentPanel==='function')wrapper.append(productionDocumentPanel(order));
  if(state.user?.role==='admin')wrapper.append(masterEditor('order',order));
  if(!order.pieces.length)wrapper.append(node('p',{class:'empty'},'这张生产单尚未登记单件产品。'));
  for(const piece of pieces){
   const detail=node('details',{class:'production-piece','data-piece-id':piece.id});
   const shouldOpenPiece=piece.id===openId||orders.length===1&&order.pieces.length===1||opened.has(piece.id)||pieceHasDraft(piece);
   detail.open=shouldOpenPiece;
   detail.append(productionPieceSummary(piece));
   let pieceRendered=false;
   const renderPieceBody=()=>{
    if(pieceRendered)return;
    pieceRendered=true;
    const editable=canEditPiece(piece);
    if(piece.source_ref)detail.append(node('p',{class:'small muted production-source'},'单件来源：'+piece.source_ref));
    if(state.user?.role==='admin')detail.append(masterEditor('piece',piece));
    const stages=node('div',{class:'stage-list'});
    for(const stage of piece.stages)stages.append(stageEditor(piece,stage,editable));
    detail.append(stages,deliveryEditor(piece,editable),linkEditor(piece,canManageAll,linkCache));
    if(piece.updates.length){const history=node('details',{class:'production-history'});history.append(node('summary',{},`变更记录 ${piece.updates.length} 条`));for(const update of piece.updates)history.append(node('p',{class:'small'},`${textDate(update.updated_at)} · ${update.updated_by} · ${update.subject} ${update.old_value} → ${update.new_value}；${update.note||'未补说明'}${update.source_ref?' · '+update.source_ref:''}`));detail.append(history);}
    restoreDraftDetails(detail,opened);
   };
   detail._ensureRendered=renderPieceBody;
   if(shouldOpenPiece)renderPieceBody();
   else detail.addEventListener('toggle',()=>{if(detail.open)renderPieceBody();},{once:true});
   wrapper.append(detail);
  }
  group.append(wrapper);list.append(group);
 }
 restoreDraftDetails(list,opened);
}
$('production-filter').addEventListener('change',()=>renderProduction());
let productionSearchComposing=false,productionSearchTimer=null;
function searchProductionOrders(){clearTimeout(productionSearchTimer);productionSearchTimer=setTimeout(()=>renderProduction(),150);}
$('production-search').addEventListener('compositionstart',()=>{productionSearchComposing=true;});
$('production-search').addEventListener('compositionend',()=>{productionSearchComposing=false;searchProductionOrders();});
$('production-search').addEventListener('input',event=>{if(!productionSearchComposing&&!event.isComposing)searchProductionOrders();});
$('production-search-clear').addEventListener('click',()=>{clearTimeout(productionSearchTimer);$('production-search').value='';renderProduction();$('production-search').focus();});
$('order-form').addEventListener('submit',async event=>{
 event.preventDefault();const button=event.target.querySelector('button');button.disabled=true;
 try{const data=Object.fromEntries(new FormData(event.target));await api('/api/production/orders',{method:'POST',body:data});event.target.reset();await reloadProduction();showError('');}
 catch(error){showError(error.message);}finally{button.disabled=false;}
});
$('piece-form').addEventListener('submit',async event=>{
 event.preventDefault();const button=event.target.querySelector('button');button.disabled=true;
 try{const data=Object.fromEntries(new FormData(event.target));const result=await api('/api/production/pieces',{method:'POST',body:data});event.target.reset();await reloadProduction(result.id);showError('');}
 catch(error){showError(error.message);}finally{button.disabled=false;}
});
