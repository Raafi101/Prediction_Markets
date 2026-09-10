'use strict';
const $ = (id) => document.getElementById(id);
const escapeHTML = (value) => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const number = (v, places=2) => v == null || !Number.isFinite(Number(v)) ? '—' : Number(v).toLocaleString(undefined,{minimumFractionDigits:places,maximumFractionDigits:places});
const money = (v) => v == null ? '—' : (v < 0 ? '−' : '') + '$' + number(Math.abs(v));
const percent = (v, places=1) => v == null ? '—' : number(v * 100, places) + '%';
const clock = (v) => v ? new Date(v * 1000).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',second:'2-digit'}) : '—';
const date = (v) => v ? new Date(v * 1000).toLocaleString() : '—';
const human = (v) => String(v).replaceAll('_',' ').replace(/^./, c=>c.toUpperCase());
const cents = (v) => v == null ? '—' : number(v * 100, 1) + '¢';
let baseUrl = localStorage.getItem('ethEngineUrl') || (location.hostname === 'localhost' || location.hostname === '127.0.0.1' ? location.origin : '');
let token = '', current = null, schema = null, original = null, formVersion = null, pendingChanges = null, connected = false, polling = false;

async function api(path, method='GET', body) {
  const response = await fetch(baseUrl + path, {method, headers:{Authorization:'Bearer ' + token,...(body ? {'Content-Type':'application/json'} : {})}, body:body ? JSON.stringify(body) : undefined, signal:AbortSignal.timeout(15000),cache:'no-store'});
  let result;
  try { result = await response.json(); } catch { throw new Error('The address did not return an engine response.'); }
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'The engine could not accept this request.');
  return result;
}
function toast(message) { $('toast').textContent=message; $('toast').style.display='block'; setTimeout(()=>$('toast').style.display='none',4500); }
function showPage(page) {
  if (!$(page)?.classList.contains('page')) page='desk';
  document.querySelectorAll('.page').forEach(el=>el.classList.toggle('active',el.id===page));
  document.querySelectorAll('.nav').forEach(el=>el.classList.toggle('active',el.dataset.page===page));
  $('pageTitle').textContent={desk:'Trading desk',models:'Models & signals',ledger:'Trade ledger',controls:'Parameters',research:'Research notes'}[page];
}
document.querySelectorAll('.nav').forEach(button=>button.addEventListener('click',()=>{location.hash=button.dataset.page;showPage(button.dataset.page);}));
window.addEventListener('hashchange',()=>showPage(location.hash.slice(1)));
showPage(location.hash.slice(1));
document.querySelectorAll('[data-close]').forEach(button=>button.addEventListener('click',()=>$(button.dataset.close).close()));
$('connectionButton').addEventListener('click',()=>{$('engineUrl').value=baseUrl;$('connectError').textContent='';$('connectDialog').showModal();});
$('connectForm').addEventListener('submit',async event=>{
  event.preventDefault();
  const url = new URL($('engineUrl').value);
  if (url.username || url.password || url.search || url.hash || !['http:','https:'].includes(url.protocol)) { $('connectError').textContent='Use an HTTP or HTTPS origin without credentials or query parameters.';return; }
  if (url.protocol==='http:' && !['127.0.0.1','localhost','[::1]'].includes(url.hostname)) { $('connectError').textContent='Use HTTPS for a remote engine so the dashboard token is protected.';return; }
  baseUrl=url.origin;token=$('accessToken').value.trim();
  $('connectError').textContent='Connecting…';
  try {
    current=await api('/api/state');
    await loadSettings();
    connected=true; localStorage.setItem('ethEngineUrl',baseUrl);
    $('accessToken').value='';$('connectDialog').close();render(current);toast('Engine connected');
  } catch(error) { connected=false;$('connectError').textContent=error.message; }
});
async function poll() {
  if (!token || polling) return;
  polling=true;
  try {current=await api('/api/state');connected=true;render(current);}
  catch(error){connected=false;$('connectionState').textContent='Disconnected';$('notice').textContent=error.message + ' The server may still be managing positions.';$('notice').classList.add('warn');controlsDisabled(true);}
  finally{polling=false;}
}
setInterval(poll,3000);
function controlsDisabled(disabled) { for(const id of ['startButton','pauseButton','reviewButton','exportButton']) $(id).disabled=disabled; }
function render(s) {
  const stale=!s.last_good_cycle || Date.now()/1000-s.last_good_cycle>20;
  controlsDisabled(false);
  $('connectionState').textContent=stale?'Engine delayed':'Connected';
  $('mode').textContent=s.mode==='live'?'LIVE CAPITAL':'PAPER TRADING';$('mode').classList.toggle('live',s.mode==='live');
  $('startButton').textContent=s.mode==='live'?'Start live entries':'Start paper trading';
  $('startButton').disabled=!!s.settings.enabled || stale;
  $('pauseButton').disabled=!s.settings.enabled;
  $('notice').textContent=(stale?'Engine is delayed. Displayed data may be stale. ':'')+s.status;
  $('notice').classList.toggle('warn',stale || !!s.last_error || s.mode==='live');
  $('spotPrice').textContent=money(s.spot?.price);
  $('spotSource').textContent=s.spot ? `${s.spot.official?'Settlement reference':'Spot proxy'} · ${s.spot.source}` : 'Awaiting price feed';
  $('closeAt').textContent=s.event?new Date(s.event.close_time*1000).toLocaleString([], {weekday:'short',hour:'numeric',minute:'2-digit',timeZoneName:'short'}):'Waiting for exact hourly market';
  $('pnl').textContent=money(s.stats.realized_pnl);$('pnl').className=s.stats.realized_pnl>=0?'positive':'negative';
  $('tradeCount').textContent=`${s.stats.total_trades || 0} completed trades · ${percent(s.stats.win_rate)} wins`;
  $('exposure').textContent=money(s.stats.exposure);
  $('riskCap').textContent=`${money(s.settings.max_trade_dollars)} / trade · ${money(s.settings.max_exposure_dollars)} total cap`;
  $('engineState').textContent=s.settings.enabled?'Monitoring opportunities':'Entries paused';
  $('engineReason').textContent=s.status;
  $('engineIndicator').classList.toggle('on',!stale && s.settings.enabled);
  $('modelVersion').textContent=`Ensemble · v${s.model_version}`;
  $('warmup').textContent=`${s.features.samples || 0} / ${s.settings.min_samples}`;
  $('warmupBar').style.width=Math.min(100,(s.features.samples || 0)/s.settings.min_samples*100)+'%';
  $('latency').textContent=number(s.latency_ms,0)+' ms';
  $('storage').textContent=s.disk_ok?'Collecting · bounded storage':'Storage check required';
  $('eventTicker').textContent=s.event?.event_ticker || 'HOURLY CONTRACTS';
  $('chartSource').textContent=s.spot?.official?'CF Benchmarks reference':'Underlying spot proxy';
  renderChart(s.history || []);
  $('contractRows').innerHTML=s.markets.length?s.markets.map(row=>{
    if(row.error)return `<tr><td>${money(row.strike)}</td><td colspan="6">${escapeHTML(row.error)}</td></tr>`;
    const m=row.model || {},c=row.candidate,mid=row.yes_bid!=null&&row.yes_ask!=null?(row.yes_bid+row.yes_ask)/2:null;
    return `<tr><td>${money(row.strike)}</td><td>${cents(row.yes_bid)} <span class="muted">/</span> ${cents(row.yes_ask)}</td><td>${cents(row.no_bid)} <span class="muted">/</span> ${cents(row.no_ask)}</td><td>${percent(m.p_yes)}<span class="mini-bar"><i style="width:${Math.max(0,Math.min(100,(m.p_yes||0)*100))}%"></i><b style="left:${Math.max(0,Math.min(100,(mid||0)*100))}%"></b></span></td><td>${percent(m.p_low,0)} – ${percent(m.p_high,0)}</td><td class="${c?'positive':''}">${c?percent(c.net_roi):'—'}</td><td><span title="${escapeHTML(c?.reason || m.reason || 'Thresholds not met')}" class="tag ${c?'opportunity':''}">${c?`BUY ${escapeHTML(c.side.toUpperCase())} · ${c.quantity}`:m.valid?'WAIT':'WARMUP / HOLD'}</span></td></tr>`;
  }).join(''):'<tr><td colspan="7" class="empty-cell">No exact next-hour market available yet</td></tr>';
  $('positionCount').textContent=`${s.positions.length} position${s.positions.length===1?'':'s'}`;
  $('positionRows').innerHTML=s.positions.length?s.positions.map(p=>`<tr><td>${escapeHTML(p.ticker)}</td><td>${escapeHTML(p.side.toUpperCase())}</td><td>${p.quantity}</td><td>${cents(p.entry_price)}</td><td>${money(p.cost)}</td><td>${clock(p.opened_at)}</td></tr>`).join(''):'<tr><td colspan="6" class="empty-cell">No open positions</td></tr>';
  const descriptions={fast:'Responds quickly to recent changes in observed variance.',slow:'Stabilizes the estimate with a longer volatility memory.',stress:'Widens the distribution to test sensitivity to volatility shocks.'};
  $('modelCards').innerHTML=Object.entries(s.weights).map(([name,weight])=>`<article class="panel model-card"><span class="eyebrow">${escapeHTML(name.toUpperCase())} SCENARIO</span><strong>${percent(s.markets.find(m=>m.model?.valid)?.model?.volatilities?.[name])}</strong><span class="muted">Annualized volatility${name==='stress'?' · indicative':''}</span><p>${descriptions[name] || ''}</p><div class="model-weight"><span>Ensemble weight</span><b>${percent(weight)}</b></div></article>`).join('');
  const signals=[['Source',s.spot?.source||'—'],['Official settlement feed',s.spot?.official?'Yes':'No · proxy basis allowance'],['Source age',s.spot?number(Date.now()/1000-s.spot.ts,1)+' s':'—'],['Fast realized volatility',percent(s.features.vol_fast)],['Slow realized volatility',percent(s.features.vol_slow)],['Momentum',number(s.features.momentum,6)],['Basis stress',number(s.settings.basis_bps,0)+' bps'],['Model version',s.model_version],['Scored hourly events',s.adaptation.events]];
  const nearest=[...s.markets].filter(m=>m.model?.valid).sort((a,b)=>Math.abs(a.strike-(s.spot?.price||0))-Math.abs(b.strike-(s.spot?.price||0)))[0];
  if(nearest)signals.push(['Sensitivity strike',money(nearest.strike)],['Delta · probability / ETH $',number(nearest.model.delta,6)],['Gamma · probability / ETH $²',number(nearest.model.gamma,8)],['Theta · probability / second',number(nearest.model.theta,8)]);
  $('featureList').innerHTML=signals.map(([label,value])=>`<dt>${escapeHTML(label)}</dt><dd>${escapeHTML(value)}</dd>`).join('');
  const r=s.readiness;
  $('readiness').innerHTML=`<span class="tag ${r.passed?'opportunity':''}">${r.passed?'SCREENING GATE PASSED':'COLLECTING EVIDENCE'}</span><p>${r.paper_trades} completed paper trades across ${r.events} events.</p><p>Mean net P&L per event: <b>${money(r.event_mean_pnl)}</b><br>Mean minus 2 standard errors: <b>${money(r.event_mean_lower_bound)}</b></p><p>${escapeHTML(r.note)}</p>${r.override?'<p class="negative">Server operator has explicitly bypassed this research gate.</p>':''}`;
  $('tradeRows').innerHTML=s.trades.length?s.trades.map(t=>`<tr><td>${date(t.ts)}</td><td>${escapeHTML(t.ticker)}</td><td>${escapeHTML(t.side)} / ${t.quantity}</td><td>${cents(t.entry_price)} → ${cents(t.exit_price)}</td><td>${money(t.fees)}</td><td class="${t.pnl>=0?'positive':'negative'}">${money(t.pnl)}</td><td>${escapeHTML(human(t.reason))}</td></tr>`).join(''):'<tr><td colspan="7" class="empty-cell">No completed trades</td></tr>';
  $('activity').innerHTML=s.events.map(e=>`<div class="activity-row"><time>${clock(e.ts)}</time><b>${escapeHTML(human(e.kind))}</b><span>${escapeHTML(JSON.stringify(e.payload || {}))}</span></div>`).join('')||'<p class="muted">No engine events yet</p>';
  $('updated').textContent='UPDATED '+clock(s.ts);updateCountdown();
}
function updateCountdown(){if(!current?.event)return;const secs=Math.max(0,Math.floor(current.event.close_time-Date.now()/1000));$('countdown').textContent=String(Math.floor(secs/60)).padStart(2,'0')+' : '+String(secs%60).padStart(2,'0');}
setInterval(updateCountdown,1000);
function renderChart(points){
  const values=points.filter(p=>Number.isFinite(p.price)&&Number.isFinite(p.ts));
  $('chartEmpty').style.display=values.length<2?'grid':'none';if(values.length<2)return;
  const min=Math.min(...values.map(p=>p.price)),max=Math.max(...values.map(p=>p.price)),pad=Math.max((max-min)*.15,min*.00005),lo=min-pad,hi=max+pad;
  const first=values[0].ts,last=values.at(-1).ts;
  const x=t=>12+(t-first)/Math.max(1,last-first)*720,y=p=>215-(p-lo)/(hi-lo)*190;
  const path=values.map((p,i)=>(i?'L':'M')+x(p.ts).toFixed(1)+','+y(p.price).toFixed(1)).join(' ');
  let grid='';for(let i=0;i<4;i++){let price=lo+(hi-lo)*i/3;grid+=`<line x1="12" x2="732" y1="${y(price)}" y2="${y(price)}" stroke="#24323c" stroke-dasharray="3 5"/><text x="746" y="${y(price)+4}" fill="#738b9b" font-family="monospace" font-size="12">${number(price,0)}</text>`;}
  $('priceChart').innerHTML=`<defs><linearGradient id="priceFill" x1="0" y1="0" x2="0" y2="1"><stop stop-color="#85e2bd" stop-opacity=".17"/><stop offset="1" stop-color="#85e2bd" stop-opacity="0"/></linearGradient></defs>${grid}<path d="${path} L732,230 L12,230 Z" fill="url(#priceFill)"/><path d="${path}" fill="none" stroke="#85e2bd" stroke-width="2"/><circle cx="${x(last)}" cy="${y(values.at(-1).price)}" r="3.5" fill="#85e2bd"/>`;
  $('chartStart').textContent=clock(first);$('priceRange').textContent=`LOW ${money(min)} / HIGH ${money(max)}`;
}
async function loadSettings(){
  schema=await api('/api/settings');original=structuredClone(schema.settings);formVersion=schema.version;
  $('settingsGroups').innerHTML=Object.entries(schema.groups).map(([group,keys])=>`<article class="panel settings-group"><span class="eyebrow">${escapeHTML(group.toUpperCase())}</span><h2>${escapeHTML(group)}</h2>${keys.map(key=>{
    const property=schema.schema.properties[key],value=original[key];
    return `<label class="setting" for="param_${key}"><span>${escapeHTML(human(key))}</span><input id="param_${key}" name="${key}" ${property.type==='boolean'?`type="checkbox" ${value?'checked':''}`:`type="number" value="${value}" step="${property.type==='integer'?'1':'any'}" ${property.minimum!=null?`min="${property.minimum}"`:''} ${property.maximum!=null?`max="${property.maximum}"`:''}`} ${property.type === 'boolean' ? '' : 'required'}></label>`;
  }).join('')}</article>`).join('');
  document.querySelectorAll('#settingsForm input').forEach(input=>input.addEventListener('input',()=>input.classList.toggle('changed',getInput(input)!==original[input.name])));
}
const getInput=input=>input.type==='checkbox'?input.checked:Number(input.value);
$('settingsForm').addEventListener('submit',e=>e.preventDefault());
$('reviewButton').addEventListener('click',()=>{
  if(!$('settingsForm').reportValidity())return;
  pendingChanges={};document.querySelectorAll('#settingsForm input').forEach(input=>{const value=getInput(input);if(value!==original[input.name])pendingChanges[input.name]=value;});
  if(!Object.keys(pendingChanges).length){toast('No parameter changes to apply');return;}
  $('changeList').innerHTML=Object.entries(pendingChanges).map(([key,value])=>`<div class="change"><span>${escapeHTML(human(key))}</span><b>${escapeHTML(original[key])} → ${escapeHTML(value)}</b></div>`).join('');
  $('applyError').textContent='';$('reviewDialog').showModal();
});
$('applyButton').addEventListener('click',async()=>{
  $('applyButton').disabled=true;
  try{await api('/api/settings','POST',{changes:pendingChanges,expected_version:formVersion});$('reviewDialog').close();await loadSettings();await poll();toast('Parameters applied together');}
  catch(error){$('applyError').textContent=error.message;}
  finally{$('applyButton').disabled=false;}
});
for(const [id,action] of [['startButton','start'],['pauseButton','pause']])$(id).addEventListener('click',async()=>{
  $(id).disabled=true;try{await api('/api/control','POST',{action});await poll();toast(action==='pause'?'Entries paused. Collection and exits continue.':'Entry trading enabled within active risk limits.');}
  catch(error){toast(error.message);$(id).disabled=false;}
});
$('exportButton').addEventListener('click',async()=>{try{const data=await api('/api/export'),blob=new Blob([JSON.stringify(data,null,2)],{type:'application/json'}),url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download='eth-trades-'+new Date().toISOString().slice(0,10)+'.json';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}catch(error){toast(error.message);}});
