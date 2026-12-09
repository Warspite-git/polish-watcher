"""Leitura e validação do sites.yaml."""
from __future__ import annotations

import os
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlparse

import yaml

PLATFORMS = ("auto", "nuvemshop", "shopify")


class ConfigError(Exception):
    pass


@dataclass
class AlertConfig:
    new: bool = True
    restock: bool = True
    low_stock: Optional[int] = None  # limite; None = desligado
    replenish: Optional[int] = None  # mínimo de unidades novas para avisar reposição; None = desligado
    price_change: bool = False
    store_status: bool = True
    sold_out: bool = True  # responde ao alerta quando o produto esgota


@dataclass
class StoreConfig:
    name: str
    url: str  # base normalizada: https://host
    key: str  # host sem "www." — também é o nome do arquivo de estado
    platform: str = "auto"
    delay: float = 1.5
    alerts: AlertConfig = field(default_factory=AlertConfig)
    include: List[str] = field(default_factory=list)
    exclude: List[str] = field(default_factory=list)
    enabled: bool = True
    listing_path: str = "/produtos/"
    logo: str = ""  # imagem usada quando o produto não tem foto (vazio = tenta achar no site)
    hashtag: str = ""  # vazio = gerada do nome (ex.: "By Ana Lima" → #ByAnaLima); várias separadas por espaço
    # Loja privada (segredo SITES_PRIVADOS): só posta no grupo privado, dados salvos criptografados
    # e o nome não aparece nos logs públicos (aparece o apelido).
    private: bool = False
    alias: str = ""

    @property
    def display(self) -> str:
        """Nome para logs públicos."""
        return (self.alias or "loja privada") if self.private else self.name

    def wants(self, product_name: str) -> bool:
        """Aplica os filtros de palavra-chave (sem diferenciar maiúsculas/acentos)."""
        name = normalize(product_name)
        if self.include and not any(normalize(k) in name for k in self.include):
            return False
        if any(normalize(k) in name for k in self.exclude):
            return False
        return True


@dataclass
class Settings:
    stores: List[StoreConfig]
    max_individual_alerts: int = 10
    error_alert_after: int = 8
    max_product_pages: int = 15
    guard: bool = True  # o bot sai de grupos que não são os configurados
    urgent_stock: int = 5  # selo "🔥 Só N unidades" quando o estoque está no limite ou abaixo
    show_stock: bool = True  # False = alertas não mostram a quantidade em estoque
    show_stock_private: bool = True  # idem, no grupo privado
    short_links: str = ""  # endereço do Sink (links curtos que contam cliques); vazio = desligado


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text).lower())
    return "".join(c for c in text if not unicodedata.combining(c)).strip()


def normalize_url(raw: str):
    raw = str(raw).strip()
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    if not parsed.netloc:
        raise ConfigError(f"URL inválida: {raw!r}")
    host = parsed.netloc.lower()
    base = f"{parsed.scheme or 'https'}://{host}"
    key = host[4:] if host.startswith("www.") else host
    return base, key


def _parse_threshold(value, key: str, default_if_true: int) -> Optional[int]:
    """false/None → desligado; true → valor padrão; número → o próprio número."""
    if value is None or value is False:
        return None
    if value is True:
        return default_if_true
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{key} deve ser false ou um número, recebi {value!r}")
    return n if n > 0 else None


def _alerts(raw: dict, base: AlertConfig) -> AlertConfig:
    raw = raw or {}
    return AlertConfig(
        new=bool(raw.get("novos", base.new)),
        restock=bool(raw.get("restock", base.restock)),
        low_stock=_parse_threshold(raw["estoque_baixo"], "estoque_baixo", 3) if "estoque_baixo" in raw else base.low_stock,
        replenish=_parse_threshold(raw["reposicao"], "reposicao", 5) if "reposicao" in raw else base.replenish,
        price_change=bool(raw.get("preco", base.price_change)),
        store_status=bool(raw.get("loja_fechada", base.store_status)),
        sold_out=bool(raw.get("esgotou", base.sold_out)),
    )


def _words(value) -> List[str]:
    if not value:
        return []
    if isinstance(value, str):
        value = [value]
    return [str(v) for v in value if str(v).strip()]


