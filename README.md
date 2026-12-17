# ash-connect

Hotspot Wi-Fi no Windows **com histórico do que cada aparelho acessa** — implementação
própria, construída a partir da análise reversa do Connectify (REA + Ghidra) e validada
com tráfego real. Não usa o Connectify em tempo de execução — e ele foi **desinstalado**
da máquina (inclusive o driver LWF `cnnctfy4`); o ash-connect só usa APIs do Windows
(WinRT) e o WinDivert do pacote `pydivert`. Os testes E2E foram repetidos depois da
desinstalação e continuaram passando (ver [docs/testes.md](docs/testes.md) §8).

```
cliente Wi-Fi ──► AP (Wi-Fi Direct Legacy) ──► NAT próprio (WinDivert) ──► uplink
                        │                            │
                        ├── DHCP próprio             ├── DNS proxy + adblock DNS-level + log
                        └── painel / API / CLI ◄─────┴── SQLite (histórico + listas/regras/hits)
```

## O que ele faz

| Recurso | Detalhe |
|---|---|
| AP Wi-Fi | `WiFiDirectAdvertisementPublisher` + `LegacySettings` (WinRT), SSID/senha configuráveis, gateway `192.168.137.1/24` |
| DHCP | servidor próprio escutando **só** na interface do AP (DISCOVER/REQUEST → OFFER/ACK), pool e lease configuráveis; responde com DNS = gateway e reinjeta a consulta no ICS/SharedAccess, descartando respostas do ICS sem a opção DNS |
| DNS | proxy UDP/TCP em `192.168.137.1:53` com upstream automático, grava consulta, tipo, respostas e latência; consultas UDP 53 dos clientes e do host são respondidas em memória via WinDivert (o ICS/SharedAccess também ocupa UDP 53) e `_dns.resolver.arpa` recebe NODATA para manter o DNS clássico com adblock |
| Adblock | bloqueio **DNS-level** antes do upstream (inspirado no `adhosts.txt` do Connectify): listas de anúncios/rastreadores (Connectify `adhosts.txt`, StevenBlack/hosts, AdGuard DNS filter, EasyList), regras manuais block/allow, toggle, histórico `dns` com `rcode=BLOCKED` e hits em `adblock_hits` no mesmo SQLite |
| NAT | NAT em espaço de usuário com WinDivert (TCP/UDP/ICMP), porta pública por fluxo, contabilização de bytes por cliente. Captura tráfego local/do host no layer `NETWORK` e tráfego roteado dos clientes no layer `NETWORK_FORWARD` (o serviço habilita IP forwarding IPv4 na interface do AP) |
| Histórico | SQLite: `clients`, `dns`, `flows`, `http`, `events` + `adblock_lists`, `adblock_rules`, `adblock_rule_sources`, `adblock_hits`, `adblock_meta` — domínio por SNI (TLS) e por `Host` (HTTP/1.x) |
| Painel | HTML em `http://192.168.137.1:8777` + API JSON (`/api/status`, `/api/clients`, `/api/dns`, `/api/flows`, `/api/http`, `/api/events`, `/api/adblock*`, `/api/config`, `POST /api/restart`); tela inicial com os 7 cards de resumo (SSID, Gateway, Online agora, Consultas DNS, Fluxos, Uplink e "Anúncios bloqueados" com checkpill) + painel "Dispositivos (online e histórico)" e botões "Configurar Wi-Fi" (modal para salvar SSID/senha em `ash-connect.json`) e **"Reiniciar"** ao lado (modal de confirmação que chama `POST /api/restart`, aguarda o serviço voltar com novo `started_at` e recarrega a página); ao clicar em um aparelho abre a visão dele (`#/device/<MAC>`) com cards e painéis filtrados por MAC/IP (`?mac=`/`?ip=` em `/api/dns`, `/api/flows`, `/api/http`, `/api/adblock/hits`). O adblock (toggle/listas/regras/visão global) continua **global** |
| CLI | `status`, `clients`, `dns`, `flows`, `http`, `events`, `export`, `remove <MAC\|IP>`, `restart [--delay 12] [--stop-timeout 15]`, `adblock ...` |
| Cliente real | validado com um celular `POCO-X7-Pro` (Android 17/HyperOS): DHCP, DNS, portal, HTTP/HTTPS/QUIC e 20+ MB baixados da internet pelo hotspot |

