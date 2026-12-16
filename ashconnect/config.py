"""ash-connect — hotspot Wi-Fi com histórico de acesso por dispositivo.

Configuração central. Valores podem ser sobrescritos por ash-connect.json
no diretório do projeto ou por variáveis de ambiente ASHCONNECT_*.
"""
from __future__ import annotations

import json
import os
import pathlib
from dataclasses import dataclass, asdict, field

from .band import BAND_OPTIONS, DEFAULT_BAND_MODE, validate_band_mode

PROJECT_DIR = pathlib.Path(__file__).resolve().parent.parent
STATE_DIR = PROJECT_DIR / "state"
STATE_DIR.mkdir(exist_ok=True)
CONFIG_FILE = PROJECT_DIR / "ash-connect.json"

# Padrão de fábrica: SSID "internet-01" e senha "12345678" (1 a 8).
# O que fica salvo em ash-connect.json (editável pelo painel/CLI) tem prioridade.
DEFAULT_SSID = "internet-01"
DEFAULT_PASSPHRASE = "12345678"
DEFAULT_BAND = DEFAULT_BAND_MODE


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "on", "yes", "sim")


def validate_ssid(value) -> str:
    """Valida o nome da rede (1..32 bytes UTF-8, sem caracteres de controle)."""
    if not isinstance(value, str):
        raise ValueError("SSID inválido")
    ssid = value.strip()
    if not ssid:
        raise ValueError("informe o nome da rede (SSID)")
    if len(ssid.encode("utf-8")) > 32:
        raise ValueError("SSID muito longo (máximo 32 bytes)")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in ssid):
        raise ValueError("SSID não pode conter caracteres de controle")
    return ssid


def validate_passphrase(value) -> str:
    """Valida a senha WPA2-PSK (8..63 caracteres ASCII imprimíveis)."""
    if not isinstance(value, str) or value == "":
        raise ValueError("informe a senha do Wi-Fi")
    if len(value) < 8 or len(value) > 63:
        raise ValueError("a senha do Wi-Fi deve ter entre 8 e 63 caracteres")
    if any(ord(ch) < 32 or ord(ch) > 126 for ch in value):
        raise ValueError("a senha do Wi-Fi deve usar apenas caracteres ASCII imprimíveis")
    return value


DEFAULTS = {
    "ssid": DEFAULT_SSID,
    "passphrase": DEFAULT_PASSPHRASE,
    # faixa de operação do AP: "range" = 2,4 GHz (paredes/alcance), "speed" = 5 GHz (velocidade)
    "band_mode": DEFAULT_BAND,
    # faixa padrão do ICS/Connectify: 192.168.137.0/24
    "subnet": "192.168.137.0",
    "prefix": 24,
    "gateway": "192.168.137.1",
    "pool_start": "192.168.137.100",
    "pool_end": "192.168.137.199",
    "lease_seconds": 86400,
    "domain": "local",
    # nomes/descrições (substring) para localizar os adaptadores
    "ap_adapter_match": "Wi-Fi Direct Virtual Adapter",
    "uplink_adapter_match": "Realtek PCIe GbE",
    # DNS de upstream vazio = autodetectar pelos adaptadores
    "upstream_dns": [],
    "web_port": 8777,
    "db_path": str(STATE_DIR / "ashconnect.db"),
    "log_path": str(STATE_DIR / "ashconnect.log"),
    "ap_timeout": 25,
    # Adblock DNS-level: ligado por padrão; na primeira execução importa as
    # listas locais de lists/ se o banco ainda não tiver nenhuma lista.
    "adblock_enabled": True,
    "adblock_seed": True,
}


@dataclass
class Config:
    ssid: str = DEFAULTS["ssid"]
    passphrase: str = DEFAULTS["passphrase"]
    band_mode: str = DEFAULTS["band_mode"]
    subnet: str = DEFAULTS["subnet"]
    prefix: int = DEFAULTS["prefix"]
    gateway: str = DEFAULTS["gateway"]
    pool_start: str = DEFAULTS["pool_start"]
    pool_end: str = DEFAULTS["pool_end"]
    lease_seconds: int = DEFAULTS["lease_seconds"]
    domain: str = DEFAULTS["domain"]
    ap_adapter_match: str = DEFAULTS["ap_adapter_match"]
    uplink_adapter_match: str = DEFAULTS["uplink_adapter_match"]
    upstream_dns: list[str] = field(default_factory=list)
    web_port: int = DEFAULTS["web_port"]
    db_path: str = DEFAULTS["db_path"]
    log_path: str = DEFAULTS["log_path"]
    ap_timeout: int = DEFAULTS["ap_timeout"]
    adblock_enabled: bool = DEFAULTS["adblock_enabled"]
    adblock_seed: bool = DEFAULTS["adblock_seed"]
    # arquivo de configuração persistente (não é gravado dentro dele mesmo)
    config_file: str = field(default_factory=lambda: str(CONFIG_FILE), repr=False, compare=False)

    @classmethod
    def load(cls, path: str | os.PathLike | None = None) -> "Config":
        data = dict(DEFAULTS)
        target = pathlib.Path(path) if path else CONFIG_FILE
        if target.is_file():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data.update(raw)
            except Exception:
                pass
        env_map = {
            "ASHCONNECT_SSID": ("ssid", str),
            "ASHCONNECT_PASSPHRASE": ("passphrase", str),
            "ASHCONNECT_BAND": ("band_mode", validate_band_mode),
            "ASHCONNECT_UPLINK": ("uplink_adapter_match", str),
            "ASHCONNECT_AP": ("ap_adapter_match", str),
            "ASHCONNECT_DB": ("db_path", str),
            "ASHCONNECT_WEB_PORT": ("web_port", int),
            "ASHCONNECT_ADBLOCK": ("adblock_enabled", _as_bool),
            "ASHCONNECT_ADBLOCK_SEED": ("adblock_seed", _as_bool),
        }
        for k, (attr, conv) in env_map.items():
            if os.environ.get(k):
                try:
                    data[attr] = conv(os.environ[k])
                except ValueError:
                    pass
        try:
            data["band_mode"] = validate_band_mode(data.get("band_mode", DEFAULT_BAND))
        except ValueError:
            data["band_mode"] = DEFAULT_BAND
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__ and k != "config_file"}
        return cls(config_file=str(target), **known)

    @property
    def band_info(self) -> dict:
        """Metadados da faixa salva (rótulo/detalhe para painel/CLI)."""
        return BAND_OPTIONS.get(self.band_mode, BAND_OPTIONS[DEFAULT_BAND])

    def to_dict(self) -> dict:
        data = asdict(self)
        data.pop("config_file", None)
        return data

    def save(self, path: str | os.PathLike | None = None) -> pathlib.Path:
        """Grava a configuração atual em ash-connect.json (escrita atômica)."""
        target = pathlib.Path(path) if path else pathlib.Path(self.config_file or CONFIG_FILE)
        existing: dict = {}
        if target.is_file():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    existing = raw
            except Exception:
                existing = {}
        existing.pop("config_file", None)
        existing.update(self.to_dict())
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
        self.config_file = str(target)
        return target

    @property
    def network(self) -> str:
        return f"{self.subnet}/{self.prefix}"

    @property
    def subnet_mask(self) -> str:
        bits = self.prefix
        mask = (0xFFFFFFFF << (32 - bits)) & 0xFFFFFFFF
        return ".".join(str((mask >> s) & 0xFF) for s in (24, 16, 8, 0))

    def local_ips(self) -> list[str]:
        return [self.gateway]