def _private_entries(private_yaml: Optional[str]) -> list:
    """Lojas privadas: lista YAML (mesmo formato de `lojas`) vinda do segredo SITES_PRIVADOS."""
    if not private_yaml or not private_yaml.strip():
        return []
    try:
        data = yaml.safe_load(private_yaml)
    except yaml.YAMLError:
        raise ConfigError("SITES_PRIVADOS não é um YAML válido")
    if isinstance(data, dict):
        data = data.get("lojas")
    if not isinstance(data, list):
        raise ConfigError("SITES_PRIVADOS deve ser uma lista de lojas")
    return data


def parse_short_links(value) -> str:
    """links_curtos: endereço https do Sink, sem caminho (ex.: https://go.minhaloja.com.br)."""
    if not value:
        return ""
    raw = str(value).strip().rstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme != "https" or not parsed.netloc or parsed.path or parsed.query or "@" in parsed.netloc:
        raise ConfigError(f"links_curtos deve ser um endereço https sem caminho (ex.: https://go.dominio.com.br), recebi {value!r}")
    return raw


def _key_or_none(raw) -> Optional[str]:
    try:
        return normalize_url(raw["url"])[1] if isinstance(raw, dict) and raw.get("url") else None
    except ConfigError:
        return None


def load_settings(path: str = "sites.yaml", private_yaml: Optional[str] = None) -> Settings:
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"Arquivo de configuração não encontrado: {path}")
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if private_yaml is None:
        private_yaml = os.environ.get("SITES_PRIVADOS", "")

    defaults = data.get("padrao") or {}
    default_alerts = _alerts(defaults.get("alertas"), AlertConfig())
    default_filters = defaults.get("filtros") or {}
    default_platform = str(defaults.get("plataforma", "auto")).lower()
    default_delay = float(defaults.get("pausa_segundos", 1.5))

    stores: List[StoreConfig] = []
    seen_keys = set()
    private_raw = _private_entries(private_yaml)
    private_keys = {_key_or_none(raw) for raw in private_raw} - {None}
    # loja que virou privada mas ainda está no sites.yaml: vale a versão privada
    entries = [(raw, False) for raw in data.get("lojas") or [] if _key_or_none(raw) not in private_keys]
    entries += [(raw, True) for raw in private_raw]
    n_private = 0
    for i, (raw, private) in enumerate(entries, start=1):
        where = "SITES_PRIVADOS" if private else "sites.yaml"
        if not isinstance(raw, dict) or not raw.get("url"):
            raise ConfigError(f"Loja #{i} sem 'url' no {where}")
        base, key = normalize_url(raw["url"])
        if key in seen_keys:
            # não repete o domínio de uma loja privada na mensagem (os logs são públicos)
            raise ConfigError(f"Loja repetida no {where}" + ("" if private else f": {key}"))
        seen_keys.add(key)
        platform = str(raw.get("plataforma", default_platform)).lower()
        if platform not in PLATFORMS:
            raise ConfigError(f"Plataforma desconhecida '{platform}' em uma loja do {where}. Use: {', '.join(PLATFORMS)}")
        n_private += private
        filters = raw.get("filtros") or {}
        stores.append(StoreConfig(
            name=str(raw.get("nome") or key),
            url=base,
            key=key,
            platform=platform,
            delay=float(raw.get("pausa_segundos", default_delay)),
            alerts=_alerts(raw.get("alertas"), default_alerts),
            include=_words(filters.get("incluir", default_filters.get("incluir"))),
            exclude=_words(filters.get("excluir", default_filters.get("excluir"))),
            enabled=bool(raw.get("ativo", True)),
            listing_path=str(raw.get("caminho_listagem", "/produtos/")),
            logo=str(raw.get("logo") or ""),
            hashtag=" ".join(str(t).strip().lstrip("#") for t in _words(raw.get("hashtag") or raw.get("hashtags"))),
            private=private,
            alias=f"loja privada {n_private}" if private else "",
        ))

    tg = data.get("telegram") or {}
    adv = data.get("avancado") or {}
    return Settings(
        stores=stores,
        max_individual_alerts=int(tg.get("max_alertas_individuais", 10)),
        urgent_stock=int(tg.get("urgencia_estoque", 5)),
        show_stock=bool(tg.get("mostrar_estoque", True)),
        show_stock_private=bool(tg.get("mostrar_estoque_privado", True)),
        guard=bool(tg.get("sair_de_outros_grupos", True)),
        short_links=parse_short_links(tg.get("links_curtos")),
        error_alert_after=int(adv.get("falhas_para_avisar", 8)),
        max_product_pages=int(adv.get("max_paginas_produto", 15)),
    )
