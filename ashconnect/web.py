"""Painel web local (JSON + HTML) para o ash-connect."""
from __future__ import annotations

import json
import logging
import os
import pathlib
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .adblock import AdblockEngine, normalize_domain
from .band import BAND_OPTIONS, validate_band_mode
from .config import (DEFAULT_PASSPHRASE, DEFAULT_SSID, Config,
                     validate_passphrase, validate_ssid)
from .db import Store, normalize_mac

log = logging.getLogger("ashconnect.web")

PAGE = """<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ash-connect</title>
<link rel="icon" href="data:,">
<style>
:root{--bg:#0b0e14;--panel:#121823;--panel2:#0f1520;--line:#1e2836;--txt:#e6edf7;--dim:#8494a9;--acc:#3ea6ff;--ok:#2ecc71;--warn:#f5a524}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.45 "Segoe UI",system-ui,sans-serif}
header{display:flex;align-items:center;gap:14px;padding:16px 22px;border-bottom:1px solid var(--line);position:sticky;top:0;background:#0b0e14ee;backdrop-filter:blur(6px);z-index:5}
.logo{width:34px;height:34px;border-radius:10px;background:linear-gradient(135deg,#3ea6ff,#7c5cff);display:grid;place-items:center;font-weight:700}
h1{font-size:17px;margin:0;letter-spacing:.2px}h1 span{color:var(--dim);font-weight:400}
.pill{margin-left:auto;font-size:12px;padding:5px 10px;border-radius:999px;border:1px solid var(--line);color:var(--dim)}
.pill.on{color:#0b0e14;background:var(--ok);border-color:var(--ok);font-weight:700}
.hidden{display:none!important}
tr.devrow{cursor:pointer}
tr.devrow:hover td,tr.devrow:focus-visible td{background:#172233}
tr.devrow:focus-visible{outline:2px solid var(--acc);outline-offset:-2px}
.devbar{position:relative;display:flex;align-items:center;justify-content:center;min-height:54px;margin-bottom:14px}
.devhead{text-align:center;min-width:0;max-width:min(100%,780px)}
.devname{font-size:20px;font-weight:600;text-align:center}
.devmeta{color:var(--dim);font-size:12px;display:flex;align-items:center;justify-content:center;gap:6px;flex-wrap:wrap;margin-top:4px}
.devmeta .pill{margin-left:0;display:inline-flex;align-items:center;line-height:1.2;padding:3px 10px}
#backbtn{position:absolute;left:0;top:50%;transform:translateY(-50%);display:inline-flex;align-items:center;gap:7px;padding:8px 15px;font-weight:600}
#backbtn svg{width:18px;height:18px;display:block;flex:0 0 auto}
@media (max-width:760px){.devbar{flex-direction:column;align-items:center;padding-top:46px;min-height:0}#backbtn{top:0;transform:none}}
main{padding:18px 22px;max-width:1280px;margin:0 auto}
.grid{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));margin-bottom:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:14px 16px}
.k{font-size:12px;color:var(--dim);text-transform:uppercase;letter-spacing:.6px}
.v{font-size:22px;font-weight:600;margin-top:6px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;margin-bottom:14px;overflow:hidden}
.panel h2{font-size:13px;margin:0;padding:12px 16px;border-bottom:1px solid var(--line);color:var(--dim);text-transform:uppercase;letter-spacing:.7px;display:flex;align-items:center;justify-content:space-between;gap:10px;cursor:pointer;user-select:none}
.panel h2:hover{color:var(--txt)}
.panel h2:focus-visible{outline:2px solid var(--acc);outline-offset:-2px}
.panel h2 .chev{width:18px;height:18px;display:grid;place-items:center;color:var(--dim);transition:transform .18s ease;flex:0 0 auto}
.panel h2:hover .chev{color:var(--acc)}
.panel.collapsed > h2{border-bottom:0}
.panel.collapsed > h2 ~ *{display:none}
.panel.collapsed h2 .chev{transform:rotate(-90deg)}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:9px 14px;border-bottom:1px solid #17202d;white-space:nowrap}
th{color:var(--dim);font-weight:500;font-size:12px}
tr:last-child td{border-bottom:0}
td.wrap{white-space:normal;word-break:break-word;max-width:420px}
.mono{font-family:Consolas,ui-monospace,monospace;font-size:12px}
.dim{color:var(--dim)}.acc{color:var(--acc)}.ok{color:var(--ok)}.bad{color:#ff6b6b}
.empty{padding:18px 16px;color:var(--dim)}
input,select{background:var(--panel2);border:1px solid var(--line);color:var(--txt);border-radius:9px;padding:7px 10px;font:inherit;min-width:220px}
select{min-width:0}
.btn{background:var(--panel2);border:1px solid var(--line);color:var(--txt);border-radius:9px;padding:7px 12px;font:inherit;cursor:pointer}
.btn:hover{border-color:var(--acc);color:var(--acc)}
.bar{display:flex;gap:10px;align-items:center;padding:10px 16px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.bar .sp{margin-left:auto}
.state{margin-left:0}
.abline{display:flex;align-items:center;justify-content:space-between;gap:10px}
.abst{font-size:11px;margin-top:2px}
.checkpill{position:relative;display:inline-block;width:46px;height:25px;border-radius:999px;background:#1a2330;border:1px solid var(--line);cursor:pointer;transition:background .18s,border-color .18s;flex:0 0 auto}
.checkpill input{position:absolute;inset:0;opacity:0;width:100%;height:100%;margin:0;cursor:pointer}
.checkpill .knob{position:absolute;top:2px;left:2px;width:19px;height:19px;border-radius:50%;background:#5b6b80;color:transparent;font-size:12px;line-height:19px;text-align:center;font-weight:700;transition:transform .18s,background .18s,color .18s;pointer-events:none}
.checkpill input:checked + .knob{transform:translateX(21px);background:var(--ok);color:#0b0e14}
.checkpill.on{background:#1d3b2a;border-color:var(--ok)}
.checkpill input:focus-visible + .knob{outline:2px solid var(--acc);outline-offset:2px}
.checkpill input:disabled + .knob{opacity:.5}
#cfgbtn,#restartbtn{padding:5px 11px;font-size:12px}
#cfgbtn{margin-left:auto}
#restartbtn + .pill{margin-left:0}
#restartbtn:hover{border-color:#ff9d5c;color:#ffd7b8}
.modal{position:fixed;inset:0;background:#05080cd6;display:flex;align-items:center;justify-content:center;padding:18px;z-index:20}
.modalbox{width:min(460px,100%);background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:18px 18px 16px;box-shadow:0 18px 60px #000a}
.modalbox h3{margin:0 0 6px;font-size:16px}
.fld{display:flex;flex-direction:column;gap:5px;margin:12px 0 0;font-size:12px;color:var(--dim)}
.fld input,.fld select{min-width:0;width:100%}
.cfgrow{display:flex;gap:10px;margin-top:14px}
.btn.primary{background:#17324d;border-color:#2c5d8f;color:#dcecff}
.btn.primary:hover{border-color:var(--acc);color:#fff}
#cfgmsg,#rstmsg{margin-top:10px;font-size:13px;min-height:18px}
#cfgmsg.ok,#rstmsg.ok{color:var(--ok)}#cfgmsg.bad,#rstmsg.bad{color:#ff6b6b}
.cfgnote{margin-top:10px;font-size:12px;line-height:1.45}
.cfgrow .btn{padding:8px 14px}
</style></head><body>
<header><div class="logo">A</div><h1>ash-connect <span>• hotspot + histórico</span></h1><button id="cfgbtn" class="btn" type="button" title="Configurar SSID e senha do Wi-Fi">Configurar Wi-Fi</button><button id="restartbtn" class="btn" type="button" title="Reiniciar o serviço para aplicar SSID/senha salvos">Reiniciar</button><div id="pill" class="pill">…</div></header>
<main>
 <section id="homeView">
  <div class="grid">
   <div class="card"><div class="k">SSID</div><div class="v" id="ssid">—</div></div>
   <div class="card"><div class="k">Gateway</div><div class="v mono" id="gw">—</div></div>
   <div class="card"><div class="k">Online agora</div><div class="v"><span id="ncli">0</span><span class="dim" id="nclitot" style="font-size:13px;font-weight:400"></span></div></div>
   <div class="card"><div class="k">Consultas DNS</div><div class="v" id="ndns">0</div></div>
   <div class="card"><div class="k">Fluxos</div><div class="v" id="nflow">0</div></div>
   <div class="card"><div class="k">Uplink</div><div class="v mono" id="up">—</div></div>
   <div class="card">
    <div class="k">Anúncios bloqueados</div>
    <div class="abline">
     <div class="v"><span id="abtotal">0</span><span class="dim" id="ab24" style="font-size:12px;font-weight:400"></span></div>
     <label class="checkpill" id="abpillwrap" title="Ativar/desativar adblock">
      <input type="checkbox" id="abpill" role="switch" aria-label="Ativar ou desativar adblock">
      <span class="knob" aria-hidden="true">✓</span>
     </label>
    </div>
    <div class="dim abst" id="abpillstate">…</div>
   </div>
  </div>

  <div class="panel"><h2>Dispositivos (online e histórico)<svg class="chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg></h2>
   <table><thead><tr><th>Status</th><th>MAC</th><th>IP</th><th>Nome</th><th>Fabricante</th><th>↓ recebido</th><th>↑ enviado</th><th>Visto</th></tr></thead>
   <tbody id="clients"><tr><td colspan="8" class="empty">aguardando…</td></tr></tbody></table></div>
 </section>

 <section id="deviceView" class="hidden">
  <div class="devbar">
   <button id="backbtn" class="btn" type="button" aria-label="Voltar para dispositivos"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 12H4M11 5l-7 7 7 7" fill="none" stroke="currentColor" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round"/></svg>Voltar</button>
   <div class="devhead">
    <div class="devname" id="dname">—</div>
    <div class="devmeta mono"><span id="dstatus" class="pill state">…</span> <span id="dmac"></span> · <span id="dip"></span> · <span id="dvendor"></span> · visto <span id="dseen"></span></div>
   </div>
  </div>
  <div class="grid">
   <div class="card"><div class="k">Consultas DNS</div><div class="v" id="d_ndns">0</div></div>
   <div class="card"><div class="k">Fluxos</div><div class="v" id="d_nflow">0</div></div>
   <div class="card"><div class="k">↓ Recebido</div><div class="v mono" id="d_in">—</div></div>
   <div class="card"><div class="k">↑ Enviado</div><div class="v mono" id="d_out">—</div></div>
   <div class="card"><div class="k">Anúncios bloqueados</div><div class="v" id="d_abhits">0</div><div class="dim abst">deste aparelho · adblock <span id="d_abstate">…</span> (global)</div></div>
  </div>

  <div class="panel collapsed"><h2 aria-expanded="false">Consultas DNS (deste aparelho)<svg class="chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg></h2>
   <div class="bar"><input id="dq" placeholder="filtrar domínio…"><span class="sp dim" id="ddnsinfo"></span></div>
   <table><thead><tr><th>Hora</th><th>Cliente</th><th>Domínio</th><th>Tipo</th><th>Resposta</th><th>ms</th></tr></thead>
   <tbody id="ddns"><tr><td colspan="6" class="empty">aguardando…</td></tr></tbody></table></div>

  <div class="panel collapsed"><h2 aria-expanded="false">Fluxos recentes (deste aparelho)<svg class="chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg></h2>
   <table><thead><tr><th>Hora</th><th>Cliente</th><th>Proto</th><th>Destino</th><th>Domínio / SNI</th><th>↓</th><th>↑</th></tr></thead>
   <tbody id="dflows"><tr><td colspan="7" class="empty">aguardando…</td></tr></tbody></table></div>

  <div class="panel collapsed"><h2 aria-expanded="false">HTTP (Host capturado — deste aparelho)<svg class="chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg></h2>
   <table><thead><tr><th>Hora</th><th>Cliente</th><th>Método</th><th>Host</th><th>Caminho</th></tr></thead>
   <tbody id="dhttp"><tr><td colspan="5" class="empty">aguardando…</td></tr></tbody></table></div>

  <div class="panel collapsed"><h2 aria-expanded="false">Bloqueios recentes (deste aparelho)<svg class="chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg></h2>
   <table><thead><tr><th>Hora</th><th>Cliente</th><th>Domínio consultado</th><th>Regra</th><th>Tipo</th></tr></thead>
   <tbody id="dabhits"><tr><td colspan="5" class="empty">aguardando…</td></tr></tbody></table></div>

  <div class="panel collapsed"><h2 aria-expanded="false">Adblock (DNS-level — global, vale para todos os aparelhos)<svg class="chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg></h2>
   <div class="bar">
    <span id="abstate" class="pill state">…</span>
    <span class="sp dim mono" id="abinfo"></span>
   </div>
   <table><thead><tr><th>Lista</th><th>Título</th><th>Formato</th><th>Bloqueios</th><th>Exceções</th><th>Ignoradas</th><th>Importada</th></tr></thead>
   <tbody id="ablists"><tr><td colspan="7" class="empty">aguardando…</td></tr></tbody></table>
  </div>

  <div class="panel collapsed"><h2 aria-expanded="false">Verificar domínio / regra manual (global)<svg class="chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg></h2>
   <div class="bar">
    <input id="abq" placeholder="domínio para verificar (ex.: ads.example.com)">
    <button id="abcheck" class="btn">Verificar</button>
    <span id="abresult" class="dim wrap"></span>
   </div>
   <div class="bar">
    <input id="abadd" placeholder="domínio (ex.: anuncios.example.com)">
    <select id="abkind"><option value="block">bloquear</option><option value="allow">liberar (exceção)</option></select>
    <button id="abaddbtn" class="btn">Adicionar regra manual</button>
    <span id="abaddmsg" class="dim"></span>
   </div>
  </div>

  <div class="panel collapsed"><h2 aria-expanded="false">Domínios mais bloqueados (global)<svg class="chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg></h2>
   <table><thead><tr><th>Domínio (regra)</th><th>Bloqueios</th></tr></thead>
   <tbody id="abtop"><tr><td colspan="2" class="empty">aguardando…</td></tr></tbody></table></div>

  <div class="panel collapsed"><h2 aria-expanded="false">Bloqueios recentes (histórico global do hotspot)<svg class="chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg></h2>
   <table><thead><tr><th>Hora</th><th>Cliente</th><th>Domínio consultado</th><th>Regra</th><th>Tipo</th></tr></thead>
   <tbody id="abhits"><tr><td colspan="5" class="empty">aguardando…</td></tr></tbody></table></div>
 </section>
</main>
<div id="cfgmodal" class="modal hidden" role="dialog" aria-modal="true" aria-labelledby="cfgtitle">
 <div class="modalbox">
  <h3 id="cfgtitle">Configurar Wi-Fi</h3>
  <div class="dim" id="cfgactive" style="font-size:12px">—</div>
  <label class="fld"><span>Nome da rede (SSID)</span><input id="cfgssid" maxlength="32" autocomplete="off" spellcheck="false"></label>
  <label class="fld"><span>Senha (8 a 63 caracteres)</span><input id="cfgpass" maxlength="63" autocomplete="off" spellcheck="false"></label>
  <label class="fld"><span>Faixa de frequência</span><select id="cfgwifiband">
   <option value="speed">5 GHz — mais velocidade (canais altos, menor alcance)</option>
   <option value="range">2,4 GHz — mais alcance e paredes (20 MHz, canais 1/6/11)</option>
  </select></label>
  <div class="dim" id="cfgbandinfo" style="font-size:12px;line-height:1.45">-</div>
  <div class="cfgrow"><button id="cfgsave" class="btn primary" type="button">Salvar</button><button id="cfgcancel" class="btn" type="button">Cancelar</button></div>
  <div id="cfgmsg" class="dim"></div>
  <div class="dim cfgnote">Fica salvo em <span class="mono" id="cfgfile">ash-connect.json</span>. O SSID/senha novos passam a valer no ar depois de reiniciar o serviço; até lá o hotspot continua com o SSID/senha atuais.</div>
 </div>
</div>
<div id="rstmodal" class="modal hidden" role="dialog" aria-modal="true" aria-labelledby="rsttitle">
 <div class="modalbox">
  <h3 id="rsttitle">Reiniciar o serviço</h3>
  <div class="dim" id="rstnote" style="font-size:13px;line-height:1.5;margin-top:6px">O hotspot e o painel ficam fora do ar por cerca de 20 a 40 segundos. Se você salvou um SSID/senha diferentes, eles passam a valer no ar. O celular pode precisar reconectar.</div>
  <div class="cfgrow"><button id="rstgo" class="btn primary" type="button">Reiniciar agora</button><button id="rstcancel" class="btn" type="button">Cancelar</button></div>
  <div id="rstmsg" class="dim"></div>
  <div id="rstwait" class="dim cfgnote hidden">Aguardando o painel voltar… a página recarrega sozinha.</div>
 </div>
</div>
<script>
const $=s=>document.querySelector(s);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt=n=>n==null?'—':(n>1048576?(n/1048576).toFixed(1)+' MB':n>1024?(n/1024).toFixed(1)+' KB':n+' B');
const ts=t=>t?new Date(t*1000).toLocaleTimeString('pt-BR'):'—';
const dts=t=>t?new Date(t*1000).toLocaleString('pt-BR'):'—';
async function j(u){const r=await fetch(u);const d=await r.json().catch(()=>({}));if(!r.ok)throw new Error(d.error||('HTTP '+r.status));return d}
async function post(u,body){return j2(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})})}
async function j2(u,opt){const r=await fetch(u,opt);const d=await r.json().catch(()=>({}));if(!r.ok)throw new Error(d.error||('HTTP '+r.status));return d}
let abEnabled=false;
let currentMac=null;
let clientsCache=[];
let devDnsRows=[];
async function loadAdblock(){
 try{
  const a=await j('/api/adblock');
  abEnabled=!!a.enabled;
  $('#abstate').textContent=abEnabled?'LIGADO':'DESLIGADO';
  $('#abstate').className='pill state '+(abEnabled?'on':'');
  $('#abpill').checked=abEnabled;
  $('#abpillwrap').classList.toggle('on',abEnabled);
  $('#abpillstate').textContent=abEnabled?'Adblock ativo':'Adblock desativado';
  $('#d_abstate').textContent=abEnabled?'ativo':'desativado';
  $('#abtotal').textContent=a.hits_total||0;
  $('#ab24').textContent=` · ${a.hits_24h||0} nas últimas 24h`;
  $('#abinfo').textContent=`${a.rules_block} regras de bloqueio · ${a.rules_allow} exceções · ${a.lists} listas · rev ${a.revision}`;
  const ls=await j('/api/adblock/lists');
  $('#ablists').innerHTML=ls.length?ls.map(l=>`<tr><td class="acc mono">${esc(l.name)}</td><td class="dim wrap">${esc(l.title||'—')}</td><td class="dim">${esc(l.format||'—')}</td><td>${l.blocks??l.rule_count??0}</td><td>${l.allows??l.allow_count??0}</td><td class="dim">${l.skipped_count??0}</td><td class="dim">${dts(l.imported_at)}</td></tr>`).join(''):'<tr><td colspan="7" class="empty">nenhuma lista importada (use ash-connect adblock update)</td></tr>';
  const top=a.top_blocked||[];
  $('#abtop').innerHTML=top.length?top.map(t=>`<tr><td class="acc mono">${esc(t.rule)}</td><td>${t.hits}</td></tr>`).join(''):'<tr><td colspan="2" class="empty">nenhum bloqueio registrado ainda</td></tr>';
  const h=await j('/api/adblock/hits?limit=25');
  $('#abhits').innerHTML=h.length?h.map(hitRow).join(''):'<tr><td colspan="5" class="empty">nenhum bloqueio registrado ainda</td></tr>';
 }catch(e){$('#abstate').textContent='erro';$('#abinfo').textContent=String(e.message||e);$('#abpillstate').textContent='erro ao carregar adblock';$('#d_abstate').textContent='erro'}
}
function hitRow(x){return `<tr><td class="dim">${ts(x.ts)}</td><td class="mono">${esc(x.ip||'—')}${x.mac?'<span class="dim"> '+esc(String(x.mac).slice(-5))+'</span>':''}</td><td class="acc">${esc(x.qname)}</td><td class="mono dim">${esc(x.rule)}</td><td class="dim">${esc(x.qtype||'')}</td></tr>`}
function dnsRow(x){let ans='';try{ans=(JSON.parse(x.answers||'[]')[0])||''}catch(e){}return `<tr><td class="dim">${ts(x.ts)}</td><td class="mono">${esc(x.ip||'—')}</td><td class="${x.rcode==='BLOCKED'?'bad':'acc'}">${esc(x.qname)}</td><td class="dim">${esc(x.qtype)}</td><td class="mono ${x.rcode==='BLOCKED'?'bad':'dim'} wrap">${esc(ans||x.rcode||'')}</td><td class="dim">${x.latency_ms?Number(x.latency_ms).toFixed(0):''}</td></tr>`}
function flowRow(x){return `<tr><td class="dim">${ts(x.last_ts)}</td><td class="mono">${esc(x.ip||'—')}</td><td>${esc(x.proto)}</td><td class="mono">${esc(x.dst_ip)}:${esc(x.dst_port)}</td><td class="wrap">${x.domain?esc(x.domain):'<span class=dim>—</span>'}</td><td class="ok">${fmt(x.bytes_in)}</td><td>${fmt(x.bytes_out)}</td></tr>`}
function httpRow(x){return `<tr><td class="dim">${ts(x.ts)}</td><td class="mono">${esc(x.ip||'—')}</td><td>${esc(x.method)}</td><td class="acc">${esc(x.host)}</td><td class="wrap dim">${esc(x.path)}</td></tr>`}
function renderDeviceDns(){
 const q=$('#dq').value.trim().toLowerCase();
 const df=q?devDnsRows.filter(x=>(x.qname||'').toLowerCase().includes(q)):devDnsRows;
 $('#ddns').innerHTML=df.length?df.map(dnsRow).join(''):'<tr><td colspan="6" class="empty">sem consultas</td></tr>';
}
async function tick(){
 try{
  const s=await j('/api/status');
  $('#pill').textContent=s.running?'NO AR':'PARADO';$('#pill').className='pill '+(s.running?'on':'');
  $('#ssid').textContent=s.ssid||'—';$('#gw').textContent=s.gateway||'—';
  $('#up').textContent=s.public_ip||'—';
  const c=await j('/api/clients');clientsCache=c;
  const online=c.filter(x=>x.online).length;
  $('#ncli').textContent=online;$('#nclitot').textContent=c.length>online?' / '+c.length+' no histórico':'';
  $('#clients').innerHTML=c.length?c.map(x=>`<tr class="devrow" tabindex="0" data-mac="${esc(x.mac)}" title="Abrir aparelho"><td class="${x.online?'ok':'dim'}">${x.online?'conectado':'offline'}</td><td class="mono">${esc(x.mac)}</td><td class="mono">${esc(x.ip||'—')}</td><td>${x.hostname?esc(x.hostname):'<span class=dim>—</span>'}</td><td>${esc(x.vendor||'—')}</td><td class="ok">${fmt(x.bytes_in)}</td><td>${fmt(x.bytes_out)}</td><td class="dim">${ts(x.last_seen)}</td></tr>`).join(''):'<tr><td colspan="8" class="empty">nenhum dispositivo ainda</td></tr>';
  if(!currentMac){
   const d=await j('/api/dns?limit=60');
   $('#ndns').textContent=d.length;
   const f=await j('/api/flows?limit=40');
   $('#nflow').textContent=f.length;
   return;
  }
  const dev=c.find(x=>String(x.mac||'').toUpperCase()===currentMac);
  if(dev){
   $('#dname').textContent=dev.hostname||dev.mac;
   $('#dstatus').textContent=dev.online?'conectado agora':'offline';
   $('#dstatus').className='pill state '+(dev.online?'on':'');
   $('#dmac').textContent=dev.mac;
   $('#dip').textContent=dev.ip||'—';
   $('#dvendor').textContent=dev.vendor||'—';
   $('#dseen').textContent=dts(dev.last_seen);
   $('#d_in').textContent=fmt(dev.bytes_in);
   $('#d_out').textContent=fmt(dev.bytes_out);
  }else{
   $('#dname').textContent=currentMac;
   $('#dstatus').textContent='não encontrado';$('#dstatus').className='pill state';
   $('#dmac').textContent=currentMac;$('#dip').textContent='—';$('#dvendor').textContent='—';$('#dseen').textContent='—';
   $('#d_in').textContent='—';$('#d_out').textContent='—';
  }
  const qs='mac='+encodeURIComponent(currentMac);
  devDnsRows=await j('/api/dns?limit=60&'+qs);
  $('#d_ndns').textContent=devDnsRows.length;
  $('#ddnsinfo').textContent=`${devDnsRows.filter(x=>x.rcode==='BLOCKED').length} bloqueadas nas últimas ${devDnsRows.length}`;
  renderDeviceDns();
  const f=await j('/api/flows?limit=40&'+qs);
  $('#d_nflow').textContent=f.length;
  $('#dflows').innerHTML=f.length?f.map(flowRow).join(''):'<tr><td colspan="7" class="empty">sem fluxos</td></tr>';
  const h=await j('/api/http?limit=30&'+qs);
  $('#dhttp').innerHTML=h.length?h.map(httpRow).join(''):'<tr><td colspan="5" class="empty">sem requisições HTTP</td></tr>';
  const hb=await j('/api/adblock/hits?limit=25&'+qs);
  $('#d_abhits').textContent=hb.length;
  $('#dabhits').innerHTML=hb.length?hb.map(hitRow).join(''):'<tr><td colspan="5" class="empty">nenhum bloqueio registrado para este aparelho</td></tr>';
 }catch(e){$('#pill').textContent='offline';console.error(e)}
}
function route(){
 const m=location.hash.match(/^#\\/device\\/([^/]+)$/);
 let next=null;
 if(m){try{next=decodeURIComponent(m[1]).toUpperCase().replace(/-/g,':')}catch(e){}}
 currentMac=next;
 $('#homeView').classList.toggle('hidden',!!currentMac);
 $('#deviceView').classList.toggle('hidden',!currentMac);
 if(currentMac){
  document.querySelectorAll('#deviceView .panel').forEach(p=>{
   p.classList.add('collapsed');
   const h=p.querySelector('h2');if(h)h.setAttribute('aria-expanded','false');
  });
 }
 tick();
}
$('#abpill').addEventListener('change',async e=>{
 const want=e.target.checked;
 e.target.disabled=true;
 try{
  const r=await post('/api/adblock/toggle',{enabled:want});
  $('#abpillstate').textContent=r.enabled?'Adblock ativo':'Adblock desativado';
  await loadAdblock();
 }catch(err){
  e.target.checked=!want;
  $('#abpillstate').textContent='erro: '+String(err.message||err);
 }finally{e.target.disabled=false}
});
$('#abcheck').onclick=async()=>{
 const q=$('#abq').value.trim();if(!q)return;
 try{
  const r=await j('/api/adblock/lookup?q='+encodeURIComponent(q));
  if(r.decision==='none'){$('#abresult').textContent=`${r.qname}: não está em nenhuma regra (resolvido normalmente).`;return}
  const hit=(r.allow&&r.allow[0])||(r.block&&r.block[0])||{};
  const lists=(hit.lists||[]).join(', ');
  const eff=r.effective==='block'?'BLOQUEADO agora':(r.effective==='allow'?'LIBERADO por exceção':(r.effective==='disabled'?'bloqueio desligado agora':'?'));
  $('#abresult').textContent=`${r.qname}: regra ${hit.kind} ${hit.domain} (listas: ${lists||'manual'}) → ${eff}`;
 }catch(e){$('#abresult').textContent=String(e.message||e)}
};
$('#abq').addEventListener('keydown',e=>{if(e.key==='Enter')$('#abcheck').click()});
$('#abaddbtn').onclick=async()=>{
 const d=$('#abadd').value.trim();if(!d)return;
 try{
  const r=await post('/api/adblock/add',{domain:d,kind:$('#abkind').value});
  $('#abaddmsg').textContent=r.added?`regra ${r.kind} ${r.domain} adicionada`:`regra ${r.kind} ${r.domain} já existia`;
  $('#abadd').value='';await loadAdblock();
 }catch(e){$('#abaddmsg').textContent=String(e.message||e)}
};
$('#clients').addEventListener('click',e=>{const tr=e.target.closest('tr.devrow');if(!tr)return;location.hash='#/device/'+encodeURIComponent(tr.dataset.mac)});
$('#clients').addEventListener('keydown',e=>{if(e.key!=='Enter'&&e.key!==' ')return;const tr=e.target.closest('tr.devrow');if(!tr)return;e.preventDefault();location.hash='#/device/'+encodeURIComponent(tr.dataset.mac)});
$('#backbtn').addEventListener('click',()=>{location.hash='#/'});
function closeCfg(){$('#cfgmodal').classList.add('hidden')}
async function openCfg(){
 try{
  const c=await j('/api/config');
  $('#cfgssid').value=c.ssid||'';$('#cfgpass').value=c.passphrase||'';
  $('#cfgwifiband').value=c.band_mode||'speed';
  const bl=(c.bands&&c.bands[c.band_mode]&&c.bands[c.band_mode].label)||c.band_mode||'speed';
  const lv=c.live&&c.live.channel?` No ar agora: ${c.live.band||'?'}, canal ${c.live.channel}.`:'';
  $('#cfgbandinfo').textContent=`${bl}.${lv} A troca de faixa vale no ar depois de reiniciar o serviço.`;
  $('#cfgfile').textContent=c.config_name||'ash-connect.json';
  $('#cfgactive').textContent=`No ar agora: SSID ${c.active.ssid} · senha ${c.active.passphrase}`;
  const msg=$('#cfgmsg');
  if(c.restart_required){msg.textContent='Há alteração salva aguardando reinício do serviço.';msg.className=''}
  else{msg.textContent='';msg.className='dim'}
  $('#cfgmodal').classList.remove('hidden');$('#cfgssid').focus();
 }catch(e){$('#cfgmsg').textContent='Erro ao carregar configuração: '+String(e.message||e);$('#cfgmsg').className='bad'}
}
async function saveCfg(){
 const ssid=$('#cfgssid').value.trim(),pass=$('#cfgpass').value,msg=$('#cfgmsg');
 if(!ssid){msg.textContent='Informe o nome da rede (SSID).';msg.className='bad';return}
 if(pass.length<8||pass.length>63){msg.textContent='A senha deve ter entre 8 e 63 caracteres.';msg.className='bad';return}
 $('#cfgsave').disabled=true;
 try{
  const r=await post('/api/config',{ssid:ssid,passphrase:pass,band_mode:$('#cfgwifiband').value});
  $('#cfgssid').value=r.ssid;$('#cfgpass').value=r.passphrase;
  $('#cfgactive').textContent=`No ar agora: SSID ${r.active.ssid} · senha ${r.active.passphrase}`;
  msg.textContent=r.restart_required
   ?`Salvo em ${r.config_name}. Para valer no ar, reinicie o serviço (no ar continua: SSID ${r.active.ssid}).`
   :`Salvo em ${r.config_name} e já está valendo no ar.`;
  msg.className='ok';
  await tick();
 }catch(e){msg.textContent='Erro: '+String(e.message||e);msg.className='bad'}
 finally{$('#cfgsave').disabled=false}
}
$('#cfgbtn').onclick=openCfg;
$('#cfgcancel').onclick=closeCfg;
$('#cfgsave').onclick=saveCfg;
$('#cfgmodal').addEventListener('click',e=>{if(e.target===$('#cfgmodal'))closeCfg()});
$('#cfgpass').addEventListener('keydown',e=>{if(e.key==='Enter')saveCfg()});
let rstTimer=null;
function rstBusy(){return rstTimer!==null||$('#rstgo').disabled}
function openRst(){
 $('#rstwait').classList.add('hidden');
 const msg=$('#rstmsg');msg.textContent='';msg.className='dim';
 $('#rstgo').disabled=false;$('#rstcancel').disabled=false;
 $('#rstmodal').classList.remove('hidden');$('#rstgo').focus();
}
function closeRst(){if(rstBusy())return;$('#rstmodal').classList.add('hidden')}
async function goRst(){
 if(rstBusy())return;
 const msg=$('#rstmsg');msg.textContent='';msg.className='dim';
 $('#rstgo').disabled=true;$('#rstcancel').disabled=true;
 let before=null,sawDown=false;
 try{const s0=await j('/api/status');before=s0.started_at??null}catch(e){sawDown=true}
 try{
  await post('/api/restart',{});
  $('#rstwait').classList.remove('hidden');
  msg.textContent='Reiniciando… o hotspot fica fora do ar por alguns segundos.';msg.className='dim';
  const t0=Date.now();
  rstTimer=setInterval(async()=>{
   if(Date.now()-t0>120000){
    clearInterval(rstTimer);rstTimer=null;
    $('#rstwait').classList.add('hidden');
    $('#rstgo').disabled=false;$('#rstcancel').disabled=false;
    msg.textContent='O painel não voltou em 2 minutos. Confira os logs do servidor (state/ap.log e state/wfd.log) e tente novamente.';msg.className='bad';
    return;
   }
   let s=null;
   try{s=await j('/api/status')}catch(e){sawDown=true;return}
   const changed=before!==null?(s.started_at!=null&&String(s.started_at)!==String(before)):sawDown;
   if(s.running&&changed){
    clearInterval(rstTimer);rstTimer=null;
    msg.textContent='Serviço reiniciado. Recarregando o painel…';msg.className='ok';
    setTimeout(()=>location.reload(),600);
   }
  },1500);
 }catch(e){
  $('#rstwait').classList.add('hidden');
  $('#rstgo').disabled=false;$('#rstcancel').disabled=false;
  msg.textContent='Erro: '+String(e.message||e);msg.className='bad';
 }
}
$('#restartbtn').onclick=openRst;
$('#rstcancel').onclick=closeRst;
$('#rstgo').onclick=goRst;
$('#rstmodal').addEventListener('click',e=>{if(e.target===$('#rstmodal'))closeRst()});
document.addEventListener('keydown',e=>{if(e.key!=='Escape')return;if(!$('#cfgmodal').classList.contains('hidden'))closeCfg();else if(!$('#rstmodal').classList.contains('hidden'))closeRst()});
$('#dq').addEventListener('input',renderDeviceDns);
window.addEventListener('hashchange',route);
document.querySelectorAll('.panel > h2').forEach(h=>{
 h.setAttribute('role','button');h.tabIndex=0;h.setAttribute('aria-expanded',String(!h.parentElement.classList.contains('collapsed')));
 const toggle=()=>{const p=h.parentElement;const col=p.classList.toggle('collapsed');h.setAttribute('aria-expanded',String(!col))};
 h.addEventListener('click',toggle);
 h.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();toggle()}});
});
route();setInterval(tick,3000);loadAdblock();setInterval(loadAdblock,8000);
</script></body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    store: Store = None  # type: ignore
    state_provider = None  # type: ignore
    adblock: AdblockEngine | None = None
    cfg: Config = None  # type: ignore

    def log_message(self, fmt, *args):  # silencia access log
        pass

    def _json(self, obj, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("Content-Length inválido")
        if length < 0 or length > 65536:
            raise ValueError("corpo muito grande")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            raise ValueError("JSON inválido")
        if not isinstance(data, dict):
            raise ValueError("JSON deve ser um objeto")
        return data

    def _refresh_adblock(self) -> None:
        if self.adblock is not None:
            try:
                self.adblock.refresh(force=True)
            except Exception:
                log.exception("adblock: falha recarregando regras")

    def _config_payload(self, saved: Config, config_file: str | None = None) -> dict:
        """Configuração salva x configuração ativa no serviço (SSID/senha/faixa)."""
        active = self.cfg
        path = config_file or saved.config_file
        live = {}
        if self.state_provider is not None:
            try:
                st = self.state_provider() or {}
                live = {"band": st.get("band"), "channel": st.get("channel"),
                        "frequency_mhz": st.get("frequency_mhz")}
            except Exception:
                live = {}
        return {
            "ssid": saved.ssid,
            "passphrase": saved.passphrase,
            "band_mode": saved.band_mode,
            "bands": BAND_OPTIONS,
            "config_file": path,
            "config_name": pathlib.Path(path).name,
            "defaults": {"ssid": DEFAULT_SSID, "passphrase": DEFAULT_PASSPHRASE},
            "active": {"ssid": active.ssid, "passphrase": active.passphrase,
                       "band_mode": active.band_mode},
            "live": live,
            "restart_required": bool(active and (saved.ssid != active.ssid or
                                                 saved.passphrase != active.passphrase or
                                                 saved.band_mode != active.band_mode)),
        }

    def _device_filter(self, qs) -> tuple[str | None, str | None]:
        """Resolve ?mac=/?ip= para filtrar registros de um aparelho."""
        mac = normalize_mac((qs.get("mac") or [""])[0])
        ip = str((qs.get("ip") or [""])[0] or "").strip() or None
        if mac and not ip:
            c = self.store.client_by_mac(mac)
            if c and c.get("ip"):
                ip = c["ip"]
        elif ip and not mac:
            c = self.store.client_by_ip(ip)
            if c and c.get("mac"):
                mac = c["mac"]
        return mac, ip

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        try:
            limit = max(1, min(5000, int(qs.get("limit", ["100"])[0])))
        except ValueError:
            limit = 100
        if u.path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif u.path == "/api/status":
            self._json(self.state_provider() if self.state_provider else {})
        elif u.path == "/api/config":
            saved = Config.load(self.cfg.config_file) if self.cfg else Config.load()
            self._json(self._config_payload(saved))
        elif u.path == "/api/clients":
            self._json(self.store.clients())
        elif u.path == "/api/dns":
            mac, ip = self._device_filter(qs)
            self._json(self.store.dns_log(limit, mac=mac, ip=ip))
        elif u.path == "/api/flows":
            mac, ip = self._device_filter(qs)
            self._json(self.store.flows(limit, mac=mac, ip=ip))
        elif u.path == "/api/http":
            mac, ip = self._device_filter(qs)
            self._json(self.store.http_log(limit, mac=mac, ip=ip))
        elif u.path == "/api/events":
            self._json(self.store.events(limit))
        elif u.path == "/api/adblock":
            stats = self.store.adblock_stats()
            if self.adblock is not None:
                try:
                    stats["engine"] = self.adblock.snapshot()
                except Exception:
                    stats["engine"] = None
            self._json(stats)
        elif u.path == "/api/adblock/lists":
            self._json(self.store.adblock_lists())
        elif u.path == "/api/adblock/rules":
            search = (qs.get("q") or qs.get("search") or [None])[0]
            kind = (qs.get("kind") or [None])[0]
            self._json(self.store.adblock_rules(limit, search=search, kind=kind))
        elif u.path == "/api/adblock/hits":
            mac, ip = self._device_filter(qs)
            self._json(self.store.adblock_hits(limit, mac=mac, ip=ip))
        elif u.path == "/api/adblock/lookup":
            name = (qs.get("q") or qs.get("domain") or [""])[0].strip()
            if not name:
                self._json({"error": "informe ?q=dominio"}, 400)
            else:
                self._json(self.store.adblock_lookup(name))
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        from urllib.parse import urlparse
        u = urlparse(self.path)
        try:
            data = self._read_json()
        except ValueError as e:
            self._json({"error": str(e)}, 400)
            return
        try:
            if u.path == "/api/restart":
                from . import restart as restart_mod
                try:
                    info = restart_mod.request_restart(self.cfg, wait_pid=os.getpid(),
                                                       delay=restart_mod.DEFAULT_DELAY)
                except RuntimeError as e:
                    self._json({"error": str(e)}, 409)
                    return
                except Exception as e:
                    log.exception("falha agendando reinício: %s", e)
                    self._json({"error": f"não foi possível agendar o reinício: {e}"}, 500)
                    return
                try:
                    self.store.event("service", "restart solicitado pelo painel")
                except Exception:
                    log.exception("falha registrando evento de reinício")
                self._json({"ok": True, "restarting": True,
                            "helper_pid": info.get("helper_pid"), "delay": info.get("delay"),
                            "message": "reiniciando o serviço; o painel volta em ~20 a 40 s"})
            elif u.path == "/api/config":
                saved = Config.load(self.cfg.config_file) if self.cfg else Config.load()
                try:
                    ssid = validate_ssid(data.get("ssid", saved.ssid))
                    passphrase = validate_passphrase(data.get("passphrase", saved.passphrase))
                    band_mode = validate_band_mode(data.get("band_mode", saved.band_mode))
                except ValueError as e:
                    self._json({"error": str(e)}, 400)
                    return
                saved.ssid, saved.passphrase, saved.band_mode = ssid, passphrase, band_mode
                path = saved.save()
                try:
                    self.store.event("config", f"wifi salvo ssid={ssid} banda={band_mode}")
                except Exception:
                    log.exception("falha registrando evento de configuração")
                payload = self._config_payload(Config.load(path), str(path))
                payload["ok"] = True
                self._json(payload)
            elif u.path == "/api/adblock/toggle":
                enabled = data.get("enabled")
                if isinstance(enabled, str):
                    enabled = enabled.strip().lower() in ("1", "true", "on", "yes", "sim")
                enabled = bool(enabled)
                rev = self.store.adblock_set_enabled(enabled)
                self._refresh_adblock()
                self._json({"enabled": enabled, "revision": rev,
                            "engine": self.adblock.snapshot() if self.adblock else None})
            elif u.path in ("/api/adblock/on", "/api/adblock/off"):
                enabled = u.path.endswith("/on")
                rev = self.store.adblock_set_enabled(enabled)
                self._refresh_adblock()
                self._json({"enabled": enabled, "revision": rev})
            elif u.path == "/api/adblock/add":
                raw = str(data.get("domain") or "")
                kind = str(data.get("kind") or "block").strip().lower()
                domain = normalize_domain(raw)
                if not domain:
                    self._json({"error": f"domínio inválido: {raw!r}"}, 400)
                    return
                if kind not in ("block", "allow"):
                    self._json({"error": "kind deve ser 'block' ou 'allow'"}, 400)
                    return
                res = self.store.adblock_add_rule(domain, kind)
                self._refresh_adblock()
                self._json(res)
            elif u.path == "/api/adblock/remove":
                raw = str(data.get("domain") or "")
                kind = str(data.get("kind") or "block").strip().lower()
                domain = normalize_domain(raw) or raw.strip().lower().rstrip(".")
                if not domain:
                    self._json({"error": "domínio obrigatório"}, 400)
                    return
                if kind not in ("block", "allow"):
                    self._json({"error": "kind deve ser 'block' ou 'allow'"}, 400)
                    return
                res = self.store.adblock_remove_rule(domain, kind)
                self._refresh_adblock()
                self._json(res)
            elif u.path == "/api/adblock/lists/remove":
                name = str(data.get("name") or "").strip()
                if not name:
                    self._json({"error": "nome da lista obrigatório"}, 400)
                    return
                res = self.store.adblock_remove_list(name)
                self._refresh_adblock()
                self._json(res)
            else:
                self.send_response(404)
                self.end_headers()
        except Exception as e:
            log.exception("erro em %s: %s", u.path, e)
            self._json({"error": str(e)}, 500)


class WebUI:
    def __init__(self, cfg: Config, store: Store, state_provider,
                 adblock: AdblockEngine | None = None):
        self.cfg = cfg
        self.store = store
        self.state_provider = state_provider
        self.adblock = adblock
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        handler = type("H", (_Handler,), {
            "store": self.store, "state_provider": self.state_provider,
            "adblock": self.adblock, "cfg": self.cfg,
        })
        self.server = ThreadingHTTPServer(("0.0.0.0", self.cfg.web_port), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        log.info("painel em http://%s:%s", self.cfg.gateway, self.cfg.web_port)

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
