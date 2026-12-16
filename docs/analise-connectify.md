# Análise reversa do Connectify (REA + Ghidra)

Objetivo: entender **como o Connectify publica o hotspot e mantém o histórico** para
reimplementar o comportamento no ash-connect, sem suposições — só artefatos e testes.

- Instalação analisada: `C:\Program Files (x86)\Connectify` (versão **27.1.0.40359**)
- Ferramentas: REA (providers `ghidra`, `hopper`, `ida`, `kuna`) + Ghidra 12.1.4 + JDK 21
- O Connectify **não** é usado em runtime: o serviço foi desativado e os adaptadores WFD
  ficaram *Disconnected*. Toda a execução é do ash-connect.

## Artefatos e hashes

| Arquivo | Tamanho | Versão | SHA-256 |
|---|---:|---|---|
| `ConnectifyService.exe` | 299.360 | 27.1.0.40359 | `7104EA79AD2EE187A897D6B281BA59C40282E9D58BEF84ECA705E5C7FADD690A` |
| `OneAPNative.dll` | 745.312 | 27.1.0.40359 | `4DE9B6D27FB9CD0813FE3CB5F199ED080514DD9AC243EB57C8AE3E865EA7144B` |
| `LibHotspot.dll` | 2.255.712 | 27.1.0.40359 | `7D80BC6C7D3EDD4B58238D05F397615131E2779A6A07B6BAE029B744A0CAF0A1` |
| `ConnectifyNetServices.exe` | 400.736 | — | `88CD44603BACB9B907DF89B1ACDC2B93E2BA68338BB8B3834B0D176BCCCB1715` |
| `cnnctfy4.sys` | 50.528 | 3.2.26.1 | `259B80D42577BC5D3BC08E5A0169FC91B8D6483E0DF597A9C208C9CD5ACB527F` |