## Requisitos

- Windows 10/11, executando **como Administrador** (WinRT do AP + WinDivert + DHCP na porta 67).
- Python 3.14 com `pydivert`, `dnslib`, `psutil` (`pip install -r requirements.txt`).
- Um adaptador com suporte a Wi-Fi Direct (o driver cria o `Microsoft Wi-Fi Direct Virtual Adapter`).

## Uso

```powershell
# configurar SSID/senha (fica salvo em ash-connect.json; padrão: internet-01 / 12345678)
python -m ashconnect config --ssid MinhaRede --password MinhaSenha123
python -m ashconnect config            # mostra o que está salvo

# faixa do rádio: speed (5 GHz, mais velocidade - padrão) ou range (2,4 GHz, paredes/alcance)
python -m ashconnect config --band speed
python -m ashconnect config --band range
python -m ashconnect start --band range   # override temporário (não grava o JSON)
python -m ashconnect config --reset    # volta ao padrão internet-01 / 12345678 / speed

# subir tudo (AP + DHCP + DNS + NAT + painel) com o SSID/senha salvos
python -m ashconnect start

# reiniciar o serviço aplicando o SSID/senha salvos (~12 s entre parar e subir)
python -m ashconnect restart
python -m ashconnect restart --delay 12 --stop-timeout 15

# estado e histórico
python -m ashconnect status
python -m ashconnect flows --limit 20
python -m ashconnect dns   --limit 20
python -m ashconnect http  --limit 20
python -m ashconnect export --out historico.json

# prova de internet de um cliente real (API + histórico: DHCP, DNS, fluxos, validação)
python tools\verify_internet.py 12:34:23:C5:5A:3B 192.168.137.101

# adblock DNS-level: estado, listas, regras, bloqueios e diagnóstico
python -m ashconnect adblock status
python -m ashconnect adblock lists
python -m ashconnect adblock check googleads.g.doubleclick.net
python -m ashconnect adblock blocked --limit 20
python -m ashconnect adblock off            # desliga (on para religar)
python -m ashconnect adblock add example.com          # bloqueia domínio (manual)
python -m ashconnect adblock add --allow doubleclick.net  # exceção
python -m ashconnect adblock remove --allow doubleclick.net
python -m ashconnect adblock update --offline       # reimporta listas locais de lists/
python -m ashconnect adblock update                 # baixa as listas públicas atuais
python -m ashconnect adblock import minha-lista lista.txt --format adblock --title "Minha lista"

# remover um cliente e todo o histórico dele (por MAC ou IP)
python -m ashconnect remove 12:34:23:C5:5A:3B

# parar
python -m ashconnect stop
```

Configuração persistente em `ash-connect.json` (ou variáveis `ASHCONNECT_*`).
O **padrão de fábrica** (quando o arquivo não existe) é SSID `internet-01` e senha
`12345678` (de 1 a 8); o que estiver salvo em `ash-connect.json` tem prioridade.
O `ash-connect.json` com o SSID/senha reais **não é versionado** (está no
`.gitignore`); só o exemplo genérico abaixo aparece no repositório.
O SSID/senha podem ser alterados pelo botão **“Configurar Wi-Fi”** no topo do painel,
pela CLI (`python -m ashconnect config --ssid ... --password ...`), editando o JSON ou
via `POST /api/config` (`{"ssid": "...", "passphrase": "..."}`); a gravação é atômica e
validada (SSID 1–32 bytes; senha 8–63 caracteres ASCII imprimíveis). A mudança de
SSID/senha passa a valer no ar ao reiniciar o serviço; o painel mostra o que está
ativo x o que está salvo e avisa quando há reinício pendente (`GET /api/config`).
As flags `--ssid/--password` do `start` continuam existindo como override temporário
(não gravam o arquivo).

