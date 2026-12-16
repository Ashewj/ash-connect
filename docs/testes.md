# Testes e evidências

Tudo abaixo foi executado nesta máquina (Windows 11, único rádio RTL8852BE) com o
ash-connect em execução como Administrador. Os arquivos brutos ficam em `state/`.

## Ambiente observado

| Item | Valor |
|---|---|
| AP (Wi-Fi Direct Virtual Adapter #2, "Conexão Local* 2") | ifIndex **15**, IP `192.168.137.1/24` |
| Uplink (Realtek PCIe GbE) | ifIndex **4**, IP `172.16.10.58`, gateway `172.16.0.2` |
| DNS upstream | `172.16.0.10`, `172.16.0.2` (detectados nos adaptadores) |
| Banco | `state/ashconnect.db` |
| Painel | `http://192.168.137.1:8777` |

Log de subida (`state/ashconnect.log`):

```
uplink: Realtek PCIe GbE Family Controller (Ethernet) ip=172.16.10.58 ifIndex=4
AP no ar: SSID=ashewj ifIndex=15 (Conexão Local* 2)
Divert handle opened (filter='ifIdx == 15 and inbound and ... ip.SrcAddr >= 192.168.137.100 ...')
Divert handle opened (filter='outbound and ... ip.SrcAddr >= 192.168.137.100 ...')
Divert handle opened (filter='ifIdx == 4 and inbound ... ip.DstAddr == 172.16.10.58 and (tcp/udp.DstPort 20000-30000 ...)')
NAT ativo: 192.168.137.0/24 <-> 172.16.10.58 (portas 20000-30000)
DHCP no AP (ifIndex=15, pool 192.168.137.100-192.168.137.199)
DNS em 192.168.137.1:53 -> 172.16.0.10, 172.16.0.2
painel em http://192.168.137.1:8777
```

## 0. Cliente real (POCO-X7-Pro) e o NAT no layer NETWORK_FORWARD

O celular de teste é um **POCO-X7-Pro** (Android 17/HyperOS, build
`2412DPC0AG/CP2A.260605.016`), MAC `12:34:23:C5:5A:3B`, que associa ao SSID `ashewj`
e recebe `192.168.137.101` por DHCP.

### Sintoma e causa raiz

O aparelho conectava, recebia DHCP, resolvia DNS pelo gateway (`192.168.137.1:53`),
recebia `204` do portal (`http://192.168.137.1/`), mas continuava exibindo **"sem
internet"** e não enviava tráfego para fora. O banco mostrava `flows = 0`.

A causa estava no WinDivert: o handle `_ap` (layer padrão **`NETWORK`**) só vê pacotes
com origem/destino no **próprio host** (DNS, portal, DHCP). O tráfego do celular para
IPs externos é **roteado** pelo Windows (trânsito), e só aparece no layer
**`NETWORK_FORWARD`** — e somente se o **IP forwarding IPv4** estiver habilitado na
interface por onde o pacote chega (a interface do AP, ifIndex 15). Sem isso o pacote
era roteado para a Ethernet **sem NAT** (`pktmon.txt` de 08:51 mostrava SYNs do
`192.168.137.101` saindo com MAC do uplink e src ainda da faixa do hotspot) e o
upstream não respondia.

Prova isolada do layer (`state/exp_forward.txt`, 09:05:03): um pacote INBOUND injetado
na iface 15 com src `192.168.137.150` → `1.1.1.1:53` foi capturado por um handle
`Layer.NETWORK_FORWARD`; ao ser reescrito para `172.16.10.58:20000` e reinjetado como
OUTBOUND na iface 4, a resposta DNS real de `1.1.1.1:53` voltou (89 bytes).

### Correção implementada

- `ashconnect/nat.py`: novo handle `_fw` em `pydivert.Layer.NETWORK_FORWARD`, com filtro
  `ip and (tcp or udp or icmp) and ip.SrcAddr >= 192.168.137.100 and ip.SrcAddr <= 192.168.137.199`.
  O tráfego capturado passa pelo mesmo `_handle_client` (aloca porta pública, traduz
  src IP/porta, extrai SNI/HTTP, contabiliza bytes) e é reinjetado pelo handle `_ap`
  como OUTBOUND na interface do uplink; a volta continua sendo capturada por `_up`
  (`ifIdx == 4 and inbound and ip.DstAddr == 172.16.10.58 and porta 20000–30000`).
- `ashconnect/nat.py`: `set_ip_forwarding(ifindex, enabled)` via
  `Set-NetIPInterface -InterfaceIndex 15 -AddressFamily IPv4 -Forwarding Enabled/Disabled`.
- `ashconnect/service.py`: ao subir liga o forwarding IPv4 na interface do AP e no stop
  desliga (antes de remover o IP do AP). Log: `IP forwarding IPv4 habilitado na iface 15`.
- `_pass` para pacotes do layer forward devolve ao stack como OUTBOUND (na iface do AP
  quando o destino é a própria rede do hotspot, senão no uplink).
- Logs de depuração (`ASHCONNECT_DEBUG=1`): `FW RX ... flags=0x..` (flags TCP reais via
  `control_bits`: `0x02` SYN, `0x10` ACK, `0x18` PSH+ACK), `NAT tcp/udp ...`,
  `HTTP RESP <status> ...` (nível INFO; status da primeira resposta HTTP/1.x de cada fluxo).

### Evidências após a correção (celular real)

O celular reconectou sozinho às **09:09:59** e depois às **09:12:02**; a partir daí
todo o tráfego externo passou pelo NAT (`state/ashconnect.log`):

```
09:09:59 INFO ashconnect.dhcp  DHCP ACK 12:34:23:C5:5A:3B -> 192.168.137.101 (POCO-X7-Pro)
09:09:59 INFO ashconnect.dns   DNS 192.168.137.101 connectivitycheck.gstatic.com A -> 142.251.150.120
09:09:59 INFO ashconnect.nat   NAT tcp 192.168.137.101:56558 -> 142.251.150.120:80 (porta 20002)
09:09:59 INFO ashconnect.nat   NAT tcp 192.168.137.101:48916 -> 142.251.150.120:443 (porta 20003)
09:09:59 INFO ashconnect.nat   NAT udp 192.168.137.101:40758 -> 71.18.42.237:443 (porta 20005)
09:10:00 DEBUG ashconnect.portal portal: GET / de 192.168.137.101
09:10:02 INFO ashconnect.nat   NAT udp 192.168.137.101:40758 -> 57.144.67.32:443 ...
```

Fluxos no SQLite (exemplos; `select ... from flows order by bytes_in desc`):

| Cliente | Proto | Destino | Domínio (origem) | bytes_out | bytes_in |
|---|---|---|---|---|---|
| `192.168.137.101` | udp | `57.144.67.32:443` | `media-gru1-1.cdn.whatsapp.net` (dns) | 17.239 | 2.327.990 |
| `192.168.137.101` | tcp | `167.82.86.13:443` | `log19-normal-alisg.tiktokv.com` (sni) | 41.445 | 390.639 |
| `192.168.137.101` | tcp | `34.104.35.123:80` | `edgedl.me.gvt1.com` (dns) | 9.041 | 204.288 |
| `192.168.137.101` | udp | `142.251.150.120:443` | `www.gstatic.com` (dns) | 9.528 | 156.173 |
| `192.168.137.101` | tcp | `172.217.114.4:443` | `youtubei.googleapis.com` (dns) | 35.322 | 118.909 |
| `192.168.137.101` | tcp | `142.251.150.120:80` | `connectivitycheck.gstatic.com` (dns) | 495 | 414 |
| `192.168.137.101` | tcp | `142.251.150.120:443` | `connectivitycheck.gstatic.com` (dns) | 1.386 | 5.466 |
| `192.168.137.101` | tcp | `142.251.157.14:80` | `clients3.google.com` (dns) | 403 | 291 |

A checagem de conectividade do Android (`connectivitycheck.gstatic.com`) completou
`GET /generate_204` em HTTP (414 bytes de resposta, fluxo fechado) e HTTPS, e a
segunda checagem (`clients3.google.com`) também recebeu resposta — é o que faz o
ícone de "sem internet" sumir. O tráfego de aplicativos reais (WhatsApp, TikTok,
YouTube, Spotify, Facebook, Google Play Services) seguiu em TCP 443, UDP 443 (QUIC)
e TCP 5228.

Prova reproduzível em `state/test_phone_internet.txt` (09:12:34, `tools/verify_internet.py`):

```
[OK] servico no ar: SSID=ashewj uplink=172.16.10.58 ap_ifIndex=15
[OK] cliente cadastrado: POCO-X7-Pro mac=12:34:23:C5:5A:3B ip=192.168.137.101
[OK] cliente online agora: online=True ultimo_visto=09:12:31
[OK] DHCP lease: 09:12:02 lease 12:34:23:C5:5A:3B 192.168.137.101 POCO-X7-Pro
[OK] DNS do cliente: 387/387 NOERROR | ultima: 09:12:18 rtlog19-normal-alisg.tiktokv.com -> ...
[OK] fluxos externos com ida e volta: 249 fluxos | enviado=2692275 B recebido=29946588 B
[OK] bytes recebidos da internet: 29946588 B em 249 fluxos externos
[OK] dominios identificados (SNI/DNS): 204 fluxos com dominio; ...
[OK] validacao de internet do aparelho: clients3.google.com tcp:80 out=403 in=291 closed=0; connectivitycheck.gstatic.com tcp:80 out=495 in=414 closed=1; connectivitycheck.gstatic.com tcp:443 out=1386 in=5466 closed=1; ...
[OK] requisicoes HTTP do aparelho: ... GET 192.168.137.1/ (Dalvik/2.1.0 ... Android 17 ...)
RESULT=OK
```

O estoque de fluxos cresceu para 263 fluxos / ~20 MB recebidos durante a validação
(09:09:59–09:12:34), sem nenhum cliente de teste no banco — só o `POCO-X7-Pro`.
Os testes sintéticos `test_ap_nat.py` (UDP/DNS pelo forward layer) e
`test_ap_inbound.py` (inbound até o DNS do gateway) passaram às 09:07:41/43
(`state/test_ap_nat_fw.out`, `state/test_ap_inbound_fw.out`); os registros sintéticos
do IP de teste são apagados pelo próprio teste.

### Verificação final (09:17–09:19, serviço recarregado com o código final)

- Às **09:17:11** o celular reconectou (`DHCP ACK 12:34:23:C5:5A:3B -> 192.168.137.101`),
  resolveu `connectivitycheck.gstatic.com` e o log registrou
  `HTTP RESP 204 connectivitycheck.gstatic.com (cliente 192.168.137.101)`; às
  **09:17:14** veio `HTTP RESP 204 clients3.google.com (cliente 192.168.137.101)`.
- Os `FW RX` passaram a ser descritos sem `?`, com as flags TCP reais
  (`flags=0x02` SYN, `flags=0x10` ACK, `flags=0x18` PSH+ACK). Amostra salva em
  `state/test_phone_log.txt`.
- `tools/verify_internet.py` às **09:17:50**: `RESULT=OK` — 481 fluxos externos com ida
  e volta, 74.584.552 B recebidos, 501/501 DNS `NOERROR` e o check
  `resposta HTTP 200/204 da validacao (log)` confirmado.
- `tools/test_ap_nat.py` e `tools/test_ap_inbound.py` repetidos às **09:18:52**
  (elevados): ambos `RESULT=OK` (`state/test_ap_nat_fw.out`: fluxo id=574,
  57 B enviados / 89 B de resposta real de `1.1.1.1:53`; `state/test_ap_inbound_fw.out`:
  `example.org` `NOERROR`). Os registros sintéticos foram apagados: consulta ao banco
  confirmou **0** fluxos/DNS/HTTP de teste ou sem MAC e apenas o `POCO-X7-Pro` em
  `clients`.
- O serviço foi deixado em produção **sem** `ASHCONNECT_DEBUG` (PID 9952, desde
  **09:18:22**), com `IP forwarding IPv4 habilitado na iface 15`. O celular reconectou
  às 09:18:37 e as linhas `HTTP RESP 204 connectivitycheck.gstatic.com` (09:18:37) e
  `HTTP RESP 204 clients3.google.com` (09:18:41) continuam sendo registradas em INFO.
- `tools/verify_internet.py` às **09:19:00** (`state/test_phone_internet.txt`):
  `RESULT=OK` — 513 fluxos externos, 5.254.190 B enviados, 78.819.948 B recebidos,
  520/520 DNS `NOERROR`, `HTTP RESP 204` no log.
- Observação: o celular se reassocia ao AP a cada ~2 min (eventos WLAN 11004/20019:
  09:09:59 → 09:11:59 → 09:12:02, 09:14:02 → 09:14:04, …), padrão que já ocorria antes
  da correção do NAT (08:28–08:55). A reconexão leva 2–3 s, renova DHCP e o tráfego
  continua; não é causada pelo NAT. A causa desse ciclo de **120 s** foi identificada
  e corrigida depois (ver §10): o cliente legado precisa do `WiFiDirectDevice` criado
  em `ConnectionRequested`; após a correção os eventos `11004` cessaram.

## 1. DHCP — DISCOVER/OFFER e REQUEST/ACK reais

> Evidência histórica anterior à remoção do cliente sintético `test-client`. Hoje
> `tools/test_dhcp.py` usa o MAC `02:11:22:33:44:55` e o remove do banco no `finally`;
> o painel lista apenas clientes reais (`clients` online/histórico de verdade).

`tools/test_dhcp.py 15` injeta datagramas DHCP reais na interface do AP (WinDivert) e
captura a resposta no fio.

Saída (`state/test_dhcp.out`):

```
AP ifIndex 15 | MAC 02:11:22:33:44:55
1) enviando DISCOVER ...
   [wire] 192.168.137.1:67 -> 255.255.255.255:68 len=303 tipo=2 yiaddr=192.168.137.100
   OFFER type=2 yiaddr=192.168.137.100 router=192.168.137.1 dns=192.168.137.1 mask=255.255.255.0 lease=86400 dominio=local
2) enviando REQUEST do IP ofertado ...
   [wire] 192.168.137.1:67 -> 255.255.255.255:68 len=303 tipo=2 yiaddr=192.168.137.100
   [wire] 192.168.137.1:67 -> 255.255.255.255:68 len=303 tipo=5 yiaddr=192.168.137.100
   ACK   type=5 yiaddr=192.168.137.100 server=192.168.137.1
OK: DHCP respondeu OFFER+ACK na interface do AP
```

Log do serviço:

```
DHCP OFFER 02:11:22:33:44:55 -> 192.168.137.100 (test-client)
DHCP ACK   02:11:22:33:44:55 -> 192.168.137.100 (test-client)
```

O lease ficou registrado e o cliente aparece com nome (`/api/clients`):

```json
{"mac":"02:11:22:33:44:55","ip":"192.168.137.100","hostname":"test-client",
 "vendor":null,"first_seen":...,"last_seen":...,"bytes_in":...,"bytes_out":...}
```

> Nota de implementação: o DHCP escuta **somente** `ifIdx == 15` (interface do AP) via
> WinDivert. Um socket `0.0.0.0:67` capturava broadcasts DHCP da LAN corporativa —
> problema observado e corrigido. O envio da resposta usa socket UDP em
> `192.168.137.1:67` com `SO_BROADCAST` (o reply injetado via WinDivert não aparecia
> no fio; o socket gera o pacote real na interface).

## 2. NAT — tráfego real de ponta a ponta

`tools/test_nat.py 15 4` dá ao host o endereço `192.168.137.100/32` (mesmo IP que o DHCP
distribui) e abre sockets reais com esse source. Todo o tráfego passa pelo NAT do
ash-connect, que traduz para `172.16.10.58:<porta 20000+>`.

Saída (`state/test_nat.out`):

```
AP ifIndex 15 | uplink ifIndex 4 | cliente 192.168.137.100
1) UDP/DNS real (1.1.1.1:53)
   socket cliente em 192.168.137.100:59091
   resposta de 1.1.1.1:53 len=61 id=0x4242 answers=2
2) TCP/HTTP real (1.1.1.1:80)
   conectando de 192.168.137.100:23334
   recebido 389 bytes | HTTP/1.1 301 Moved Permanently
3) TLS/SNI real (one.one.one.one:443)
   conectando de 192.168.137.100:23335
   handshake OK: TLSv1.3 cipher=TLS_AES_256_GCM_SHA384
   resposta TLS: HTTP/1.1 200 OK
--- resultado ---
   dns: OK
   http: OK
   tls: OK
```

Fluxos gravados no SQLite (domínio + origem do domínio + bytes):

```
('tcp', '1.1.1.1', 443, 'one.one.one.one', 'sni',  1691, 63029)
('tcp', '1.1.1.1',  80, 'one.one.one.one', 'http',  302,   601)
('udp', '1.1.1.1',  53, None,              None,     57,    89)
```

HTTP registrado separadamente:

```
('one.one.one.one', '/', 'GET', 'ash-connect-test')
```

O log do serviço mostra a criação dos mapeamentos com portas públicas:

```
NAT udp 192.168.137.100:59091 -> 1.1.1.1:53  (porta 20000)
NAT tcp 192.168.137.100:23334 -> 1.1.1.1:80  (porta 20001)
NAT tcp 192.168.137.100:23335 -> 1.1.1.1:443 (porta 20002)
```

Isso prova os dois sentidos do NAT com pacotes reais: ida traduzida (IP+porta), volta
traduzida para o cliente, e contabilização por fluxo. Foi assim que apareceu o bug de
escolha do IP público (o `Get-NetIPAddress` pegava o `192.168.137.100/32` do teste e o
NAT publicava o IP errado) — corrigido com `Find-NetRoute`, que retorna a origem real da
rota padrão.

## 3. ICMP — echo real com tradução de id

`tools/test_icmp.py 15 4` usa um socket ICMP cru com source `192.168.137.100` e envia
echo requests reais para `1.1.1.1`. O NAT traduz o identificador ICMP, reescreve o IP de
origem e, na volta, restaura o id original antes de entregar o reply ao cliente.

Saída (`state/test_icmp.out`):

```
AP ifIndex 15 | uplink ifIndex 4 | cliente 192.168.137.100
  ip 192.168.137.100: ADDED
1) ICMP echo real (1.1.1.1)
   seq=1: reply de 1.1.1.1 type=0 code=0 id=0x4141 seq=1 len=24 rtt=17.8ms
   seq=2: reply de 1.1.1.1 type=0 code=0 id=0x4141 seq=2 len=24 rtt=18.0ms
   seq=3: reply de 1.1.1.1 type=0 code=0 id=0x4141 seq=3 len=24 rtt=13.7ms
   replies=3/3 rtt médio=16.5ms
--- flows icmp no SQLite (últimos 5) ---
    ('icmp', '1.1.1.1', 0, None, None, 132, 132)
--- resultado ---
   icmp: OK
```

Log do serviço (o id público 20000 foi alocado para o fluxo):

```
NAT icmp 192.168.137.100:16705 -> 1.1.1.1:0 (porta 20000)
```

Os três echo requests compartilham o mesmo id de origem (`0x4141` = 16705), então existe
**um** mapeamento para os três pacotes — comportamento correto de NAT para ICMP. Bytes
contabilizados nos dois sentidos (132 = 3 × 44 bytes de IP+ICMP).

## 4. DNS proxy — resolução e log

Consultas reais feitas **contra o proxy** em `192.168.137.1`:

```
OK  github.com     -> 4.228.31.150
OK  example.org    -> 104.20.26.136, 172.66.157.237
OK  cloudflare.com -> 104.16.132.229, 104.16.133.229
```

Registros no banco (`state/test_dns.out`, `/api/dns`):

```
cloudflare.com     A NOERROR ["104.16.132.229", "104.16.133.229"]  1.2 ms
example.org        A NOERROR ["104.20.26.136", "172.66.157.237"] 10.9 ms
github.com         A NOERROR ["4.228.31.150"]                    17.1 ms
www.microsoft.com  A NOERROR ["www.microsoft.com-c-3.edgekey.net.", ...] 17.0 ms
```

## 5. CLI e API

`python -m ashconnect status`:

```
servico   : ATIVO
AP        : SSID=ashewj ifIndex=15 (Conexão Local* 2)
gateway   : 192.168.137.1  rede 192.168.137.0/24
clientes  : 1
dns       : 5 consultas registradas (ultimas 500)
banco     : C:\dev\internet\ash-connect\state\ashconnect.db

MAC                IP               NOME                       recb        env  visto
02:11:22:33:44:55  192.168.137.100  test-client            186.6 KB     6.0 KB  16/12 01:19:53
```

`python -m ashconnect flows --limit 6`:

```
16/12 01:19:44  192.168.137.100 tcp  1.1.1.1:443    one.one.one.one      61.8 KB    1.8 KB
16/12 01:19:44  192.168.137.100 tcp  1.1.1.1:80     one.one.one.one        601 B     302 B
16/12 01:19:44  192.168.137.100 udp  1.1.1.1:53     -                       89 B      57 B
```

API JSON (`/api/status`, `/api/flows`):

```json
{"running":true,"ssid":"ashewj","gateway":"192.168.137.1","subnet":"192.168.137.0/24",
 "public_ip":"172.16.10.58","uplink":"Realtek PCIe GbE Family Controller","ap_ifindex":15,
 "clients":1}

[{"id":14,"proto":"tcp","dst_ip":"1.1.1.1","dst_port":443,"domain":"one.one.one.one",
  "source":"sni","bytes_out":1771,"bytes_in":63103,"closed":1,
  "mac":"02:11:22:33:44:55","ip":"192.168.137.100"}]
```

## 6. Como reproduzir

```powershell
# serviço (elevado)
python -m ashconnect start

# DHCP E2E (injetado na iface do AP)
python tools\test_dhcp.py 15

# NAT E2E (adiciona 192.168.137.100/32 ao uplink e testa DNS/HTTP/TLS; limpa no fim)
python tools\test_nat.py 15 4

# ICMP E2E (echo real com tradução de id; limpa o IP de teste no fim)
python tools\test_icmp.py 15 4

# NAT pelo caminho do AP (pacote INBOUND na iface 15 entra no forward layer)
python tools\test_ap_nat.py 15

# entrada pelo AP até o DNS do gateway
python tools\test_ap_inbound.py 15

# prova de internet do cliente real (API + SQLite)
python tools\verify_internet.py 12:34:23:C5:5A:3B 192.168.137.101

# forwarding IPv4 precisa estar habilitado na interface do AP (o serviço liga)
Get-NetIPInterface -InterfaceIndex 15 -AddressFamily IPv4 | Select-Object InterfaceIndex,Forwarding

# DNS proxy
Resolve-DnsName -Server 192.168.137.1 github.com

# histórico
python -m ashconnect flows --limit 20
python -m ashconnect dns   --limit 20
python -m ashconnect http  --limit 20
```

`tools/test_nat.py`, `tools/test_icmp.py`, `tools/test_ap_nat.py`,
`tools/test_ap_inbound.py` e `tools/test_dhcp.py` removem ao final o IP/MAC de teste e
os registros sintéticos (fluxos/DNS/HTTP/cliente), para o painel não exibir clientes de
teste. O `test_nat.py`/`test_icmp.py` adicionam `192.168.137.100/32` ao uplink e o
removem automaticamente no fim.

## 7. Ciclo de vida — start, status, stop

Subida (log real):

```
ash-connect iniciando (SSID=ashewj)
uplink: Realtek PCIe GbE Family Controller (Ethernet) ip=172.16.10.58 ifIndex=4
AP no ar: SSID=ashewj ifIndex=15 (Conexão Local* 2)
NAT ativo: 192.168.137.0/24 <-> 172.16.10.58 (portas 20000-30000)
DHCP no AP (ifIndex=15, pool 192.168.137.100-192.168.137.199)
DNS em 192.168.137.1:53 -> 172.16.0.10, 172.16.0.2
painel em http://192.168.137.1:8777
```

Parada (`state\service.stop` → `python -m ashconnect stop`):

```
arquivo de controle de parada encontrado
encerrando.
Divert handle closed.   (×4 — AP, cliente, público, DHCP)
AP encerrado
parado
```

Verificações depois do stop:

```
processos ashconnect restantes : (nenhum)
state\service.pid              : False (removido)
192.168.137.1 no sistema       : (vazio — AP removido)
192.168.137.100 no sistema     : (vazio — IP de teste removido)
painel 8777                    : conexão recusada
```

`python -m ashconnect status` com o serviço parado continua funcionando (lê o banco):

```
servico   : parado
gateway   : 192.168.137.1  rede 192.168.137.0/24
clientes  : 1
dns       : 7 consultas registradas (ultimas 500)
```

## 8. Independência do Connectify — desinstalação e revalidação

O ash-connect não usa nenhum arquivo, driver ou serviço do Connectify:

- **Código**: busca por `connectify|cnnctfy|LibHotspot|OneAPNative|NetServices` nos
  fontes/configs do projeto retorna **0 referências**.
- **Processo em execução**: os 58 módulos carregados pelo PID do ash-connect incluem
  apenas o `WinDivert64.dll` do `pydivert`
  (`C:\Python\Python314\Lib\site-packages\pydivert\windivert_dll\WinDivert64.dll`);
  nenhum módulo Connectify (`state/mods_ashconnect.txt`). O serviço `WinDivert` do
  kernel aponta para o driver do próprio `pydivert` (`WinDivert64.sys`).
- **AP**: WinRT nativo do Windows (`WiFiDirectAdvertisementPublisher` +
  `LegacySettings`), não a DLL do Connectify.

Mesmo com o serviço `Connectify` já `Stopped/Disabled`, o driver LWF legado
`cnnctfy4` (Connectify LightWeight Filter 3.2.26.1) continuava **carregado e vinculado**
a Wi-Fi, Ethernet e `Conexão Local* 2` (o próprio adaptador do AP), porque só o serviço
tinha sido desativado. Como não é utilizado, o Connectify foi **desinstalado**:

```
netcfg -u nt_cnnctfy4                    -> concluído; bindings restantes: 0
pnputil /delete-driver oem146.inf /uninstall -> pacote cnnctfy4_lwf.inf excluído
sc.exe delete Connectify                 -> êxito
Remove-Item C:\ProgramData\Connectify, %LOCALAPPDATA%\Connectify, pasta do programa
```

Verificação pós-remoção (`state/remove_connectify.txt`):

```
pasta C:\Program Files (x86)\Connectify : False
servicos Connectify                      : count=0
drivers cnnctfy                          : count=0
bindings Connectify                      : count=0
cnnctfy4.sys / oem146.inf                : False / False
ProgramData\Connectify / LocalAppData\Connectify : False / False
```

**Revalidação depois da desinstalação** (serviço parado, Connectify removido, start de
novo e testes E2E repetidos):

- `state/postuninstall_dhcp.out` — DISCOVER→OFFER e REQUEST→ACK (yiaddr
  `192.168.137.100`, router/DNS `.1`, lease 86400, domínio `local`).
- `state/postuninstall_nat.out` — UDP/DNS real, HTTP real (301) e TLS 1.3 com SNI
  `one.one.one.one`: `dns: OK`, `http: OK`, `tls: OK`.
- `state/postuninstall_icmp.out` — 3/3 echo replies de `1.1.1.1`: `icmp: OK`.

Ou seja, o hotspot sobe e funciona por completo **sem o Connectify instalado**. Os
artefatos do Connectify foram analisados antes da remoção e estão documentados em
[analise-connectify.md](analise-connectify.md).

**Limpeza final dos remanescentes** (`state/remove_connectify_final.txt`, 16/12/2026
09:53): ainda restavam cache/binários em `%LOCALAPPDATA%\Temp\Connectify` (incluindo
`adhosts.txt`, instalador e arquivos extraídos), `ConnectifyInstaller.exe`,
`ConnectifyUnicodeInstall.txt`, a pasta de atalhos do Menu Iniciar
`Connectify Hotspot 27`, o atalho `Connectify Hotspot 27.lnk` no Desktop Público e as
chaves `HKLM\SOFTWARE\Connectify` e
`HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Connectify`. Todos foram
removidos e a verificação pós-limpeza confirmou: 0 serviços, 0 drivers, 0 pastas de
programa/dados, 0 itens Temp com nome Connectify, chaves de registro e atalhos
ausentes. A `adhosts.txt` original foi preservada somente como cópia de trabalho em
`lists/adhosts.txt` (SHA-256 idêntico ao artefato analisado).

## 9. Adblock DNS-level (lista do Connectify + listas públicas)

Implementação inspirada no adblocker do Connectify (análise em
[analise-connectify.md](analise-connectify.md) §6): o bloqueio acontece no
`dnsproxy.py`, antes do upstream, para todos os clientes do hotspot. As listas, regras,
exceções e hits ficam no mesmo `state/ashconnect.db`.

### 9.1 Listas e análise

- `lists/adhosts.txt` — cópia fiel do `adhosts.txt` do Connectify 27.1
  (`dominio=0.0.0.0`, 185.812 domínios únicos, SHA-256
  `fdffa107bcbaa606da03dca8b3d93d7e1ad2aa445cb6dd614e341d5cd2e1044b`).
- `lists/stevenblack-hosts.txt` — StevenBlack/hosts (formato hosts, SHA-256
  `72e830823b948cc113c1d76fbc88f20c64319e9c0573cd0d9267f38aa365fa27`).
- `lists/adguard-dns.txt` — AdGuard DNS filter (ABP/AdGuard, SHA-256
  `4f1c736b3187b3c5255da92c04ae052c2344f6d3546f9174936a0148299497ab`).
- `lists/easylist.txt` — EasyList (ABP, SHA-256
  `d3bfc79e8703a3de6468425f1ca87f54053e1dff4bb9a17cfdca773605dca6af`).

Importação das 4 listas em banco temporário (`state/test_adblock_bench.txt`,
16/12/2026):

```
importacao das 4 listas (DB temporario): 5.48s
  connectify-adhosts   blocks= 185796 allows=  0 skipped=    16 reasons={'alias_local': 7, 'dominio_invalido': 9}
  stevenblack          blocks=  90753 allows=  0 skipped=    12 reasons={'ip_nao_sinkhole': 10, 'dominio_invalido': 2}
  adguard-dns          blocks= 205672 allows= 11 skipped=   794 reasons={'wildcard_ou_path': 725, 'url_nao_suportada': 1, 'regra_generica': 47, 'path_especifico': 21}
  easylist             blocks=  50711 allows= 54 skipped= 15680 reasons={'regra_generica': 180, 'wildcard_ou_path': 3891, 'path_especifico': 3, 'url_nao_suportada': 6, 'cosmetica': 11289, 'modificador_contexto': 150, 'vazia': 7, 'excecao_cosmetica': 154}
total: rules_block=430257 rules_allow=65 lists=4
carga inicial do engine: 0.99s -> {'enabled': True, 'revision': 5, 'rules_block': 430257, 'rules_allow': 65}
```

O próprio banco de produção foi importado com `python -m ashconnect adblock update
--offline` (sem parar o serviço; transações atômicas e engine recarrega por
`revision`). Em seguida, `python -m ashconnect adblock status` e `lists` mostraram
`430257 bloqueios, 65 excecoes`, `rev 5`, 4 listas ativas. Checagem de domínios
essenciais (`adblock check`):

```
connectivitycheck.gstatic.com: decisao=none efetivo=none (adblock ligado)
clients3.google.com: decisao=none efetivo=none (adblock ligado)
github.com: decisao=none efetivo=none (adblock ligado)
www.google.com: decisao=none efetivo=none (adblock ligado)
api.whatsapp.com: decisao=none efetivo=none (adblock ligado)
googleads.g.doubleclick.net: decisao=block efetivo=block (adblock ligado)
  block regra=googleads.g.doubleclick.net listas=connectify-adhosts,stevenblack hits=0
```

No benchmark, `www.googletagmanager.com`, `pagead2.googlesyndication.com`,
`stats.g.doubleclick.net`, `adservice.google.com`, `app-measurement.com` e
`www.googleadservices.com` → `block`; `graph.facebook.com`, `instagram.com`,
`www.youtube.com`, `i.ytimg.com`, `api.github.com` e `play.google.com` → `none`.

### 9.2 Testes unitários (`tools/test_adblock_unit.py`)

Executado com banco temporário — cobre parsers (`connectify`, `hosts`, `adblock`,
`domains`), exceção `@@` prevalecendo, `$badfilter`, modificadores/cosméticos
ignorados, aliases locais, engine (sufixo, regra mais específica, allow vence,
toggle on/off), regras manuais (add/remove block e allow), remoção de lista, sinkhole
DNS (`A→0.0.0.0`, `AAAA→::`, `MX→NODATA`, domínio normal via upstream, exceção allow
via upstream, toggle desligado via upstream), gravação em `dns` com
`rcode=BLOCKED`/`adblock_hits` e estatísticas. Resultado final: `ALL UNIT TESTS OK`.

### 9.3 Teste E2E contra o serviço em produção

Serviço reiniciado como Administrador (forwarding iface 15 `Enabled`) com as listas
já no banco; log de subida:

```
09:42:25 INFO    ashconnect         ash-connect iniciando (SSID=ashewj)
09:42:26 INFO    ashconnect.adblock adblock: 430257 dominios bloqueados, 65 excecoes (rev 5)
09:42:26 INFO    ashconnect         adblock: ligado (430257 bloqueios, 65 excecoes, rev 5)
```

`tools/test_adblock_e2e.py` → `state/test_adblock_e2e_ui.txt` (execução após o
layout por aparelho; ver §11): **34 testes, 34 OK, 0 falhas, `RESULT=OK`**.
Pontos provados (consultas DNS reais ao gateway `192.168.137.1:53`, UDP e TCP):

- Domínio bloqueado (`googleads.g.doubleclick.net`): `A → 0.0.0.0`,
  `AAAA → ::`, `MX → NOERROR/NODATA`, via TCP `A → 0.0.0.0`.
- Subdomínio (`foo.doubleclick.net`) bloqueado por sufixo.
- Domínios essenciais seguem resolvendo de verdade: `connectivitycheck.gstatic.com`,
  `www.google.com`, `github.com`, `api.whatsapp.com` (NOERROR com IPs reais).
- Histórico no SQLite: `dns` com `rcode=BLOCKED`/`answers=["0.0.0.0"]` e
  `adblock_hits` com IP/MAC/domínio/tipo/regra.
- Exceção manual via API (`POST /api/adblock/add` `doubleclick.net` allow): lookup
  `decision=allow`, `stats.g.doubleclick.net` e subdomínios passam a resolver de
  verdade; `POST /api/adblock/remove` remove e o domínio volta a `0.0.0.0`.
- Toggle: `POST /api/adblock/toggle {"enabled": false}` → engine desligada, domínio
  bloqueado resolve de verdade; `{"enabled": true}` → engine recarrega e volta a
  bloquear.
- API/painel/CLI: HTML do painel com card de resumo “Anúncios bloqueados” contendo
  `#abtotal` e o checkpill (`<input type="checkbox" id="abpill" role="switch">` +
  `#abpillwrap`) para ativar/desativar; o painel “Dispositivos” da home e os 8
  painéis da visão do aparelho (incluindo os 4 globais de adblock) têm chevron no
  topo (`class="chev"`, 9 no total) e recolhem/expandem ao clique
  (`.panel.collapsed`, `aria-expanded`); a tela inicial (`#homeView`) e a visão do
  aparelho (`#deviceView` + `#backbtn`) alternam por hash; além da seção “Adblock
  (DNS-level…”, endpoints `/api/adblock`, `/lists`, `/rules?q=doubleclick`, `/hits`,
  `adblock blocked --limit 3` e `adblock check googleads.g.doubleclick.net`
  (`decisao=block`). O JS do painel foi validado com `node --check` (exit 0).
- Cleanup do teste removeu apenas registros sintéticos: `14 dns, 7 adblock_hits,
  6 events sinteticos removidos`; o banco ficou só com o cliente real
  `POCO-X7-Pro` (`12:34:23:C5:5A:3B`, `192.168.137.101`).

### 9.4 Hit real do celular e internet após o adblock

Após o cleanup, o próprio `POCO-X7-Pro` consultou domínios de anúncios e foi
bloqueado em duas ocasiões — evidência em `state/test_adblock_phone.txt`:

```
16/12 09:50:40  192.168.137.101 sdkv2.imaginationunwired.com  A   regra=sdkv2.imaginationunwired.com (block)
16/12 09:45:33  192.168.137.101 api.ad.intl.xiaomi.com        A   regra=api.ad.intl.xiaomi.com (block)
09:45:33 INFO    ashconnect.dns  ADBLOCK BLOCK 192.168.137.101 api.ad.intl.xiaomi.com A rule=api.ad.intl.xiaomi.com
09:50:40 INFO    ashconnect.dns  ADBLOCK BLOCK 192.168.137.101 sdkv2.imaginationunwired.com A rule=sdkv2.imaginationunwired.com
dns BLOCKED: [{'id': 1012, ..., 'qname': 'api.ad.intl.xiaomi.com', 'qtype': 'A', 'rcode': 'BLOCKED', 'answers': '["0.0.0.0"]'}, {'id': 1094, ..., 'qname': 'sdkv2.imaginationunwired.com', 'qtype': 'A', 'rcode': 'BLOCKED', 'answers': '["0.0.0.0"]'}]
adblock_hits: [{'id': 15, ..., 'ip': '192.168.137.101', 'mac': '12:34:23:C5:5A:3B', 'qname': 'api.ad.intl.xiaomi.com', 'qtype': 'A', 'rule': 'api.ad.intl.xiaomi.com', 'kind': 'block'}, {'id': 23, ..., 'qname': 'sdkv2.imaginationunwired.com', 'qtype': 'A', 'rule': 'sdkv2.imaginationunwired.com', 'kind': 'block'}]
```

`/api/adblock` nesse momento: `enabled=true`, `rules_block=430257`, `rules_allow=65`,
`lists=4`, `hits_total=2`, `top_blocked=[{"rule":"api.ad.intl.xiaomi.com","hits":1},
{"rule":"sdkv2.imaginationunwired.com","hits":1}]`,
`top_clients=[{"ip":"192.168.137.101","mac":"12:34:23:C5:5A:3B","hits":2}]`.

Com o adblock ativo, `tools/verify_internet.py` foi executado novamente
(`state/test_phone_internet_adblock.txt`, 09:45:21) e retornou **`RESULT=OK`** em
todas as verificações: serviço no ar, cliente online, DHCP lease, DNS do celular
(962/964 NOERROR), fluxos externos com ida/volta (1.627 fluxos, 366.859.560 B
recebidos), domínios por SNI/DNS, validação de internet (`clients3.google.com` e
`connectivitycheck.gstatic.com` com `HTTP RESP 204`) e requisições HTTP do aparelho.

## 10. Correção da reconexão a cada 120 s (listener + `WiFiDirectDevice`)

### Sintoma e causa raiz

O celular `POCO-X7-Pro` era desassociado e reassociava ao AP `ashewj` a cada ~122 s.
O log `Microsoft-Windows-WLAN-AutoConfig/Operational` mostrava ciclos de `11004`
(segurança interrompida) → `20019` (associação) → `11010`/`20020`/`11005`, com a
associação sempre ~120,1 s antes do `11004` (ex.: 10:01:58.691 → 10:03:58.790 =
120,099 s; 10:04:01.533 → 10:06:01.637 = 120,104 s; 10:06:04.071 → 10:08:04.184 =
120,113 s). O baseline completo está em `state/wlan_reconnect_baseline.txt`
(14 eventos `11004` entre 09:45:01 e 10:12:11, últimos intervalos de 122–125 s).

O serviço e o publisher estavam estáveis (`/api/status running=true`, sem restart em
`ashconnect.log`; `ap.log` só com o start; `publisher status=Started`), havia tráfego
contínuo do celular e o lease DHCP era de 86400 s. A causa é do modo legado do Wi-Fi
Direct: o `ap_host.ps1` só chamava `WiFiDirectAdvertisementPublisher.Start()`. O
Windows (WLAN-AutoConfig/driver) desassocia o cliente legado **120 s** após a
associação quando o processo do advertiser não registra o
`WiFiDirectConnectionListener` nem cria o `WiFiDirectDevice` correspondente via
`WiFiDirectDevice.FromIdAsync` no evento `ConnectionRequested` (padrão da amostra
oficial `WiFiDirectLegacyAP`: `ConnectionRequested` → `GetConnectionRequest()` →
`DeviceInformation.Id` → `FromIdAsync` → manter o objeto vivo).

### Correção implementada

- `ashconnect/WfdKeeper.cs`: classe C# compilada em `WfdKeeper.dll` e carregada pelo
  `ap_host.ps1` **no mesmo processo** do publisher. Registra
  `WiFiDirectConnectionListener.ConnectionRequested` (via `TypedEventHandler`), chama
  `WiFiDirectDevice.FromIdAsync(info.Id)` com retentativas e mantém os
  `WiFiDirectDevice` em lista estática até a desconexão (`ConnectionStatusChanged`),
  tratando exceções sem derrubar o AP. Loga em `state/wfd.log`.
- `ashconnect/ap_host.ps1`: compila `WfdKeeper.cs` automaticamente se
  `WfdKeeper.dll` não existir/estiver desatualizada (referências `Facades`,
  `System.Runtime.WindowsRuntime.dll` e `Windows.winmd`), inicia o keeper logo após
  o publisher ficar `Started` e registra o resultado em `state/ap.log`.

### Evidências após a correção (serviço em produção)

- Serviço reiniciado às 10:13:13 (PID do serviço `7184`, API `started_at=10:13:23`,
  `running=true`, `ssid=ashewj`, `ap_ifindex=15`, `clients=1`, `clients_total=1`).
- `state/ap.log`:
  `10:13:16.922 ap_host start ssid=ashewj` → `10:13:18.605 wfd keeper iniciado` →
  `10:13:19.111 publisher status=Started` → `10:13:19.664 READY ifindex=15`.
- `state/wfd.log`: `10:13:18.604 listener ativo` → `10:13:21.845 ConnectionRequested
  id=WiFiDirect#12:34:23:C5:5A:3B_LegacyPendingRequest name=12:34:23:C5:5A:3B` →
  `10:13:21.878 WiFiDirectDevice criado ... status=Connected` →
  `10:13:21.896 endpoint local=192.168.137.1 remoto=192.168.137.101`.
- Eventos WLAN desde 10:13:15 (`state/wlan_events_pos_fix.txt`): **apenas uma**
  associação (`20019` 10:13:21.765, `11010`/`20020`/`11005` em seguida) e **zero**
  `11004` até 10:25:31 — **~12 min** sem queda (o ciclo anterior derrubaria o cliente
  às ~10:15:21, ~10:17:23, ~10:19:25, ~10:21:27 e ~10:23:29).
- Tráfego real do celular no período pós-correção (SQLite, fluxos iniciados a partir
  de 10:13:21): **229 fluxos externos**, **185 com ida e volta**, **2.668.052 B
  enviados** e **100.769.347 B recebidos**, entre 10:13:23 e 10:25:15 (TikTok CDN,
  `v45.tiktokcdn.com`, `pull-flv-f77-tt01.tiktokcdn.com`, etc.). O celular não pediu
  novo DHCP nem DNS no período porque permaneceu associado (lease de 86400 s e cache
  DNS), o que é coerente com a ausência de reconexões.
- `tools/verify_internet.py` às 10:25:00 (`state/verify_internet_pos_wfd.txt`):
  **`RESULT=OK`** — serviço no ar, `POCO-X7-Pro` online (`ultimo_visto=10:24:53`),
  lease DHCP de 10:12:14, 2.999 fluxos externos (684.459.612 B recebidos), validação
  do Android e requisições HTTP do aparelho.
- Resumo consolidado: `state/test_wfd_keeper_stability.txt`.

## 11. Painel reorganizado: tela inicial + visão por aparelho

### 11.1 O que mudou

- A tela inicial (`#homeView`) mostra **apenas** os 7 cards de resumo — SSID, Gateway,
  Online agora, Consultas DNS, Fluxos, Uplink e “Anúncios bloqueados” (com o
  checkpill global `#abpill`) — e um único painel: **“Dispositivos (online e
  histórico)”**.
- Cada linha de aparelho (`.devrow`, clicável e acessível por teclado/Enter/Espaço)
  abre a **visão daquele aparelho** (`#deviceView`, rota `#/device/<MAC>` com o MAC
  codificado na URL); o botão `#backbtn` (“← Voltar”, seta SVG grossa `stroke-width
  3.2`) volta para `#/`. O estado é SPA no mesmo HTML, com `route()` disparada por
  `hashchange` (deep links funcionam). O cabeçalho `.devbar` tem o botão “Voltar”
  fixo à esquerda e centralizado verticalmente, enquanto `.devhead` (nome + status +
  MAC/IP/visto) fica centralizado horizontalmente na largura da barra (em telas
  estreitas `<760px` empilha com o botão no topo).
- A visão do aparelho tem 5 cards do aparelho (consultas DNS, fluxos, recebido,
  enviado, anúncios bloqueados do aparelho) e 8 painéis: 4 filtrados pelo aparelho
  (`ddns` consultas DNS, `dflows` fluxos, `dhttp` HTTP, `dabhits` bloqueios do
  aparelho) e os 4 painéis **globais** do adblock (listas, verificação/regra manual,
  domínios mais bloqueados, histórico global de hits). **Todos os 8 painéis da visão
  do aparelho vêm recolhidos por padrão** (`class="panel collapsed"` e
  `aria-expanded="false"` no HTML e em `route()` a cada entrada na visão); o painel
  “Dispositivos” da tela inicial continua aberto. Clicar no título (chevron) expande
  e recolhe; a expansão é mantida durante os refreshes automáticos da mesma visita.
- O **adblock continua global**: `#abpill` e os endpoints `/api/adblock`,
  `/api/adblock/lists`, `/api/adblock/rules`, `/api/adblock/toggle`, `/api/adblock/add`,
  `/api/adblock/remove`, `/api/adblock/check` e `/api/adblock/hits` (sem filtro) não
  mudam por aparelho; `#d_abstate` na visão do aparelho apenas indica o estado global.
  O filtro `?mac=`/`?ip=` em `/api/adblock/hits` afeta só a tabela de hits daquele
  aparelho, não o engine nem as listas/regras.
- Filtro por dispositivo: `ashconnect/db.py` ganhou `normalize_mac` e
  `_device_conditions`, e `dns_log`, `flows`, `http_log` e `adblock_hits` aceitam
  `mac`/`ip` opcionais; a condição SQL é `(mac=? OR ip=?)` para não perder registros
  antigos que só têm IP. Em `web.py`, `_device_filter` resolve MAC↔IP pelo cadastro
  (`client_by_mac`/`client_by_ip`) e aplica o filtro em `/api/dns`, `/api/flows`,
  `/api/http` e `/api/adblock/hits` (`?mac=` ou `?ip=`).
- Corrigido escape de regex no JS embutido (`location.hash.match(/^#\/device\/([^/]+)$/)`)
  e adicionado `<link rel="icon" href="data:,">` para eliminar 404 no console.

### 11.2 Teste local/offline de regressão (`tools/test_device_ui_local.py`)

Banco temporário + WebUI local na porta 8788 + Edge headless, sem tocar no banco nem
no serviço de produção. Evidência em `state/test_device_ui_local.txt`:
**24 testes, 24 OK, 0 falhas, `RESULT=OK`**:

- Store: `dns_log`, `flows`, `http_log` e `adblock_hits` filtram por MAC (inclusive
  minúsculo) e incluem registro só com IP do aparelho, sem vazar dados de outro MAC;
- API: `/api/dns`, `/api/flows`, `/api/http` e `/api/adblock/hits` com `?mac=` só
  trazem o aparelho; `?ip=` resolve o MAC pelo cadastro;
- browser: home com 7 cards + 1 painel (Dispositivos) e sem os painéis de detalhe;
  clique abre o aparelho certo (`#/device/12%3A34%3A23%3AC5%3A5A%3A3B`) com 5 cards +
  8 painéis **todos recolhidos** (`colapsados=8`, 0 tabelas visíveis); botão “Voltar”
  com seta SVG, `.devhead` centralizado na `.devbar` e botão alinhado à esquerda
  (diferença vertical 0 px); chevron expande/recolhe e expandir os 8 mostra 7
  tabelas; dados do outro aparelho não vazam; filtro de domínio dentro da visão
  funciona; deep link abre o outro aparelho isolado e também com os 8 painéis
  recolhidos; voltar retorna à home; `errors=[]`.

Validação estática: `python -m py_compile -W error ashconnect\web.py ashconnect\db.py`
exit 0 e o JS extraído do HTML passou em `node --check` (exit 0).

### 11.3 Deploy e produção (16/12/2026)

- `ash-connect stop` às 10:41 (saída limpa; forwarding ifIndex 15 desligado).
- Primeiro start às 10:41:27 (PID 18856): após o restart, o celular só reconectou às
  10:45:25 e o `WfdKeeper` falhou ao criar o `WiFiDirectDevice` (`FromIdAsync` com
  timeout `0x800705B4` e depois `E_FAIL`), repetindo quedas `11004` a cada ~30 s
  (10:45:56, 10:46:28, 10:47:01, 10:47:35, 10:47:58) — comportamento conhecido do
  `FromIdAsync` logo após o restart do publisher; log preservado em
  `state/wfd_fail_after_restart.log`.
- Novo `stop` + `start` às 10:48:07 (PID **16636**, API `started_at=10:48:16`):
  `state/ap.log` `10:48:11.115 ap_host start ssid=ashewj` → `10:48:11.441 wfd keeper
  iniciado` → `10:48:11.948 publisher status=Started` → `10:48:12.526 READY
  ifindex=15`. `state/wfd.log` `10:48:11.439 listener ativo` → `10:48:13.602
  ConnectionRequested ... 12:34:23:C5:5A:3B` → `10:48:13.625 WiFiDirectDevice criado
  ... status=Connected` → `10:48:13.644 endpoint local=192.168.137.1
  remoto=192.168.137.101`.
- Eventos WLAN desde 10:48:05: **1** associação (`20019` em 10:48:13) e **0**
  `11004` (até o fim dos testes, ~10:53; o celular ficou sem tráfego novo a partir
  de 10:51:17 e o painel passou a mostrar `online=false`, sem nenhuma queda WLAN).
- `/api/status` (10:53): `running=true`, `ssid=ashewj`, `ap_ifindex=15`,
  `public_ip=172.16.10.58`, `uplink=Realtek PCIe GbE Family Controller`,
  `clients_total=1`; forwarding ifIndex 15 `Enabled` / `Connected`.
- `state/verify_internet_pos_ui.txt` (10:50:38, `tools/verify_internet.py`):
  **`RESULT=OK`** em todas as verificações — serviço no ar, `POCO-X7-Pro` online
  (`ultimo_visto=10:50:37`), DHCP lease de 10:47:43, DNS do cliente 1507/1526
  NOERROR, 3287 fluxos externos com ida e volta (29.759.688 B enviados /
  747.248.484 B recebidos), domínios identificados, validação do Android
  (`clients3.google.com` e `connectivitycheck.gstatic.com` com `HTTP RESP 204`) e
  requisições HTTP do aparelho.
- `tools/test_device_ui.py` (somente leitura, contra produção; `state/test_device_ui.txt`):
  **21/21 OK, `RESULT=OK`** — HTML, 7 cards + 1 painel na home, 9 chevrons no total,
  visão do aparelho com botão voltar/cards/adblock global, `/api/clients` (só o
  cliente real), APIs filtradas `?mac=` (`/api/dns` 60, `/api/flows` 40,
  `/api/http` 30, `/api/adblock/hits` 17 registros), `/api/adblock` global
  (`enabled=True`, regras 430257, hits 17), browser home → clique → aparelho →
  voltar e `errors=[]`.
- `tools/test_adblock_e2e.py` (`state/test_adblock_e2e_ui.txt`): **34/34 OK,
  `RESULT=OK`**; cleanup: `14 dns, 7 adblock_hits, 6 events sinteticos removidos`.
  Após o cleanup: `/api/adblock` → `enabled=True`, `rules_block=430257`,
  `rules_allow=65`, `lists=4`, `hits_total=17` — todos os 17 hits reais do
  `POCO-X7-Pro` (`192.168.137.101`), incluindo 9 novos hits reais da reconexão
  (`api.ad.intl.xiaomi.com`, `engagements.appsflyer.com`, `firebaselogging.googleapis.com`,
  `sdkv2.imaginationunwired.com`, `rt.applovin.com`, `ms.applovin.com`,
  `sts.applovin.com`, `api16-access-ttp.tiktokpangle.us`, `api.firwinds.site`).
  Banco: `clients` só com `POCO-X7-Pro` (`12:34:23:C5:5A:3B` → `192.168.137.101`),
  nenhum cliente/registro sintético restante.
- Screenshots reais do teste: `state/ui_home.png` (home) e
  `state/ui_device_poco.png` (visão do `POCO-X7-Pro`).

### 11.4 Ajuste visual: painéis recolhidos por padrão + botão “Voltar” + cabeçalho centralizado

Mudanças em `ashconnect/web.py` (PAGE): os 8 painéis da visão do aparelho nascem com
`class="panel collapsed"` e `aria-expanded="false"` e `route()` volta a recolhê-los ao
entrar na visão; o botão passou de “← Dispositivos” para **“← Voltar”** com seta SVG
(`stroke-width="3.2"`); `.devbar` centraliza `.devhead` na largura toda (nome e linha
de status/MAC/IP/visto em `text-align:center`/`justify-content:center`, pill com
`display:inline-flex`) e posiciona `#backbtn` à esquerda com `top:50%` +
`translateY(-50%)`, ficando verticalmente alinhado mesmo quando o aparelho está
offline (meta quebra em duas linhas).

Deploy em 16/12/2026:

- 11:05:53 `stop` → 11:05:57 start (PID 5420); o celular reconectou às 11:06:24 mas o
  `FromIdAsync` falhou de novo (`0x800705B4`/`E_FAIL`, quedas `11004` às 11:06:54 e
  11:07:27) — mesmo comportamento pós-restart já visto em 10:41; log em
  `state/wfd_fail_1106.log`.
- 11:07:35 `stop` → 11:07:39 start (PID **17712**, API `started_at=11:07:45`):
  `state/ap.log` `11:07:39.485 ap_host start ssid=ashewj` → `11:07:39.843 wfd keeper
  iniciado` → `11:07:40.354 publisher status=Started` → `11:07:41.005 READY
  ifindex=15`; `state/wfd.log` `11:07:39.841 listener ativo` → `11:07:43.107
  ConnectionRequested 12:34:23:C5:5A:3B` → `11:07:43.147 WiFiDirectDevice criado
  status=Connected` → `11:07:43.166 endpoint 192.168.137.1 → 192.168.137.101`.
- WLAN desde 11:07:35 até 11:09:46: **1 associação (`20019` 11:07:43) e 0 `11004`**
  (mais de 2 min sem queda); forwarding ifIndex 15 `Enabled/Connected`;
  `/api/status` `running=true`, `ap_ifindex=15`, `clients_total=1`; `POCO-X7-Pro`
  online (`ultimo_visto=11:09:46`).
- `tools/test_device_ui.py` (`state/test_device_ui.txt`): **26/26 OK, `RESULT=OK`** —
  inclui “botão voltar tem texto Voltar com seta SVG”, “8 painéis da visão do aparelho
  vêm recolhidos no HTML”, “todos os painéis da visão do aparelho abrem recolhidos”
  (`colapsados=8 tabelas_visiveis=0`), “cabeçalho centralizado (sem o botão) e botão
  alinhado à esquerda” (`btn='Voltar' centro_titulo=650.0 centro_barra=650.0 dy=0.0`)
  e “expandir painel mostra a tabela” (`tabelas_visiveis=7`).
- `tools/test_device_ui_local.py` (`state/test_device_ui_local.txt`): **24/24 OK**.
- `tools/test_adblock_e2e.py` (`state/test_adblock_e2e_ui.txt`): **34/34 OK**;
  cleanup `14 dns, 7 adblock_hits, 6 events sinteticos removidos`.
- `state/verify_internet_pos_ui.txt` (11:09:47): **`RESULT=OK`** — celular online,
  lease DHCP 11:07:30, DNS 1644/1671 NOERROR, 3667 fluxos externos (33.297.822 B
  enviados / 872.112.817 B recebidos), validação Android `HTTP RESP 204`.
- `/api/adblock` após os testes: `enabled=true`, `revision=49`, `rules_block=430257`,
  `rules_allow=65`, `lists=4`, `hits_total=25` — todos os 25 hits reais do
  `POCO-X7-Pro` (`top_clients` só `192.168.137.101`). Screenshots de produção:
  `state/ui_home.png` e `state/ui_device_poco.png` (8 painéis recolhidos e botão
  “← Voltar”); cabeçalho offline validado localmente em
  `state/ui_devicebar_offline.png`.

## 12. Configuração persistente de SSID/senha (padrão internet-01/12345678)

### 12.1 O que mudou

- `ashconnect/config.py`: o padrão de fábrica (sem arquivo salvo) passou a ser SSID
  **`internet-01`** e senha **`12345678`** (de 1 a 8). O que estiver em
  `ash-connect.json` tem prioridade sobre o padrão; `Config.load(path)` lê só o
  arquivo indicado (ou `ash-connect.json` do projeto se nenhum for indicado) e
  `Config.save()` grava de forma atômica (`.tmp` + `os.replace`), preservando chaves
  extras e sem gravar `config_file` dentro do arquivo.
- Validação: `validate_ssid` (1–32 bytes UTF-8, sem caracteres de controle) e
  `validate_passphrase` (8–63 caracteres ASCII imprimíveis).
- **`ash-connect.json` criado com o cliente real salvo**: `"ssid": "ashewj"` e
  `"passphrase": "********"` (backup em `state/ash-connect.pre_config.json.bak`);
  é esse arquivo que o serviço lê ao subir (o `state/ap.log` mostra `ap_host start
  ssid=ashewj` e `passphrase aplicada (len=13)`).
- Painel (`web.py`): botão **“Configurar Wi-Fi”** no cabeçalho abre um modal com o que
  está **no ar agora** e os campos SSID/senha **salvos** (`#cfgssid`, `#cfgpass`,
  `#cfgfile`, `#cfgmsg`); “Salvar” valida e grava, “Cancelar”/Esc/backdrop fecham. O
  card SSID da home continua mostrando o SSID **ativo** até o serviço reiniciar.
- API: `GET /api/config` devolve `ssid`, `passphrase`, `config_file`, `config_name`,
  `defaults` (`internet-01`/`12345678`), `active` (`ssid`/`passphrase` no ar) e
  `restart_required`; `POST /api/config` (`{"ssid": "...", "passphrase": "..."}`)
  valida (400 com mensagem em português), grava em `ash-connect.json`, registra evento
  `config` em `events` **sem a senha** e devolve o mesmo formato + `ok: true`.
- CLI: `python -m ashconnect config` (mostra salvo + padrão),
  `config --ssid ... --password ...` (valida e salva) e `config --reset` (volta a
  `internet-01`/`12345678`); `start` valida SSID/senha (inclusive de arquivo/override)
  antes de subir. Alteração de SSID/senha salva passa a valer no ar ao reiniciar o
  serviço (o modal avisa “Para valer no ar, reinicie o serviço” quando salvo ≠ ativo).

### 12.2 Teste local/offline (`tools/test_wifi_config.py`)

Arquivo de configuração, banco SQLite e WebUI temporários (porta 8789) + Edge headless,
sem tocar em `ash-connect.json`, banco ou serviço de produção. Evidência em
`state/test_wifi_config_local.txt`: **30 testes, 30 OK, 0 falhas, `RESULT=OK`**:

- padrão sem arquivo `internet-01`/`12345678`; validação rejeita SSID vazio/longo/
  controle e senha curta/longa/acentuada, aceita `12345678` e `********`;
- CLI `config` salva `ashewj`/`********`, mostra, rejeita SSID inválido/vazio e
  senha curta sem alterar o arquivo, `--reset` restaura o padrão; `Config.load` lê o
  salvo; `Config.save` preserva chave extra e não deixa `.tmp`;
- API: `GET /api/config` (salvo = ativo, `restart_required=false`, defaults corretos);
  `POST` com `internet-01`/`12345678` grava no arquivo, mantém o ativo `ashewj` e
  devolve `restart_required=true`; `POST` de volta para `ashewj`/`********` zera;
  senha curta e SSID longo devolvem 400 sem alterar o arquivo; eventos `config` sem
  senha;
- browser: home continua com 7 cards + 1 painel e botão “Configurar Wi-Fi”; modal abre
  com `ashewj`/`********`, foco no SSID, senha curta barrada no formulário sem
  gravar, salvar `internet-01`/`12345678` grava o arquivo e avisa que só vale após
  reiniciar (card SSID segue `ashewj`), Esc fecha, reload mostra o salvo com aviso de
  reinício, salvar `ashewj`/`********` (igual ao ativo) confirma “já está valendo
  no ar”, Cancelar fecha, `errors=[]`. Screenshot: `state/ui_config_modal.png`.

Regressão local: `tools/test_device_ui_local.py` **24/24 OK** (`state/test_device_ui_local.txt`).

### 12.3 Deploy e produção (16/12/2026)

Sequência de restart (o AP agora sobe lendo `ash-connect.json`):

- 11:25:07 `stop` → 11:25:11 start (PID 20196, API 11:25:18): `ap.log` `ap_host start
  ssid=ashewj` / `passphrase aplicada (len=13)` / `READY ifindex=15`; o celular
  reconectou às 11:25:33 (`20019`) e o `FromIdAsync` falhou (`0x800705B4`/`_E_FAIL`
  em 11:26:03–05, `11004` às 11:26:03) — mesmo comportamento pós-restart já conhecido;
  log em `state/wfd_fail_config_1125.log`.
- 11:26:33 `stop` → 11:26:36 start (PID 19860): o celular tentou conectar 0,1 s após o
  listener (`11:26:36.955`, `11005`/`11004`) e o `FromIdAsync` falhou de novo em
  11:27:07–08 (log em `state/wfd_fail_config_1126.log`).
- 11:28:23 `stop` (espera de 15 s) → 11:28:26 start (**PID 19544**, API 11:28:33):
  `state/wfd.log` `11:28:26.699 listener ativo` → `11:28:28.849 ConnectionRequested
  12:34:23:C5:5A:3B` → `11:28:28.877 WiFiDirectDevice criado status=Connected` →
  `11:28:28.885 endpoint 192.168.137.1 → 192.168.137.101`; WLAN: 1 associação (`20019`
  11:28:28) e **0 eventos `11004` desde 11:28:15** (até 11:31:30+); forwarding ifIndex
  15 `Enabled/Connected`; `/api/status` `running=true`, `ssid=ashewj`,
  `passphrase=********`, `ap_ifindex=15`, `clients_total=1`.
- `GET /api/config` em produção: `{"ssid": "ashewj", "passphrase": "********",
  "config_file": "C:\\dev\\internet\\ash-connect\\ash-connect.json",
  "config_name": "ash-connect.json", "defaults": {"ssid": "internet-01",
  "passphrase": "12345678"}, "active": {"ssid": "ashewj", "passphrase":
  "********"}, "restart_required": false}`.
- `tools/test_wifi_config_prod.py` (`state/test_wifi_config_prod.txt`, somente
  leitura, nenhum POST): **11/11 OK, `RESULT=OK`** — salvo/ativo `ashewj`/
  `********`, `restart_required=false`, padrão `internet-01`/`12345678`,
  `ash-connect.json` no disco com os valores, modal do browser abre com os dois
  campos salvos e sem aviso de reinício; screenshot `state/ui_config_prod.png`.
- `state/verify_internet_pos_config.txt` (11:29:56): **`RESULT=OK`** — celular
  online, DNS 1725/1775 NOERROR, 4259 fluxos externos (41.180.102 B enviados /
  1.111.280.746 B recebidos), validação Android `HTTP RESP 204`.
- `tools/test_device_ui.py` (`state/test_device_ui.txt`): **26/26 OK**
  (`colapsados=8 tabelas_visiveis=0`, `centro_titulo=650.0 centro_barra=650.0
  dy=0.0`); `tools/test_adblock_e2e.py` (`state/test_adblock_e2e_ui.txt`): **34/34
  OK**, cleanup `14 dns, 7 adblock_hits, 6 events sinteticos removidos`.
- `/api/adblock` após os testes: `enabled=true`, `revision=55`,
  `rules_block=430257`, `rules_allow=65`, `lists=4`, **`hits_total=46`** — todos reais
  do `POCO-X7-Pro` (`top_clients` só `192.168.137.101`/`12:34:23:C5:5A:3B`, último
  hit `s.youtube.com`); `/api/clients` só com o `POCO-X7-Pro`. Screenshots de
  produção atualizados: `state/ui_home.png` (com o botão “Configurar Wi-Fi”),
  `state/ui_device_poco.png` e `state/ui_config_prod.png`.

## 13. Botão "Reiniciar" ao lado de "Configurar Wi-Fi"

### 13.1 O que mudou

- Painel (`web.py`): botão **“Reiniciar”** (`#restartbtn`, mesmo estilo compacto do
  “Configurar Wi-Fi”, logo à direita de `#cfgbtn` no cabeçalho; hover laranja) e modal
  de confirmação (`#rstmodal`: título, aviso de indisponibilidade de ~20 a 40 s,
  botões “Reiniciar agora”/“Cancelar”, mensagem de erro e indicador de espera). O
  layout da home continua com os mesmos 7 cards + 1 painel e os 8 painéis recolhidos
  na visão do aparelho.
- JS (`openRst`/`closeRst`/`goRst`): confirmar chama `POST /api/restart`, guarda o
  `started_at` de `/api/status` antes do clique, faz poll a cada 1,5 s até o serviço
  voltar com `running=true` e `started_at` diferente (ou `sawDown` quando o `started_at`
  anterior é nulo), recarrega a página 600 ms depois e, durante a espera
  (`rstBusy()`), bloqueia Cancelar/backdrop/Esc e um segundo envio; desiste com
  mensagem de erro após 120 s. Esc fecha o modal quando não está reiniciando.
- API: `POST /api/restart` (em `web.py`) chama
  `restart.request_restart(cfg, wait_pid=os.getpid(), delay=12)` e devolve **200**
  `{"ok": true, "restarting": true, "helper_pid": ..., "delay": 12,
  "message": "reiniciando o serviço; o painel volta em ~20 a 40 s"}`; registra o evento
  `service` “restart solicitado pelo painel” (sem segredos). Um pedido concorrente
  (< 180 s) recebe **409** `{"error": "já existe um reinício em andamento; aguarde o
  painel voltar"}`; falha inesperada devolve **500** com mensagem em português.
- Helper (`restart.py`): `spawn_restart` roda `python -m ashconnect restart
  --wait-pid <PID> --delay 12` desanexado (`DETACHED_PROCESS |
  CREATE_NEW_PROCESS_GROUP`), herdando a elevação do serviço; a saída vai para
  `state/restart_helper.out` (nunca `state/service.out`, que o launcher em segundo
  plano mantém aberto com exclusividade → `PermissionError [Errno 13]`; se a abertura
  falhar, cai para `DEVNULL`). `log_restart` grava a trilha em `state/restart.log`;
  `request_restart` cria `state/restart.pending` e recusa duplicados por 180 s
  (marcador velho é descartado).
- CLI (`cli.py`): `cmd_restart` pede a parada do PID antigo pelo arquivo
  `state/service.stop`, espera `--stop-timeout` (padrão 15 s) e força com `taskkill`
  se preciso; limpa `restart.pending`, `service.stop` e `service.pid`; aguarda
  `--delay` (padrão 12 s); exige Administrador (mensagem clara, código 2) e sobe de
  novo com `cmd_start` usando o mesmo `--config`. `stop` ganhou `--timeout`, e
  `Service.start` também remove `restart.pending`/marcadores ao subir.
- Parada limpa do AP: `ap_host.ps1` chama `WfdKeeper.Shutdown()` (fecha dispositivos e
  listener na thread STA e encerra a bomba de mensagens) antes de `publisher.Stop()`,
  para o reinício não interromper o `WiFiDirectDevice` no meio do `FromIdAsync`.

### 13.2 Teste offline (`tools/test_restart_button.py`)

Banco/estado/WebUI temporários (porta 8790) + Edge headless, sem tocar em produção.
Evidência em `state/test_restart_button.txt`: **17 testes, 17 OK, 0 falhas,
`RESULT=OK`**:

- HTML: botão Reiniciar entre “Configurar Wi-Fi” e o pill do cabeçalho
  (`cfgbtn -> restartbtn -> pill`), estrutura preservada (9 chevrons, 8 painéis
  recolhidos, 7 cards na home);
- parada coordenada (`service.stop` faz o serviço sair e limpar o PID) e parada
  forçada (`taskkill`) quando não sai no prazo; `spawn_restart` usa
  `restart_helper.out` e monta o comando;
- `request_restart` dispara o helper, cria o marcador e recusa duplicado (stale
  expira); `cmd_restart` encerra o PID antigo, limpa marcadores e sobe com o mesmo
  `--config` (rc=0, `started=1`); sem administrador retorna 2;
- `POST /api/restart` responde 200 com helper/delay e registra evento; pedido em curso
  devolve 409 em português;
- browser: home com 7 cards, 1 painel e botão Reiniciar à direita de Configurar Wi-Fi
  na mesma linha (`dy=0.0`, `gap=14.0`); modal abre com aviso; Cancelar fecha sem
  chamar `/api/restart`; Esc fecha sem reiniciar; confirmar chama o endpoint, espera o
  serviço novo e recarrega a página; após recarregar, 7 cards/1 painel e SSID ativo
  `ashewj`; console sem erros. Screenshot: `state/ui_restart_modal.png`.

### 13.3 Teste E2E em produção (`tools/test_restart_prod.py`)

Evidência em `state/test_restart_prod.txt`: **7 testes, 7 OK, 0 falhas, `RESULT=OK`**
(16/12/2026, painel real em `http://192.168.137.1:8777`):

- antes: serviço no ar com `ashewj`/`********`, PID 14592, `started_at`
  1797432147.2255712; painel real com 7 cards, 1 painel, “Configurar Wi-Fi” e
  “Reiniciar” ao lado; confirmação abre com aviso e “Reiniciar agora”;
- o clique real chamou `/api/restart`, a página recarregou sozinha **45,9 s** depois,
  com novo PID **10048** e novo `started_at` 1797432331.6798768;
- `state/restart.log` registrou helper, parada do PID antigo, espera de 12 s e subida
  do novo serviço;
- `GET /api/config` após o ciclo: salvo = ativo `ashewj`/`********`,
  `restart_required=false`, padrão `internet-01`/`12345678`.
- Screenshots: `state/ui_restart_prod_modal.png` (modal em produção) e
  `state/ui_restart_prod_after.png` (painel após a volta).

Validação pós-reinício já registrada em §12.3: `state/verify_internet_pos_restartbtn.txt`
(`RESULT=OK`), `state/test_device_ui.txt` (26/26), `state/test_wifi_config_prod.txt`
(11/11) e screenshots `state/ui_home.png`/`state/ui_config_prod.png`.

### 13.4 Estabilização do keeper Wi-Fi Direct (WfdKeeper) no reinício

O E2E do reinício (12:22, já com o keeper novo) terminou **7/7 OK**
(`state/test_restart_prod.txt`): PID 11064 → 4640, reload em 45,0 s, config
`ashewj`/`********` preservada. O `state/wfd.log` mostra a parada limpa e a
subida do keeper: `12:22:40 keeper encerrado` / `listener encerrado` →
`12:22:56 listener ativo` (o `ap_host.ps1` chama `WfdKeeper.Shutdown()` antes de
`publisher.Stop()`, fechando devices/listener na thread STA).

O `WfdKeeper.cs` passou a rodar o listener numa thread STA própria com
`WindowsFormsSynchronizationContext` + `Application.Run` (bombeando mensagens),
guardando os delegates em campos estáticos, roteando `ConnectionRequested` para
a thread STA, tentando `FromIdAsync` até 4 vezes com 400 ms e descartando/fechando
(`Close()` via reflection) o device que nascer desconectado ou sair de `Connected`.
DLL compilada (`csc exit=0`) e validada por probe isolado (`listener ativo` →
`Shutdown` → `listener encerrado`, exit 0).

Pendente de validação com cliente real: o `POCO-X7-Pro` está offline desde
`last_seen` 12:03:45 (sem eventos WLAN 20019/11005/20020 desde então) — nenhuma
associação ocorreu após o deploy do keeper novo (12:16, 12:18, 12:20 e 12:22).
Assim que o celular voltar a associar, confirmar em `state/wfd.log`
`ConnectionRequested` → `WiFiDirectDevice criado ... status=Connected` →
endpoint `192.168.137.1 → 192.168.137.101` e ≥4 min sem `11004`/`Disconnected`.

## 14. O que não pôde ser testado aqui

- **Associação de um cliente Wi-Fi físico**: validada nesta máquina com o celular
  `POCO-X7-Pro` (seção 0) usando a Ethernet como uplink. A limitação restante é de
  topologia: sem uplink em outra interface (ex.: só Wi-Fi), o AP e o cliente competem
  pelo mesmo rádio.
- **`Connectifyd.exe`**: não abriu no provider Ghidra desta instalação; não há conclusões
  sobre ele em `analise-connectify.md`.
- **DoT (TCP 853)**: o firewall libera a porta para o gateway, mas não há proxy DoT; o
  aparelho recebe RST e usa fallback de DNS/DoH. Não impede a internet (validado na
  seção 0).
- **Adblock para apps com DNS próprio/DoH ou IP literal**: o bloqueio DNS-level cobre
  as consultas que passam pelo gateway; tráfego que ignora o DNS do gateway (DoH em
  443, IP direto) não é inspecionado por lista de domínios. Regras cosméticas e por
  caminho/URL de EasyList/AdGuard são ignoradas no parsing e contabilizadas em
  `skipped` (ver seção 9.1).

## 15. Seleção de banda, DHCP/ICS, DNS e estabilidade (16/12/2026)

### 15.1 Seleção de banda 2,4/5 GHz

- `ashconnect/band.py` normaliza `band_mode` (`speed`/`range` e aliases) e aplica o
  perfil do driver Wi-Fi Realtek RTL8852BE antes de subir o AP:
  - `range` (2,4 GHz): `WifiProtocol_5g="0"`, `PreferBand="1"`,
    `WdiGOon5GHzBandSupported="0"`, `BW40MHzFor2G="0"` (20 MHz);
  - `speed` (5 GHz, padrão): `WifiProtocol_5g="58"`, `PreferBand="2"`,
    `WdiGOon5GHzBandSupported="1"`, `BW40MHzFor2G="1"`.
- `apply_band` usa `Set-NetAdapterAdvancedProperty -NoRestart`, grava REG_SZ via
  `New-ItemProperty -Type String` e só reinicia o adaptador quando algum valor muda;
  aguarda o adaptador voltar a `Up`/`Disconnected` + 2,5 s (timeout 90 s) e registra
  `waited_ms`/`adapter_status`. O canal/frequência reais são lidos por `wlanapi`
  (`channel_info`), expostos em `GET /api/status` (`band`, `channel`,
  `frequency_mhz`).
- Interface: modal "Configurar Wi-Fi" (`#cfgwifiband`), CLI `config --band
  speed|range`/`start --band ...`, env `ASHCONNECT_BAND` e `POST /api/config`
  (`band_mode`); a faixa salva só vale após reiniciar (`restart_required`).
- Testes offline: `tools/test_band.py` **21/21 OK** (`state/test_band.txt`).
- Evidência em produção (`POST /api/config` + `POST /api/restart`):
  - `speed -> range`: voltou em **39,4 s**, `band_mode=range`, `band=2.4 GHz`,
    canal **11**, **2462 MHz**; celular reconectou (`FromIdAsync` 31 ms) e DNS do
    `.101` fluiu (`state/test_band_prod_range.txt`);
  - `range -> speed`: voltou em **38,8 s**, `band_mode=speed`, `band=5 GHz`, canal
    **36**, **5180 MHz**; celular reconectou (`FromIdAsync` 28 ms) e DNS fluiu
    (`state/test_band_prod_speed.txt`).

### 15.2 Causa raiz das quedas a cada ~30 s: DHCP próprio x ICS/SharedAccess

- O Windows mantém o serviço `SharedAccess`/ICS ativo na rede do AP, com DHCP próprio
  em `192.168.137.1:67` (responde OFFER/ACK em ~4 ms, router `.1`, lease 86400, mas
  **sem opção DNS**).
- O `DhcpServer` capturava `ifIdx 15 inbound udp 68->67` via WinDivert e **não
  reinjetava** o pacote no stack: o ICS nunca via DISCOVER/REQUEST, e o
  `WiFiDirectDevice.FromIdAsync` ficava esperando DHCP até estourar **30 s**
  (`0x800705B4`), derrubando a associação (`11004`) e repetindo o ciclo.
- Correção em `ashconnect/dhcp.py`: o ash-connect responde pelo próprio servidor
  (com `DNS=192.168.137.1`) e, após 2 ms, reinjeta o pacote original no stack via
  `self._rx.send(pkt, recalculate_checksum=True)` em `finally`; o fallback de REQUEST
  ignora `ciaddr == "0.0.0.0"`. Uma segunda alça WinDivert (`_guard`, filtro
  `ifIdx == 15 and outbound and SrcPort == 67 and DstPort == 68`) descarta respostas
  do ICS sem a opção DNS igual ao gateway (log `DHCP: resposta do ICS sem DNS
  descartada`), garantindo que o celular receba DNS = `192.168.137.1`.
- Evidências:
  - sem DHCP próprio (`state/test_nodhcp_evidence.txt`): ICS respondeu OFFER/ACK sem
    DNS; `FromIdAsync` completou em 29 ms, mas sem DNS do ash-connect;
  - com reinjeção/guarda: `tools/test_dhcp.py` (elevado) confirmou OFFER/ACK com
    `dns=192.168.137.1` (`state/test_dhcp_reinject.out`); em produção o DHCP ACK
    do `POCO-X7-Pro` saiu com `.101`, a resposta do ICS sem DNS foi descartada e o
    `FromIdAsync` completou em 28–85 ms, sem `11004` enquanto o serviço ficou no ar.

### 15.3 DNS do celular e adblock após a guarda

- O ICS/SharedAccess também ocupa UDP 53 no gateway; as consultas do host para
  `192.168.137.1:53` não chegavam ao socket do `DnsProxy` (timeout local). Além
  disso, o celular consultou `_dns.resolver.arpa SVCB` (DDR/RFC 9462) e recebia do
  upstream a indicação de DoT/DoH, podendo trocar para DNS criptografado.
- Correções:
  - `nat.py`: consultas UDP 53 de clientes do AP para o gateway são respondidas em
    memória por `DnsProxy.handle_wire()` e injetadas de volta via WinDivert
    (`_handle_gateway_dns`, pacote OUTBOUND no `ap_ifindex`), sem depender do
    socket/ICS;
  - `dnsproxy.py`: interceptador WinDivert local (`outbound and udp and
    udp.DstPort == 53 and ip.DstAddr == 192.168.137.1`) responde as consultas do
    próprio host; e `_dns.resolver.arpa` devolve `NOERROR` sem respostas (NODATA),
    registrando `NODATA` no SQLite e log `DDR desabilitado`.
- Resultado em produção (15:18–15:25, celular real associado): **159 consultas DNS**
  do `192.168.137.101` registradas no SQLite, incluindo blocos `ADBLOCK BLOCK` e
  **7 hits de adblock** do celular (`s2s.adjust.com`, `app-measurement.com`,
  `engagements.appsflyer.com`, `tps.doubleverify.com` A/HTTPS), `_dns.resolver.arpa
  SVCB -> NODATA` após cada reconexão, e resolução local `example.com` OK /
  `doubleclick.net -> 0.0.0.0`.

### 15.4 Validações finais em produção

- `tools/test_restart_prod.py`: **7/7 OK** (`state/test_restart_prod.txt`; página
  recarregou em **50,2 s**; PID **15492 → 21492**; config
  `ashewj`/`********`/`speed` preservada; celular reconectou em 11 s com
  `FromIdAsync` 34 ms e DNS do `.101` voltou a fluir).
- `tools/test_adblock_e2e.py`: **34/34 OK** (`state/test_adblock_e2e_final.txt`),
  incluindo A/AAAA/MX, TCP, subdomínio, exceção allow, toggle e limpeza dos dados
  sintéticos.
- `tools/verify_internet.py 12:34:23:C5:5A:3B 192.168.137.101`: **RESULT=OK**
  (`state/verify_internet_final.txt`).
- `tools/test_device_ui.py`: **26/26 OK** (home com 7 cards + 1 painel; visão do
  aparelho com 5 cards + 8 painéis recolhidos; API filtrada com DNS/fluxos/hits reais
  do celular).
- `tools/test_wifi_config_prod.py`: **13/13 OK** (somente leitura).
- Estabilidade final (`state/test_stability_final.txt`): após o restart de 15:23:02
  (serviço novo 15:23:26, celular associado 15:23:38), verificação às 15:29:53 —
  **375,4 s** desde a associação, **0** eventos `11004` após 15:23:03, **99**
  consultas DNS do `.101` e **7** hits de adblock do celular desde 15:23:38
  (última consulta 15:29:51 `api.whatsapp.net`); `GET /api/status` em `speed`,
  5 GHz, canal 36, 5180 MHz, `clients=1`. O WfdHost substitui o antigo WfdKeeper
  (`WfdHost.exe` roda publisher, listener e `FromIdAsync` na thread STA principal).