`cnnctfy4.sys` está em `C:\Windows\System32\drivers\`; o `VersionInfo` traz
`FileDescription = Connectify LightWeight Filter` — é o filtro NDIS (LWF) que o produto
instala. `Connectifyd.exe` (2.663.264 bytes) não abriu no provider Ghidra desta máquina,
então não há conclusões sobre ele.

## 1. Publicação do AP — `OneAPNative.dll`

A DLL é um wrapper nativo sobre o WinRT. As strings de erro do próprio binário mostram a
sequência de chamadas usada (offsets no arquivo):

```
0x90850  Set is autonomous group owner for WiFiDirectAdvertisement failed
0x909f0  Set is enabled for WiFiDirectLegacySettings failed
0x90a28  Failed to create HSTRING representation for SSID
0x90a60  Set SSID for WiFiDirectLegacySettings failed
0x90a90  Get SSID for WiFiDirectLegacySettings failed
0x90ac0  Get Passphrase for WiFiDirectLegacySettings failed
0x90af8  Failed to create HSTRING representation for Passphrase
0x90b30  Set Passphrase for WiFiDirectLegacySettings failed
```

Os nomes de tipos WinRT também estão presentes (`WiFiDirectAdvertisementPublisher`
aparece 26×, `LegacySettings` 5×), além de restos da API antiga de hosted network
(`IWlanHostedNetworkPrompt`, `WlanHostedNetworkException`).

**Conclusão usada no ash-connect:** o AP é um `WiFiDirectAdvertisementPublisher` com
`IsAutonomousGroupOwnerEnabled = true` e `LegacySettings` habilitado com SSID/senha. É
exatamente o que `ashconnect/ap.py` + `ap_host.ps1` fazem; o resultado observado é o
`Microsoft Wi-Fi Direct Virtual Adapter` no ar com ifIndex 15 e o gateway
`192.168.137.1/24`.

## 2. Engine do hotspot — `LibHotspot.dll`

Os caminhos de compilação embutidos (`d:\src\jenkins\connectify_hotspot\...`) revelam os
módulos internos da engine:

```
winpknative3\nat.cpp              winpknative3\natcalls.cpp
winpknative3\natcontrol.cpp       winpknative3\natstats.cpp
winpknative3\dhcpcontrol.cpp      winpknative3\filter.cpp
winpknative3\firewall.cpp         winpknative3\icmp.cpp
winpknative3\gamingmode.cpp       winpknative3\stealthmode.cpp
winpknative3\rearphandler.cpp     winpknative3\bridge6glue.cpp
winpknative3\packetdump.cpp       winpknative3\packethelpers.cpp
winpknative3\networkinterface.cpp winpknative3\server.cpp
```

e a string `natstats.sqlite` (offset `0x1b8db8`) — o arquivo onde o produto guarda as
estatísticas de NAT que alimentam o histórico/uso por cliente.

**Conclusão:** o Connectify não delega o NAT ao Windows; ele tem engine, controle de NAT,
ICMP, ARP e coleta de estatísticas próprios, com um driver LWF (`cnnctfy4.sys`) como parte
do caminho de pacotes. O ash-connect replica o mesmo desenho **sem driver**, usando
WinDivert em espaço de usuário, porque nesta máquina o NAT nativo não está disponível
(ver §4).

## 3. DHCP e DNS — `ConnectifyNetServices.exe`

O binário implementa servidor DHCP e forwarder DNS próprios, com mensagens de log/UI que
descrevem o modelo de dados:

```
Active Leases / Free Dynamic Leases / Free Static Leases
DHCP Range | Available Leases | Free Leases
"activeLeases":[ ... "freeDynamicLeases": [ {"rangeStart":"%s","rangeEnd":"%s",...} ]
No free leases for DHCPDISCOVER for %s (%s) from interface %s
No Matching DHCP Range for DHCPDISCOVER for %s (%s) from RelayAgent %s
Static DHCP Host %s (%s) has No IP, DHCPDISCOVER ignored
DNS Query Format Error (malformed question) / DNS Class %u not supported
Error forwarding UDP DNS Message to Forwarding Server %s
Error Forwarding UDP DNS Message to Conditional Forwarder %s
Ignored DNS reply from %s:%u for %s (%s)
```

**Conclusão:** o Connectify entrega DHCP e DNS pelo seu próprio processo, com ranges
dinâmicos/estáticos, relay agent e forwarders condicionais — não usa o DHCP do ICS. O
ash-connect segue o mesmo princípio (`dhcp.py` próprio na interface do AP, `dnsproxy.py`
com upstream e log), mas grava cada consulta no SQLite com respostas e latência.

## 4. Restrições do ambiente (por que NAT próprio)

- `HKLM\SOFTWARE\Policies\Microsoft\Windows\Network Connections\NC_ShowSharedAccessUI = 0`
  — a UI/API de compartilhamento de conexão fica bloqueada por política.
- Serviço `winnat` existe mas está **Stopped/Manual**; uma tentativa de uso falhou com
  "Falha de carregamento de provedor". `SharedAccess` está Running, porém sem o `winnat`
  o NAT do ICS não opera.
- Resultado: o ash-connect faz o NAT inteiro em espaço de usuário (WinDivert), o que
  também deixa o caminho auditável e o histórico por fluxo trivial de instrumentar.

## 5. O que foi replicado (e o que é novo)

| Capacidade | Connectify | ash-connect |
|---|---|---|
| AP com SSID/senha | `OneAPNative.dll` (WFD + LegacySettings) | `ap.py` (mesma API) |
| IP/gateway do AP | `192.168.137.1/24` (padrão ICS) | idem, aplicado por `ap_host.ps1` |
| DHCP | `ConnectifyNetServices.exe` | `dhcp.py` (RX WinDivert na iface do AP, TX por socket UDP) |
| DNS | forwarder do `NetServices` | `dnsproxy.py` + log SQLite |
| NAT | engine própria + `cnnctfy4.sys` | `nat.py` (WinDivert), sem driver |
| Histórico | `natstats.sqlite` | `ashconnect.db`: `clients`, `dns`, `flows`, `http`, `events` |
| Domínio acessado | (não exposto na UI desta versão) | SNI (TLS) e `Host` (HTTP/1.x), além do mapa DNS→IP |
| Adblock | lista `adhosts.txt` + API `IsAdBlocking`/`SetAdBlocking`/`ClearBlockList` | bloqueio DNS-level no `dnsproxy.py` + listas/regras/hits no SQLite |

Evidências de execução e pacotes reais: [testes.md](testes.md).

## 6. Adblocker — `adhosts.txt` e API de bloqueio

A análise dos artefatos da instalação 27.1 mostra que o adblocker do Connectify é
**DNS-level**: ele mantém uma lista de domínios de anúncios/rastreadores e a aplica a
todos os dispositivos do hotspot antes de a consulta chegar ao upstream.

- **Lista empacotada/cacheada**: `adhosts.txt` em
  `%LOCALAPPDATA%\Temp\Connectify\deddcc0ff57070b4561d43f8fe42dcef\` — 6.405.560 bytes,
  185.815 linhas (`\n`), 185.812 domínios únicos, SHA-256
  `fdffa107bcbaa606da03dca8b3d93d7e1ad2aa445cb6dd614e341d5cd2e1044b`.
  Formato `dominio=0.0.0.0` (estilo hosts, com aliases locais `ip6-*=::1`/`ff00::0` e
  algumas linhas inválidas); primeiras entradas regulares incluem
  `eu1.clevertap-prod.com=0.0.0.0`.
- **Binários**: `Connectifyd.exe` contém `adBlock`, `adblockTrackerBlocks`,
  `IsAdBlocking`, `SetAdBlocking` e `ClearBlockList` (2×); `Connectify.exe` contém
  `adblockTrackerBlocks` (2×), `IsAdBlocking` e `SetAdBlocking`; `connectify_cli.exe`
  expõe `IsAdBlocking`/`SetAdBlocking`. A UI usa os nomes `adBlocking` e
  `adblockTrackerBlocks` para o estado e a lista de rastreadores.
- **Fontes públicas conhecidas**: além da lista do próprio Connectify, o ash-connect
  aceita listas padrão de bloqueio de anúncios/rastreadores — StevenBlack/hosts,
  AdGuard DNS filter (formato Adblock Plus/AdGuard) e EasyList (formato Adblock Plus).

**Reimplementação no ash-connect (sem usar o Connectify):**

- `ashconnect/adblock.py` normaliza/valida domínios, detecta formato
  (`connectify`, `hosts`, `adblock`/`easylist`/`adguard`, `domains`) e faz o parse das
  regras. Em listas ABP/AdGuard: `||dominio^` bloqueia, `@@||dominio^` libera (exceção
  prevalece sobre bloqueio), `$badfilter` cancela a regra correspondente;
  modificadores que dependem de URL/cliente/tipo (`$domain=`, `$client=`, cosméticos
  `##`/`#@#`, caminhos, wildcards, regex) são ignorados e contados em `skipped`.
  Aliases locais (`localhost`, `ip6-*`) e IPs que não sejam sinkhole são ignorados.
- **Mesmo SQLite** (`state/ashconnect.db`): tabelas `adblock_lists`, `adblock_rules`,
  `adblock_rule_sources` (N:N domínio↔lista), `adblock_hits` (cliente/IP/MAC, domínio,
  tipo, regra, timestamp) e `adblock_meta` (`enabled`, `revision`). O histórico de DNS
  registra `rcode = BLOCKED` com a resposta sinkhole (`["0.0.0.0"]` ou `["::"]`).
- **Bloqueio no `dnsproxy.py`**, antes do upstream: para domínio bloqueado, `A` →
  `0.0.0.0`, `AAAA` → `::`, demais tipos → `NOERROR` sem resposta (NODATA); grava
  `dns`, `adblock_hits`, incrementa contadores e loga
  `ADBLOCK BLOCK <ip> <qname> <qtype> rule=<domínio>`. Exceções (`allow`) e toggle
  desligado deixam a consulta seguir para o upstream. O matching é por sufixo de
  rótulo (a regra mais específica decide, e `allow` vence `block` equivalente).
- **Listas fornecidas em `lists/`** (usadas no seed e em `adblock update --offline`):
  `adhosts.txt` (185.796 bloqueios, 16 ignoradas: 7 aliases + 9 inválidas),
  `stevenblack-hosts.txt` (90.753 bloqueios, 12 ignoradas),
  `adguard-dns.txt` (205.672 bloqueios, 11 exceções, 794 ignoradas) e
  `easylist.txt` (50.711 bloqueios, 54 exceções, 15.680 ignoradas). Total: 430.257
  domínios de bloqueio e 65 exceções, importados em ~5,5 s.
  `adblock update` (sem `--offline`) baixa as versões atuais das fontes públicas.
- **Operação**: CLI `python -m ashconnect adblock ...`, API/painel
  (`/api/adblock`, `/api/adblock/lists`, `/api/adblock/rules`, `/api/adblock/hits`,
  `/api/adblock/lookup`, POST `toggle`/`on`/`off`/`add`/`remove`/`lists/remove`) com
  o card “Anúncios bloqueados (24h)”, top domínios/clientes, bloqueios recentes,
  tabela de listas e verificação de domínio/regra manual.

Os testes unitários e E2E desta implementação (sinkhole A/AAAA/NODATA, subdomínio,
exceção allow, toggle, API, CLI, logs e `verify_internet.py`) estão em
[testes.md §9](testes.md).