A **faixa do rádio** também é persistente em `ash-connect.json` (`band_mode`) ou
`ASHCONNECT_BAND` / `--band speed|range`:

| `band_mode` | Rádio/AP | Perfil do driver (Realtek RTL8852BE) | Para quê |
|---|---|---|---|
| `speed` (padrão) | 5 GHz (canal 32+, ex.: 36) | `WifiProtocol_5g="58"`, `PreferBand="2"`, `WdiGOon5GHzBandSupported="1"`, `BW40MHzFor2G="1"` | mais velocidade, menos alcance/paredes |
| `range` | 2,4 GHz (canais 1–14, ex.: 11) | `WifiProtocol_5g="0"`, `PreferBand="1"`, `WdiGOon5GHzBandSupported="0"`, `BW40MHzFor2G="0"` (20 MHz) | alcance e penetração em paredes |

`ashconnect/band.py` valida/normaliza os modos (aceita aliases como `2.4`, `5g`,
`parede`, `velocidade`) e aplica o perfil no adaptador físico **antes** de subir o
AP (`service.py` chama `apply_band(cfg)` no `start`; só reinicia o adaptador se
algum valor mudar). A opção aparece no modal **“Configurar Wi-Fi”** (`#cfgwifiband`),
na CLI (`config --band`, `start --band`) e em `GET/POST /api/config`
(`{"ssid": "...", "passphrase": "...", "band_mode": "range"}`). Como SSID/senha, a
faixa só passa a valer no ar ao reiniciar o serviço (botão “Reiniciar”); o painel
mostra a faixa salva x a faixa/canal real do AP (`GET /api/status` expõe
`band_mode`, `band`, `channel` e `frequency_mhz`, lidos do AP via `wlanapi`).
O padrão `speed` preserva o comportamento original de produção (`ash-connect.json`
com o SSID/senha reais definidos localmente não é versionado).

O botão **“Reiniciar”** (ao lado de “Configurar Wi-Fi” no cabeçalho, `#restartbtn`)
abre uma confirmação (`#rstmodal`) e chama `POST /api/restart`; a resposta é
`{"ok": true, "restarting": true, "helper_pid": ..., "delay": 12, "message": ...}`
(ou `409 {"error": "já existe um reinício em andamento; aguarde o painel voltar"}`
se houver um pedido em curso). O endpoint dispara o helper desanexado
`python -m ashconnect restart --wait-pid <PID> --delay 12` (saída em
`state/restart_helper.out`, trilha em `state/restart.log`): ele pede a parada do
serviço antigo pelo arquivo `state/service.stop` (espera até 15 s e só então força),
aguarda 12 s e sobe o serviço de novo com o mesmo `--config` e o privilégio
elevado. O painel acompanha `/api/status` até `running=true` com `started_at`
diferente do anterior (timeout de 120 s), recarrega sozinho e, durante a espera,
mostra o aviso e bloqueia novo clique, Cancelar e Esc. O marcador
`state/restart.pending` evita reinícios duplicados por 180 s. Pela CLI,
`restart` executa o mesmo caminho (precisa de Administrador; `stop --timeout N`
controla a espera da parada).

```json
{
  "ssid": "MinhaRede",
  "passphrase": "MinhaSenha123",
  "band_mode": "speed",
  "subnet": "192.168.137.0",
  "prefix": 24,
  "gateway": "192.168.137.1",
  "pool_start": "192.168.137.100",
  "pool_end": "192.168.137.199",
  "lease_seconds": 86400,
  "domain": "local",
  "ap_adapter_match": "Wi-Fi Direct Virtual Adapter",
  "uplink_adapter_match": "Realtek PCIe GbE",
  "upstream_dns": [],
  "web_port": 8777,
  "adblock_enabled": true,
  "adblock_seed": true
}
```

