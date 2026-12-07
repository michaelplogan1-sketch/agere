/* Presentation and navigation over the existing warehouse and saved-answer APIs. */
const ideas=[
 {topic:'Costs',title:'Review population performance',detail:'Choose contract inputs, compare cost and quality, and prepare review work.',question:'Show contract performance',icon:'check',color:'mint'},
 {topic:'Costs',title:'Compare cost by coverage',detail:'Compare allowed cost per member, by coverage.',question:'What was allowed PMPM by coverage in 2029?',icon:'cost',color:'mint'},
 {topic:'Patients',title:'Identify a patient population',detail:'Combine conditions, exclusions, and care teams.',question:'Count patients with diabetes and without CKD by PCP',icon:'users',color:'blue'},
 {topic:'Operations',title:'Understand missed visits',detail:'Explore appointment patterns across practices.',question:'Count appointments where kept = 0 by practice',icon:'clock',color:'peach'},
 {topic:'Outcomes',title:'Compare readmission trends',detail:'Explore readmissions over time, by coverage.',question:'Show a Kaplan-Meier readmission curve after discharge during 2029, grouped by coverage, out to 90 days.',icon:'curve',color:'lavender'},
 {topic:'Costs',title:'Investigate claim denials',detail:'Compare denied claims across payers.',question:'Count claims where ever_denied = 1 in 2029 by payer',icon:'file',color:'rose'},
 {topic:'Operations',title:'Prepare a review worklist',detail:'Build a capacity-limited review worklist.',question:'Which patients should care managers call if we have 10 slots?',icon:'board',color:'sand'}
];
let savedAnalyses=[],sourceAtlas=null,sourceError=null,currentPage='explore',activeContext=null,activeTab='overview',lastDialogFocus=null,conversationEpoch=0;
function showPage(name,focus=false){
 if(!['explore','gallery','saved','patients','data','program'].includes(name))name='explore';
 currentPage=name;document.body.dataset.page=name;
 ['explore','gallery','saved','patients','data','program'].forEach(n=>$('#page-'+n).hidden=n!==name);
 document.querySelectorAll('.wc-shell-links [data-page], .wc-shell-links [data-app-link=program]').forEach(e=>{if((e.dataset.page||e.dataset.appLink)===name)e.setAttribute('aria-current','page');else e.removeAttribute('aria-current')});
 const title={explore:'Ask your data',gallery:'Gallery',saved:'Saved answers',patients:'Patient populations',data:'Sources',program:'CKD program example'}[name];
 $('#page-name').textContent=title;document.title='Wollstonecraft · '+title;
 $('.skip-link').href=name==='explore'?'#q':'#main';
 if(name==='gallery')loadGallery(true).catch(()=>{});if(name==='saved')renderSaved();if(name==='data')loadSources();if(name==='patients')renderPatientLibrary();syncAppLinks();
 if(focus){$('#main').focus({preventScroll:true});window.scrollTo({top:0,behavior:'instant'})}
}
function currentContextId(){
 const id=activeContext?.id||new URLSearchParams(location.search).get('context');
 return /^ANS-[0-9a-f]{24}$/.test(id||'')?id:null;
}
function syncAppLinks(){
 workspaceNavigation.context(currentContextId());
}
function renderPatientLibrary(){
 const picker=$('#patient-library-answer'),turn=state.turns[state.active],answer=turn?.data?.answer||{};
 picker.innerHTML='<option value="">Choose a saved analysis</option>'+savedAnalyses.map(c=>'<option value="'+esc(c.id)+'">'+esc(c.question)+'</option>').join('');
 picker.value=activeContext?.id||'';
 const rows=dataTables(answer).flatMap(t=>t.rows).filter(r=>r.patient_id!=null);
 $('#patient-library-source').textContent=turn?.question||'Patient records stay attached to the analysis that selected them.';
 $('#patient-library-back').hidden=!turn?.data?.answer;
 if(!rows.length){$('#patient-library-view').innerHTML='<div class="empty-library"><h2>'+(!turn?.data?.answer?'Choose the population you want to explore.':'This answer did not return individual patient records.')+'</h2><p>Select a saved analysis above. Patient selection, evidence and the original time period stay together.</p></div>';return}
 state.patientLibrary=PatientWorkspace.mount($('#patient-library-view'),{question:turn.question,source:turn.data.source,answer,rows,profiles:turn.data.patient_profiles,labels:Object.fromEntries(columnSpec(answer).map(c=>[c.key,c.label])),onPatientOpen:id=>{const url=new URL(location.href);url.searchParams.set('patient',id);url.hash='patients';history.replaceState(null,'',url)}});
}
function setResultMode(on){document.body.classList.toggle('has-result',on);$('#answer').hidden=!on;showPage('explore')}
function renderIdeas(topic='All topics'){
 $('#topic-filters').innerHTML=['All topics','Patients','Costs','Operations','Outcomes'].map(t=>'<button type="button" data-topic="'+esc(t)+'" aria-pressed="'+(topic===t)+'">'+esc(t)+'</button>').join('');
 $('#examples').innerHTML=ideas.map((x,i)=>(topic==='All topics'?[0,2,4].includes(i):topic===x.topic)?'<button type="button" class="question-card" data-idea="'+i+'" data-color="'+x.color+'"><span class="tile-icon">'+uiIcon(x.icon)+'</span><span class="card-arrow" aria-hidden="true">↗</span><strong>'+esc(x.title)+'</strong><span class="question-detail">'+esc(x.detail)+'</span></button>':'').join('');
}
function draftQuestion(q){if(state.busy)return;newConversation();$('#q').value=q;$('#q').focus();$('#q').scrollIntoView({block:'center',behavior:'smooth'})}
function shortDate(s){return s?new Date(s).toLocaleDateString(undefined,{month:'short',day:'numeric',year:'numeric',timeZone:'UTC'}):'Saved answer'}
async function fetchJSON(url){const r=await fetch(url);let d;try{d=await r.json()}catch(_){throw Error('Could not load this view. Please try again.')}if(!r.ok||d.error)throw Error(d.error||'This view is unavailable.');return d}
async function loadSaved(){
 try{const d=await fetchJSON('/api/stack/action-contexts');savedAnalyses=d.contexts||[];$('#saved-count').textContent=savedAnalyses.length||'';
 $('#recent-analyses').innerHTML=savedAnalyses.slice(0,3).map(c=>'<a class="recent-row" href="/ask?context='+encodeURIComponent(c.id)+'">'+uiIcon('file')+'<div><strong>'+esc(c.question)+'</strong><small>'+shortDate(c.created_at)+' · '+(c.result_scope_available===false?'Analytical summary':c.patients==null?'Open to inspect saved scope':fmt(c.patients)+' patients in scope')+'</small></div><span aria-hidden="true">↗</span></a>').join('')||'<p class="hint">Your first analysis will appear here after you ask a question.</p>';renderSaved();if(currentPage==='patients')renderPatientLibrary()}
 catch(e){$('#recent-analyses').innerHTML='<p class="hint">Saved analyses couldn’t load. <button class="text-button" data-reload-saved>Retry</button></p>';$('#saved-list').innerHTML='<div class="empty-library">'+esc(e.message)+' <button class="text-button" data-reload-saved>Retry</button></div>'}
}
function renderSaved(){
 const term=$('#saved-search').value.toLowerCase(),rows=savedAnalyses.filter(x=>x.question.toLowerCase().includes(term));
 $('#saved-caption').textContent=rows.length+(rows.length===1?' analysis':' analyses')+(savedAnalyses.length===100?' · showing the 100 most recent':'');
 $('#saved-list').innerHTML=rows.map(c=>'<article class="analysis-row">'+uiIcon('file')+'<div><h2><a href="/ask?context='+encodeURIComponent(c.id)+'">'+esc(c.question)+'</a></h2><p>'+shortDate(c.created_at)+' · '+(c.result_scope_available===false?'Analytical summary':c.patients==null?'Open to inspect saved scope':fmt(c.patients)+' patients in scope')+'</p></div><a class="btn small" href="/action-center?context='+encodeURIComponent(c.id)+'">Action workspace ↗</a></article>').join('')||'<div class="empty-library">'+(term?'No saved questions match your search.':'Ask your first question to start your analysis library.')+'</div>';
}
async function loadSources(){
 if(!sourceAtlas&&!sourceError){
  $('#source-list').innerHTML='<p class="hint">Reading the source inventory…</p>';
  try{sourceAtlas=await fetchJSON('/api/stack/source-atlas')}
  catch(e){sourceError=e.message}
 }
 if(sourceError){$('#source-list').innerHTML='<p class="hint">'+esc(sourceError)+' <button class="text-button" data-reload-sources>Retry</button></p>';return}
 $('#warehouse-stats').innerHTML=[[sourceAtlas.patients,'Patients'],[sourceAtlas.source_categories,'Source categories'],[sourceAtlas.records,'Received records']].map(([n,l])=>'<div><strong>'+fmt(n,0)+'</strong><span>'+l+'</span></div>').join('');
 const term=$('#source-search').value.toLowerCase(),rows=(sourceAtlas.sources||[]).filter(s=>[s.stream,label(s.stream),s.domain].join(' ').toLowerCase().includes(term));
 $('#source-caption').textContent=rows.length+(rows.length===1?' source':' sources')+' · data as of '+shortDate(sourceAtlas.snapshot?.as_of);
 $('#source-list').innerHTML=rows.map(s=>'<div class="source-card"><strong>'+esc(label(s.stream))+'</strong><p>'+fmt(s.records,0)+' records · '+fmt(s.patients,0)+' patients</p><button class="btn small" data-source-question="'+esc(s.stream)+'">Ask about this source ↗</button></div>').join('')||'<p class="hint">No sources match. Try another name.</p>';
}
function syncScope(t){
 const retained=(t?.pending||t?.error)?t.scopeBefore:null;
 const d=t?.data||{},c=retained?.context||d.action_context||t?.action_context;
 activeContext=c&&/^ANS-[0-9a-f]{24}$/.test(c.id)?c:null;
 if(activeContext)history.replaceState(null,'','/ask?context='+encodeURIComponent(activeContext.id)+(demo.on?'&demo=1':''));
 const option=$('#question-scope').querySelector('[value="saved"]');
 const a=d.answer||{},summaryWithoutCohort=c?.result_scope_available===false||(!(a.patient_ids||[]).length&&(a.analysis_population_count!=null||a.answer_type==='value'));
 option.disabled=!activeContext||!!t?.archiveBlocked||summaryWithoutCohort;
 option.textContent=activeContext?(summaryWithoutCohort?'Analytical summary · no selected patients':'Follow up · '+fmt(c.patients??a.patient_ids?.length??0)+' saved patients'):'Follow up on this result';
 const input=$('#question-scope').querySelector('[value="input"]');
 input.disabled=!activeContext||!!t?.archiveBlocked||c?.input_patients==null;
 input.textContent=c?.input_patients!=null?'Original input · '+fmt(c.input_patients)+' patients':'Original input unavailable';
 const auto=$('#question-scope').querySelector('[value="auto"]');auto.disabled=!activeContext||!!t?.archiveBlocked;
 $('#question-scope').querySelectorAll('[data-population-scope]').forEach(o=>o.remove());
 for(const population of c?.population_scopes||[]){const o=new Option(population.label+' · '+fmt(population.patients)+' patients','population:'+population.id);o.dataset.populationScope=population.id;o.disabled=!!t?.archiveBlocked;$('#question-scope').append(o)}
 $('#population-scopes').hidden=!activeContext||!!t?.archiveBlocked||!c?.population_scope_discovery_available;
 $('#question-scope').value=option.disabled?(auto.disabled?'warehouse':'auto'):'saved';
 if(retained?.value==='input'&&!input.disabled)$('#question-scope').value='input';
 if(retained?.value&&[...$('#question-scope').options].some(o=>o.value===retained.value&&!o.disabled))$('#question-scope').value=retained.value;
 updateScopeNote();syncAppLinks();
}
function updateScopeNote(){
 const scope=$('#question-scope').value;
 $('#q').placeholder=activeContext&&!state.turns[state.active]?.archiveBlocked?'Ask a follow-up about this answer…':'Ask anything about your data…';
 $('#composer-status').textContent=state.cid?'Follow-up · same conversation':'New conversation';
 $('#population-members').hidden=!activeContext||!scope.startsWith('population:')||!!state.turns[state.active]?.archiveBlocked;
 const unavailable=!!state.turns[state.active]?.savedConversationUnavailable;
 $('#scope-note').textContent=unavailable?'This saved answer has no conversation link. Start a new conversation to ask a question.':state.cid?'Follow-ups stay in this conversation. Start a new conversation for a fresh context.':'Ask in your own words. Include the population and period when they matter.';
 $('#askb').disabled=unavailable||state.busy;$('#q').readOnly=unavailable||state.busy;
}
function transcriptTurn(row){
 const summary=row.answer_summary||{};
 return {question:row.question,resolved:row.resolved_question,error:row.error||null,summary:summary.headline||'',
  status:summary.status,action_context:summary.action_context,
  ...(summary.clarification?{data:{answer:summary,clarification:summary.clarification}}:{})};
}
function verifiedConversationTurns(thread,cid,contextId){
 const turns=thread?.turns;
 if(thread?.id!==cid||turns?.at(-1)?.answer_summary?.action_context?.id!==contextId)return null;
 return turns.slice(0,-1).map(transcriptTurn);
}
async function openSavedContext(id){
 const epoch=++conversationEpoch,previousCid=state.cid;
 setResultMode(true);$('#answer').innerHTML='<div class="working-state"><div class="working-title"><span class="working-ring"></span>Opening saved analysis…</div></div>';
 try{
  const d=await fetchJSON('/api/stack/action-context?context='+encodeURIComponent(id));if(epoch!==conversationEpoch)return;
  const c=d.context,savedCid=d.conversation?.id||c.conversation_id||null,candidateCid=savedCid||previousCid;
  let previousTurns=null;
  if(!c.stale&&!c.invalidated&&candidateCid){
   const thread=await fetchJSON('/api/stack/conversation?id='+encodeURIComponent(candidateCid)).catch(()=>null);
   if(epoch!==conversationEpoch)return;
   previousTurns=verifiedConversationTurns(thread,candidateCid,c.id);
  }
  state.cid=previousTurns?candidateCid:savedCid;store.set('agere-conversation',state.cid);
  const t={question:c.original_question||c.question,resolved:c.question,archive:true,savedConversationUnavailable:!state.cid||c.stale||c.invalidated,archiveBlocked:c.stale||c.invalidated,data:{workflow:d.workflow?.steps||[],review_programs:d.programs||{},patient_profiles:c.patient_profiles||{},source:c.source,answer:c.answer,tiered_core:c.tiered_core,cost_receipt:c.cost_receipt,cost_telemetry:c.cost_telemetry,verification_progress:c.verification_progress,graph:c.graph,results:c.results,planner_receipt:c.planner_receipt,planning_economics:c.planning_economics,action_context:{id:c.id,stale:c.stale,invalidated:c.invalidated,source_review_required:c.source_review_required,supports_patient_work:c.supports_patient_work,supports_evidence_review:c.supports_evidence_review,patients:c.patient_ids.length,input_patients:c.input_patients,result_scope_available:c.result_scope_available,population_scopes:c.population_scopes,population_scope_discovery_available:c.population_scope_discovery_available},new_paid_api_calls:c.planner_receipt?.new_paid_api_calls}};
  t.archiveNotice=c.invalidated?'This saved answer was invalidated. Its history is available, but it cannot be used for new work or scoped follow-ups.':c.stale?'The warehouse has changed since this answer. Start a new analysis to use current data.':null;
  state.turns=[...(previousTurns||[]),t];renderTurn(state.turns.length-1);
 }catch(e){if(epoch!==conversationEpoch)return;$('#answer').innerHTML='<h2 class="headline">This analysis couldn’t open.</h2><p>'+esc(e.message)+'</p><button class="btn" data-page="saved">Back to saved analyses</button>'}
}
function showAnswerTab(name){
 if(!['overview','data','method'].includes(name))return;activeTab=name;
 document.querySelectorAll('[data-answer-tab]').forEach(b=>{const selected=b.dataset.answerTab===name;b.setAttribute('aria-selected',String(selected));b.tabIndex=selected?0:-1});
 document.querySelectorAll('[data-answer-panel]').forEach(p=>p.hidden=p.dataset.answerPanel!==name);
}
function dataTables(a){
 if(a.answer_type==='composite')return(a.sections||[]).flatMap(s=>dataTables(s.answer).map(t=>({...t,title:s.title+' · '+t.title})));
 if(a.table?.length)return[{title:'Returned rows',rows:a.table,columns:a.table_columns}];
 if(a.patient_ids?.length)return[{title:'Patients in the answer',rows:a.patient_ids.map(patient_id=>({patient_id}))}];
 if(a.answer_type==='count'||a.answer_type==='value')return[{title:'Computed value',rows:[{[a.answer_type]:a.count??a.value,unit:a.unit||''}]}];
 return[];
}
function renderResultData(term='',page=0){
 const a=state.turns[state.active]?.data?.answer;if(!a||!$('#result-data'))return;
 // An already-running process may still hold the preceding HTML template.
 if(!$('#result-downloads')){let total=0,shown=0;$('#result-data').innerHTML=dataTables(a).map(t=>{total+=t.rows.length;const rows=t.rows.filter(r=>!term||Object.values(r).some(v=>String(cell(v)).toLowerCase().includes(term.toLowerCase())));shown+=rows.length;return '<h3>'+esc(t.title)+'</h3>'+(rows.length?tableHTML(rows,{name:'agere-result',cols:t.columns}):'<p class="hint">No matching rows.</p>')}).join('');$('#result-count').textContent=shown+' of '+total+' rows';return}
 const tables=dataTables(a);let total=0,shown=0;
 const patientRows=tables.flatMap(t=>t.rows),patientView=patientRows.length&&patientRows.every(r=>r.patient_id!=null);
 $('#result-search').closest('.result-search').hidden=!!patientView&&!$('#result-all-columns').checked;
 if(patientView&&!$('#result-all-columns').checked){
  const current=state.turns[state.active];$('#result-downloads').innerHTML=tables.map(t=>csvButton(t.rows,'agere-result')).join('');
  $('#result-data').innerHTML='<div id="result-patient-workspace"></div>';
  state.patientWorkspace=PatientWorkspace.mount($('#result-patient-workspace'),{question:current.question,source:current.data.source,answer:a,rows:patientRows,profiles:current.data.patient_profiles,labels:Object.fromEntries(columnSpec(a).map(c=>[c.key,c.label])),initialSearch:term,onTable:()=>{$('#result-all-columns').checked=true;renderResultData(term)}});
  $('#result-count').textContent=patientRows.length+' saved patient rows';return;
 }
 state.patientWorkspace=null;
 $('#result-downloads').innerHTML=tables.map(t=>csvButton(t.rows,'agere-result')).join('');
 $('#result-data').innerHTML=tables.map(t=>{total+=t.rows.length;const rows=t.rows.filter(r=>!term||JSON.stringify(r).toLowerCase().includes(term.toLowerCase()));shown+=rows.length;return '<h3 class="data-table-title">'+esc(t.title)+'</h3>'+presentationTable(rows,{...a,table:t.rows,table_columns:t.columns},{page,allColumns:$('#result-all-columns').checked})}).join('')||'<p class="hint">This answer has no tabular result. See the answer and method for the returned findings.</p>';
 $('#result-count').textContent=shown+' of '+total+' rows';
}
function openAppDialog(id){lastDialogFocus=document.activeElement;$('#'+id).showModal()}
function setupExplorer(){
 hydrateUI();renderIdeas();loadSaved();setupExperience();setupGallery();setupCommandCenter();
 document.addEventListener('click',e=>{
  const b=e.target.closest('button[data-page],a[data-page],[data-topic],[data-idea],[data-close-dialog],[data-answer-tab],[data-reload-saved],[data-reload-sources],[data-source-question]');
  if(!b)return;
  if(b.dataset.page){
   const page=b.dataset.page,id=currentContextId(),url=workspaceHref('/ask'+(page==='explore'?'':'#'+page),id);
   if(id&&!activeContext&&['explore','patients'].includes(page)){
    openSavedContext(id).then(()=>{showPage(page,true);history.replaceState(null,'',url)});
   }else{showPage(page,true);history.replaceState(null,'',url)}
  }
  if(b.dataset.topic)renderIdeas(b.dataset.topic);
  if(b.dataset.idea!=null)draftQuestion(ideas[Number(b.dataset.idea)].question);
  if(b.dataset.closeDialog)$('#'+b.dataset.closeDialog).close();
  if(b.dataset.answerTab)showAnswerTab(b.dataset.answerTab);
  if(b.hasAttribute('data-reload-saved'))loadSaved();
  if(b.hasAttribute('data-reload-sources')){sourceError=null;loadSources()}
  if(b.dataset.sourceQuestion)draftQuestion('How many received records are in the '+b.dataset.sourceQuestion+' source?');
 });
 document.addEventListener('input',e=>{if(e.target.id==='result-search')renderResultData(e.target.value)});
 document.addEventListener('change',e=>{if(e.target.id==='result-all-columns')renderResultData($('#result-search').value)});
 document.addEventListener('click',e=>{
  const b=e.target.closest('[data-open-answer-tab],[data-record-toggle],[data-record-page],[data-focus-composer]');if(!b)return;
  if(b.hasAttribute('data-focus-composer')){$('#q').focus();$('#q').scrollIntoView({block:'center'});return}
  if(b.dataset.openAnswerTab){showAnswerTab(b.dataset.openAnswerTab);$('#tab-'+b.dataset.openAnswerTab).focus();$('#tab-'+b.dataset.openAnswerTab).scrollIntoView({block:'start',behavior:'smooth'})}
  if(b.dataset.recordToggle){const row=document.getElementById(b.dataset.recordToggle),open=b.getAttribute('aria-expanded')!=='true';b.setAttribute('aria-expanded',String(open));row.hidden=!open;b.textContent=open?'Hide details':'View details'}
  if(b.dataset.recordPage!=null){renderResultData($('#result-search').value,+b.dataset.recordPage);$('#result-data').scrollIntoView({block:'start',behavior:'smooth'})}
 });
 document.addEventListener('click',async e=>{
  const b=e.target.closest('[data-open-patient],[data-decision-draft],[data-suggestion-index],[data-review-workflows],[data-close-decision-dialog]');if(!b)return;
  const t=state.turns[state.active],dialog=$('#decision-dialog');if(!t)return;
  if(b.hasAttribute('data-open-patient')){showAnswerTab('data');state.patientWorkspace?.openPatient(b.dataset.openPatient);return}
  if(b.hasAttribute('data-close-decision-dialog')){dialog.close();return}
  if(b.dataset.decisionDraft){
   if(b.dataset.decisionDraft==='refresh'){const q=t.resolved||t.question;draftQuestion(q)}
   else{$('#q').value=decisionState(t).patient?'Which interventions are supported by the evidence in this answer? For each option, explain who it may apply to, the evidence, prerequisites, and what remains unknown.':'Which next actions are supported by this answer? Compare the options, their evidence, prerequisites, and remaining unknowns.';$('#q').focus();$('#q').scrollIntoView({block:'center',behavior:'smooth'})}
   return;
  }
  if(!dialog.open){lastDialogFocus=b;dialog.showModal()}
  if(b.dataset.suggestionIndex!=null){$('#decision-dialog-body').innerHTML=suggestionDetails(t,+b.dataset.suggestionIndex);return}
  $('#decision-dialog-body').innerHTML='<h2 id="decision-dialog-title">Opening review workflows…</h2>';
  try{let programs=t.data.review_programs;
   if(!programs){const d=await fetchJSON('/api/stack/action-context?context='+encodeURIComponent(t.data.action_context.id));programs=d.programs||{};t.data.review_programs=programs}
   if(state.turns[state.active]===t&&dialog.open)$('#decision-dialog-body').innerHTML=workflowDetails(t,programs,b.dataset.reviewWorkflows);
  }catch(error){if(dialog.open)$('#decision-dialog-body').innerHTML='<h2 id="decision-dialog-title">Workflows couldn’t open</h2><p>'+esc(error.message)+'</p>'}
 });
 document.addEventListener('close',e=>{if(e.target.id==='decision-dialog')lastDialogFocus?.focus()},{capture:true});
 document.addEventListener('keydown',e=>{
  if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k'){e.preventDefault();if(!state.busy){showPage('explore');$('#q').focus()}}
  const tab=e.target.closest('[data-answer-tab]');
  if(tab&&['ArrowRight','ArrowLeft','Home','End'].includes(e.key)){e.preventDefault();const tabs=['overview','data','method'],i=tabs.indexOf(tab.dataset.answerTab),n=e.key==='Home'?0:e.key==='End'?2:(i+(e.key==='ArrowRight'?1:2))%3;showAnswerTab(tabs[n]);document.querySelector('[data-answer-tab="'+tabs[n]+'"]').focus()}
 });
 $('#q').addEventListener('keydown',e=>{if((e.ctrlKey||e.metaKey)&&e.key==='Enter'){e.preventDefault();$('#askf').requestSubmit()}});
 $('#saved-search').addEventListener('input',renderSaved);$('#source-search').addEventListener('input',()=>loadSources());
 $('#question-scope').addEventListener('change',updateScopeNote);
 $('#population-members').addEventListener('click',async()=>{
  const selection=$('#question-scope').value,parent=activeContext?.id,epoch=conversationEpoch;
  if(!parent||!selection.startsWith('population:')||state.busy)return;
  const button=$('#population-members');button.disabled=true;
  try{
   const response=await fetch('/api/stack/action-population-members',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({context_id:parent,population_id:selection.slice('population:'.length)})});
   const members=await response.json();if(!response.ok||members.error)throw Error(members.error||'Population unavailable.');
   if(epoch!==conversationEpoch||activeContext?.id!==parent||$('#question-scope').value!==selection)return;
   $('#population-description').textContent=members.label+' · '+fmt(members.patient_count)+' patients';
   const table=document.createElement('table'),head=document.createElement('thead'),header=document.createElement('tr'),th=document.createElement('th');th.textContent='Patient ID';header.append(th);head.append(header);table.append(head);
   const body=document.createElement('tbody');for(const id of members.patient_ids){const row=document.createElement('tr'),cell=document.createElement('td');cell.textContent=id;row.append(cell);body.append(row)}table.append(body);$('#population-list').replaceChildren(table);
   $('#population-method').textContent=JSON.stringify({as_of:members.source.as_of,binding:members.binding,selection:members.selection_query,parameters:members.parameters},null,2);
   openAppDialog('population-dialog');
  }catch(error){if(epoch===conversationEpoch)$('#scope-note').textContent=error.message}
  finally{button.disabled=false}
 });
 $('#population-scopes').addEventListener('click',async()=>{
  if(!activeContext||state.busy)return;
  const button=$('#population-scopes'),parent=activeContext.id,epoch=conversationEpoch,t=state.turns[state.active];
  state.busy=true;button.disabled=true;button.textContent='Tracing populations…';$('#askb').disabled=true;$('#q').readOnly=true;
  try{
   const response=await fetch('/api/stack/action-populations',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({context_id:parent})});
   const prepared=await response.json();if(!response.ok||prepared.error)throw Error(prepared.error||'The populations could not be opened.');
   if(epoch!==conversationEpoch||activeContext?.id!==parent)return;
   t.data.action_context=prepared.action_context;syncScope(t);
   $('#scope-note').textContent=prepared.population_scopes.length?'Choose a population to view every member or ask a follow-up.':'No exact patient population could be established for these results.';
  }catch(error){if(epoch===conversationEpoch)$('#scope-note').textContent=error.message}
  finally{state.busy=false;button.disabled=false;button.textContent='Explore patient populations';$('#askb').disabled=false;$('#q').readOnly=false}
 });
 $('#help-button').onclick=()=>openAppDialog('help-dialog');$('#usage-button').onclick=()=>openAppDialog('usage-dialog');$('#footer-usage').onclick=()=>openAppDialog('usage-dialog');
 document.querySelectorAll('.app-dialog').forEach(d=>d.addEventListener('close',()=>lastDialogFocus?.focus()));
 $('#patient-library-answer').addEventListener('change',async e=>{if(!e.target.value)return;await openSavedContext(e.target.value);showPage('patients',true);history.replaceState(null,'','/ask?context='+encodeURIComponent(e.target.value)+'#patients')});
 $('#patient-library-back').onclick=()=>{showPage('explore',true);history.replaceState(null,'','/ask?context='+encodeURIComponent(activeContext.id))};
 const params=new URLSearchParams(location.search),initialPage=location.hash.slice(1)||'explore',patient=params.get('patient');
 if(params.get('app')==='ckd'){openCommandCenter(params.get('context'));return}
 if(params.get('new')==='1'){newConversation();return}
 if(params.get('draft')){draftQuestion(params.get('draft'));return}
 if(initialPage==='gallery'&&(!params.get('context')||params.get('artifact'))){showPage('gallery');if(params.get('artifact'))loadGallery().then(()=>openCreation(params.get('context'),params.get('artifact'))).catch(()=>{});}else if(params.get('context'))openSavedContext(params.get('context')).then(()=>{showPage(initialPage);const url=new URL(location.href);url.hash=initialPage==='explore'?'':initialPage;if(patient)url.searchParams.set('patient',patient);history.replaceState(null,'',url);if(patient&&initialPage==='patients')state.patientLibrary?.openPatient(patient)});else{loadConversation();showPage(initialPage)}
}