`adblock_enabled` (ou `ASHCONNECT_ADBLOCK=0/1`) controla o bloqueio; `adblock_seed`
(ou `ASHCONNECT_ADBLOCK_SEED=0/1`) importa automaticamente as listas locais de
`lists/` no primeiro start quando o banco ainda não tem listas. O estado do toggle
também fica no SQLite (`adblock_meta`) e pode ser mudado pelo painel/CLI/API.

Endpoints do adblock: `GET /api/adblock`, `/api/adblock/lists`, `/api/adblock/rules`,
`/api/adblock/hits`, `/api/adblock/lookup?q=dominio`; `POST /api/adblock/toggle`
(`{"enabled": true|false}`), `/api/adblock/on`, `/api/adblock/off`,
`/api/adblock/add` (`{"domain": "...", "kind": "block"|"allow"}`),
`/api/adblock/remove` e `/api/adblock/lists/remove` (`{"name": "..."}`).

### Atalho “Ash Connect” na área de trabalho (1 clique)

`tools\start-hotspot.ps1` + `tools\install-shortcut.ps1` criam um atalho **Ash Connect**
que liga o hotspot sem pedir UAC a cada clique. O instalador (executar uma vez como
Administrador) registra a tarefa agendada `AshConnect Hotspot` — usuário logado,
privilégios máximos — e aponta o atalho para `schtasks /run /tn "AshConnect Hotspot"`.

```powershell
# instalar o atalho na área de trabalho (uma vez, como Administrador)
powershell -ExecutionPolicy Bypass -File tools\install-shortcut.ps1

# remover atalho + tarefa agendada
powershell -ExecutionPolicy Bypass -File tools\install-shortcut.ps1 -Remove
```

Ao clicar, o `start-hotspot.ps1` verifica `GET /api/status`: se o hotspot já está no
ar, só abre o painel `http://127.0.0.1:8777/`; se estiver parado, limpa estado antigo
(`state/service.pid`, `ap.state`, `wfd.status`, WfdHost órfão, porta 8777), sobe
`python -m ashconnect start` em segundo plano (saída em `state/service.out`/`.err`) e
aguarda `running=true` antes de abrir o painel. A trilha de cada clique fica em
`state/launcher.log`; se a primeira tentativa falhar, o script tenta subir de novo.

## Estrutura

```
ashconnect/
  ap.py        AP WinRT (Wi-Fi Direct Legacy) + descoberta do uplink por Find-NetRoute
  ap_host.ps1  host PowerShell que mantém o advertisement, valida o AP e aplica o IP do gateway
  WfdHost.cs   host Wi-Fi Direct em EXE .NET Framework: publisher + listener + `WiFiDirectDevice.FromIdAsync` na thread STA principal (Application.Run)
  WfdHost.exe  host compilado, iniciado/validado pelo ap_host.ps1 (args: log, stop, status, SSID, senha, faixa)
  band.py      perfis 2,4/5 GHz do driver Wi-Fi (Realtek RTL8852BE) e aplicação antes de subir o AP
  dhcp.py      servidor DHCP (RX via WinDivert só na iface do AP, reinjeção no ICS e guarda que descarta respostas sem DNS)
  dnsproxy.py  proxy DNS com upstream, bloqueio adblock, DDR/NODATA e log em SQLite
  adblock.py   listas/regras de bloqueio (Connectify/hosts/ABP/AdGuard), parser, seed e engine
  nat.py       NAT WinDivert: tradução, portas, ICMP, SNI/HTTP, contabilização
  sni.py       parsers de ClientHello (SNI) e de requisição HTTP
  db.py        schema SQLite, consultas, adblock e OUI de fabricante
  web.py       painel HTML + API JSON
  portal.py    portal HTTP na porta 80 (responde 204 e registra requisições)
  firewall.py  regras de entrada do gateway (DNS, painel, portal, DoT 853, ICMP)
  service.py   orquestração (start/stop, IP forwarding do AP, arquivos de state)
  restart.py   helper de reinício desanexado (restart.log, restart_helper.out, restart.pending)
  cli.py       linha de comando
tools/
  test_dhcp.py      teste E2E de DHCP injetando DISCOVER/REQUEST na iface do AP
  test_nat.py       teste E2E do NAT com tráfego real (DNS, HTTP, TLS) de um IP do pool
  test_icmp.py      teste E2E de ICMP (echo real, tradução de id e contabilização)
  test_ap_nat.py    NAT a partir de pacote INBOUND na iface do AP (forward layer)
  test_ap_inbound.py pacote INBOUND na iface do AP até o DNS do gateway
  verify_internet.py prova de internet de um cliente real pelo API + SQLite
  test_adblock_unit.py testes unitários dos parsers/engine/DNS sinkhole (DB temporário)
  test_adblock_e2e.py  teste E2E do adblock contra o serviço (DNS real + API + painel + CLI)
  test_device_ui.py    teste da tela inicial + visão por aparelho (API filtrada + browser headless)
  test_device_ui_local.py teste offline da visão por aparelho (banco/WebUI temporários + Edge)
  test_wifi_config.py  teste offline de SSID/senha persistente (padrão, CLI, API, modal + Edge)
  test_band.py         teste offline da faixa do rádio (perfis do driver, CLI/API, modal + Edge)
  test_wifi_config_prod.py teste somente leitura do config salvo/ativo em produção
  test_restart_button.py teste offline do botão Reiniciar, endpoint e helper (CLI/API/browser + Edge)
  test_restart_prod.py teste E2E do botão Reiniciar em produção (reinicia o serviço e confere retorno/config)
  ap_probe.ps1 diagnóstico do AP
  ash-connect.ps1 atalho de start elevado
lists/
  adhosts.txt            lista do Connectify 27.1 (formato dominio=0.0.0.0)
  stevenblack-hosts.txt  StevenBlack/hosts (formato hosts)
  adguard-dns.txt        AdGuard DNS filter (formato AdBlock Plus/AdGuard)
  easylist.txt           EasyList (formato AdBlock Plus)
docs/
  analise-connectify.md  evidências da análise reversa (hashes, strings, endereços, adblock)
  testes.md              evidências de teste com pacotes reais
```

## Como isso se compara ao Connectify

| Componente | Connectify (analisado) | ash-connect |
|---|---|---|
| AP | `OneAPNative.dll` usa `WiFiDirectAdvertisementPublisher` + `WiFiDirectLegacySettings` (SSID/passphrase), com `IsAutonomousGroupOwnerEnabled` | mesma API WinRT, mesma sequência, + `WiFiDirectConnectionListener`/`WiFiDirectDevice` (`WfdHost.exe`) na thread STA principal para manter o cliente legado |
| NAT | engine própria (`nat.cpp`, `natcalls.cpp`, `natcontrol.cpp`) + driver `cnnctfy4.sys` (LightWeight Filter 3.2.26.1) | NAT em user space com WinDivert; sem driver extra |
| DHCP | `ConnectifyNetServices.exe` (leases, ranges, "Active Leases") | servidor DHCP próprio, leases no SQLite, com DNS = gateway mesmo com o ICS ativo |
| DNS | `ConnectifyNetServices.exe` é forwarder DNS (erros "Error forwarding UDP DNS Message") | proxy DNS próprio com log completo |
| Adblock | DNS-level com lista `adhosts.txt` (185.812 domínios) e API `SetAdBlocking`/`ClearBlockList` | DNS-level no proxy com listas Connectify + StevenBlack + AdGuard + EasyList, regras manuais e hits no SQLite |
| Histórico | `natstats.sqlite` (`natstats.cpp`) | `ashconnect.db` com DNS + fluxos + HTTP + bytes por cliente + hits de adblock |

Diferenças a favor do ash-connect: histórico consultável por API/painel/CLI, export JSON,
extração de domínio por SNI e por `Host` HTTP, latência e respostas DNS registradas,
contabilização de bytes por fluxo/cliente e código auditável em Python.

## Testes

Veja [docs/testes.md](docs/testes.md). Resumo do que foi provado com pacotes reais:

- DHCP: DISCOVER → **OFFER** e REQUEST → **ACK** com `router/dns = 192.168.137.1`,
  lease 86400, domínio `local`, capturados no fio (`192.168.137.1:67 → 255.255.255.255:68`).
- NAT: DNS real (`1.1.1.1:53`) respondido, HTTP real (`1.1.1.1:80`, 301) e TLS 1.3
  completo com SNI `one.one.one.one` através do NAT.
- ICMP: 3 echo requests reais para `1.1.1.1` respondidos (id traduzido e restaurado),
  fluxo `icmp` gravado com bytes de ida e volta.
- DNS proxy: `github.com`, `example.org`, `cloudflare.com` resolvidos por
  `192.168.137.1` e registrados com respostas e latência.
- Painel/API: clientes, fluxos (com domínio e bytes), DNS, HTTP e eventos.
- Independência: Connectify (serviço, driver LWF, arquivos) removido; DHCP, NAT
  (DNS/HTTP/TLS) e ICMP repetidos com sucesso depois da desinstalação.
- Cliente real: celular `POCO-X7-Pro` no SSID `ashewj`, com DHCP ACK, DNS `NOERROR`,
  portal 204, validação do Android (`connectivitycheck.gstatic.com` e
  `clients3.google.com`, com `HTTP RESP 204` registrado no log) e tráfego real
  de WhatsApp/TikTok/YouTube/Spotify/Facebook atravessando o NAT (513 fluxos externos,
  ~78 MB recebidos; `state/test_phone_internet.txt` e §0 em [docs/testes.md](docs/testes.md)).
- Estabilidade do AP: `WiFiDirectConnectionListener` + `WiFiDirectDevice.FromIdAsync`
  no mesmo processo do publisher (`WfdHost.exe`, thread STA principal com
  `Application.Run`) mantêm o cliente legado; sem isso o Windows desassocia **120 s**
  depois da associação. Com a guarda DHCP (respostas do ICS sem DNS descartadas e
  consulta reinjetada), **0** eventos WLAN `11004` por mais de 5 min após cada
  reinício, com DNS do celular passando pelo proxy e adblock ativo; evidências em §15
  de [docs/testes.md](docs/testes.md).
- NAT forward layer: pacotes do celular para a internet aparecem no WinDivert apenas no
  layer `NETWORK_FORWARD` (com IP forwarding habilitado na interface do AP); o serviço
  liga isso no start e desliga no stop.
- Adblock DNS-level: card “Anúncios bloqueados” no topo do painel com a quantidade
  (total + últimas 24h) e checkpill (`#abpill`) para ativar/desativar na hora;
  bloqueado devolve `A=0.0.0.0`, `AAAA=::` e NODATA para outros tipos, grava `dns`
  (`rcode=BLOCKED`) e `adblock_hits`; domínios essenciais continuam resolvendo,
  exceção `allow` vence bloqueio e o toggle vale na hora (evidências em
  `state/test_adblock_e2e_ui.txt`: 34/34 testes; `tools/test_adblock_unit.py` OK).
- Painel por aparelho: a tela inicial mostra **apenas** os 7 cards + o painel
  “Dispositivos (online e histórico)”; clicar (ou Enter/Espaço) em um aparelho abre a
  visão dele com botão “← Voltar” (seta SVG grossa) e cabeçalho (nome + status +
  MAC/IP/visto) centralizado, cards do aparelho (consultas DNS, fluxos,
  recebido, enviado, anúncios bloqueados do aparelho) e 8 painéis filtrados por MAC/IP
  (DNS, fluxos, HTTP e bloqueios do aparelho) que **começam recolhidos**; o adblock
  permanece global e seus painéis globais (listas, verificar domínio/regra manual,
  domínios mais bloqueados, histórico global) ficam nessa visão. Evidência em
  `state/test_device_ui.txt` (26/26 testes, API + Edge headless) e
  `state/test_device_ui_local.txt` (24/24, teste offline da filtragem por MAC/IP em
  banco temporário); detalhes e deploy em §11 de [docs/testes.md](docs/testes.md).
- Configuração persistente de SSID/senha: padrão de fábrica `internet-01` / `12345678`,
  arquivo `ash-connect.json` com `ashewj` / `********` salvo e ativo, editável pelo
  modal “Configurar Wi-Fi” do painel, pela CLI (`config`, `--reset`) e por
  `GET/POST /api/config`; validação de SSID/senha, gravação atômica e aviso de reinício
  pendente quando salvo ≠ ativo (`state/test_wifi_config_local.txt`: 30/30;
  `state/test_wifi_config_prod.txt`: 11/11, somente leitura); detalhes em §12 de
  [docs/testes.md](docs/testes.md).
- Faixa do rádio selecionável no modal "Configurar Wi-Fi" (`#cfgwifiband`), na CLI
  (`--band speed|range`) e em `GET/POST /api/config`: `speed` = 5 GHz (padrão, mais
  velocidade) e `range` = 2,4 GHz (paredes/alcance), aplicada por `band.py` com perfil
  do driver antes de subir o AP (`state/test_band.txt`: 21/21 offline; em produção o
  AP foi visto em 5 GHz canal 36 / 5180 MHz e 2,4 GHz canal 11 / 2462 MHz, com
  reinício pelo painel/API em ~36 s); detalhes em §15 de [docs/testes.md](docs/testes.md).
- Botão "Reiniciar" ao lado de "Configurar Wi-Fi": modal de confirmação, `POST /api/restart`,
  helper desanexado que para o serviço (espera até 15 s), aguarda 12 s e sobe de novo com
  o mesmo `--config`, e painel que espera o novo `started_at` e recarrega sozinho.
  Evidências: `state/test_restart_button.txt` (**17/17 OK**, offline, Edge) e
  `state/test_restart_prod.txt` (**7/7 OK**, E2E em produção: página recarregou em
  45,9 s, PID 14592 → 10048, `ashewj`/`********` mantidos); detalhes em §13 de
  [docs/testes.md](docs/testes.md).

## Limitações conhecidas

- O uplink precisa ser uma interface diferente do rádio do AP (aqui Ethernet); o adaptador
  virtual Wi-Fi Direct usa o rádio físico. Em máquina sem uplink cabeado, o cliente Wi-Fi
  não terá rota externa.
- QUIC/HTTP3 não tem SNI extraído (o domínio aparece via DNS quando o cliente usa o proxy).
- Sondas DoT (TCP 853) do aparelho recebem RST do gateway (não há proxy DoT); o Android
  continua funcionando com fallback de DNS/DoH.
- O adblock atua no DNS entregue pelo gateway (`192.168.137.1`): apps que usam DNS
  próprio/DoH (HTTPS na 443) ou IPs literais não passam pela lista. O bloqueio é por
  domínio (sufixo), não por URL/caminho — regras cosméticas e por path de EasyList/
  AdGuard são ignoradas e contabilizadas em `skipped`.
- O IP do uplink é escolhido por `Find-NetRoute` para a rota padrão; se a topologia mudar
  (VPN, múltiplas rotas), ajuste `uplink_adapter_match`.
- O piloto Wi-Fi Direct usa `WiFiDirectConnectionListener` + `WiFiDirectDevice`
  (`WfdHost.exe`) para manter o cliente legado associado: sem esse objeto o Windows
  desassocia 120 s após a associação. O host roda publisher, listener e
  `FromIdAsync` na thread STA principal; o `ap_host.ps1` o inicia, valida e encerra
  a partir de `WfdHost.cs`. A troca de banda usa perfis do driver Realtek RTL8852BE
  e pode variar conforme o adaptador instalado. Causa raiz do timeout de 30 s no
  DHCP/FromIdAsync e evidências em `docs/testes.md` §15.
