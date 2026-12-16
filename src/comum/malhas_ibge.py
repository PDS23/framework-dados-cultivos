# -*- coding: utf-8 -*-
"""
Baixa as malhas territoriais do IBGE (municípios e UFs) sem passo manual.

Adaptado do pipeline `fontes/ibge/municipios/scripts/localidades.py` do
datawarehouse_dados_brasil_geo: mesma fonte, mesma descoberta do ano e mesmo
download verificado.

- Fonte: geoftp.ibge.gov.br/organizacao_do_territorio/malhas_territoriais/malhas_municipais/
  municipio_<ano>/Brasil/BR_Municipios_<ano>.zip (~237 MB) e BR_UF_<ano>.zip (~15 MB),
  em SIRGAS 2000 (EPSG:4674).
- Ano: o mais recente publicado (lido da listagem do geoftp), ou o que for pedido.
- Os zips ficam em data/geo/brutos/, cada um com um manifesto (.manifesto.json:
  URL, data, bytes, SHA-256, Last-Modified do servidor). Um zip que já existe com
  o mesmo tamanho do servidor não é baixado de novo.
- O shapefile é extraído em data/geo/ com nome fixo (malha_municipios_brasil.*,
  malha_ufs_brasil.*), que é o que o resto do framework lê. data/geo/malha_ibge.json
  registra o ano extraído. Quando o ano muda, a malha simplificada dos mapas
  (municipios_brasil_simplificado.geojson) é apagada para ser refeita.
- Malha posta à mão (shapefile em data/geo/ sem malha_ibge.json) é respeitada:
  nada é baixado nem sobrescrito, a não ser com forcar=True / --forcar.

Uso direto (os estágios que precisam da malha já chamam garante_malhas sozinhos):
    python src/comum/malhas_ibge.py [--ano 2025] [--forcar]
"""
import argparse
import hashlib
import json
import re
import zipfile
from datetime import datetime
from pathlib import Path

import requests

from config import DATA

GEOFTP = "https://geoftp.ibge.gov.br/organizacao_do_territorio/malhas_territoriais/malhas_municipais/"
PASTA_GEO = DATA / "geo"
PASTA_BRUTOS = PASTA_GEO / "brutos"
REGISTRO = PASTA_GEO / "malha_ibge.json"
MALHA_SIMPLIFICADA = PASTA_GEO / "municipios_brasil_simplificado.geojson"

# nível -> (prefixo do zip no IBGE, nome fixo do shapefile extraído em data/geo/)
NIVEIS = {
    "municipios": ("BR_Municipios", "malha_municipios_brasil"),
    "ufs": ("BR_UF", "malha_ufs_brasil"),
}
MALHA_MUNICIPIOS = PASTA_GEO / "malha_municipios_brasil.shp"
MALHA_UFS = PASTA_GEO / "malha_ufs_brasil.shp"
_EXTENSOES = (".shp", ".shx", ".dbf", ".prj", ".cpg")


def log(*a):
    print(*a, flush=True)


def ano_mais_recente():
    """Maior ano com pasta municipio_<ano> na listagem do geoftp."""
    r = requests.get(GEOFTP, timeout=60)
    r.raise_for_status()
    anos = {int(a) for a in re.findall(r"municipio_(\d{4})", r.text)}
    if not anos:
        raise RuntimeError(f"Nenhuma pasta municipio_<ano> na listagem de {GEOFTP}")
    return max(anos)


def _sha256(caminho):
    h = hashlib.sha256()
    with open(caminho, "rb") as f:
        for bloco in iter(lambda: f.read(1 << 20), b""):
            h.update(bloco)
    return h.hexdigest()


def baixar(url, destino, forcar=False):
    """Baixa em streaming e confere o tamanho; reaproveita o arquivo se já existe com o mesmo tamanho. Grava manifesto."""
    destino.parent.mkdir(parents=True, exist_ok=True)
    cab = requests.head(url, timeout=60, allow_redirects=True)
    cab.raise_for_status()
    tamanho = int(cab.headers["Content-Length"])
    if destino.exists() and destino.stat().st_size == tamanho and not forcar:
        log(f"  já existe e tem o mesmo tamanho ({tamanho / 1e6:.1f} MB): {destino.name}")
        return destino
    log(f"  baixando {destino.name} ({tamanho / 1e6:.1f} MB) de {url}")
    temp = destino.with_suffix(destino.suffix + ".tmp")
    feito, marca = 0, 0
    with requests.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(temp, "wb") as f:
            for bloco in r.iter_content(1 << 20):
                f.write(bloco)
                feito += len(bloco)
                if feito - marca >= 50 << 20:
                    marca = feito
                    log(f"    {feito / 1e6:.0f}/{tamanho / 1e6:.0f} MB")
    if feito != tamanho:
        temp.unlink(missing_ok=True)
        raise RuntimeError(f"download incompleto de {url}: {feito} de {tamanho} bytes")
    temp.replace(destino)
    (destino.parent / (destino.name + ".manifesto.json")).write_text(json.dumps({
        "arquivo": destino.name, "url": url, "baixado_em": datetime.now().isoformat(timespec="seconds"),
        "bytes": tamanho, "sha256": _sha256(destino),
        "last_modified_servidor": cab.headers.get("Last-Modified")}, indent=2), encoding="utf-8")
    return destino


def _extrair(zip_path, nome_fixo):
    """Extrai o shapefile do zip para data/geo/<nome_fixo>.<ext>."""
    with zipfile.ZipFile(zip_path) as z:
        membros = {Path(n).suffix.lower(): n for n in z.namelist() if Path(n).suffix.lower() in _EXTENSOES}
        if ".shp" not in membros:
            raise RuntimeError(f"{zip_path.name} não contém um .shp: {z.namelist()}")
        for ext, membro in membros.items():
            with z.open(membro) as origem, open(PASTA_GEO / f"{nome_fixo}{ext}", "wb") as saida:
                while bloco := origem.read(1 << 20):
                    saida.write(bloco)
    return PASTA_GEO / f"{nome_fixo}.shp"


def _registro():
    return json.loads(REGISTRO.read_text(encoding="utf-8")) if REGISTRO.exists() else None


def garante_malhas(ano=None, forcar=False):
    """Garante as malhas de municípios e UFs em data/geo/ e devolve {"municipios": Path, "ufs": Path}.

    Sem ano, usa o mais recente publicado. Se a malha já foi extraída para esse ano, não faz nada
    (nem baixa). Se a listagem do IBGE não responde e já há uma malha, segue com ela e avisa."""
    caminhos = {"municipios": MALHA_MUNICIPIOS, "ufs": MALHA_UFS}
    registro = _registro()
    tudo_presente = all(p.exists() for p in caminhos.values())

    if tudo_presente and registro is None and not forcar:
        log(f"Malhas encontradas em {PASTA_GEO} (postas à mão, sem malha_ibge.json): usando-as sem baixar.")
        return caminhos

    if ano is None:
        try:
            ano = ano_mais_recente()
        except requests.RequestException as e:
            if tudo_presente:
                log(f"AVISO: não consegui consultar o geoftp do IBGE ({e}); sigo com a malha {(registro or {}).get('ano', 'posta à mão')} já extraída.")
                return caminhos
            raise

    if tudo_presente and registro and registro.get("ano") == ano and not forcar:
        log(f"Malhas do IBGE {ano} já extraídas em {PASTA_GEO}.")
        return caminhos

    log(f"Malhas territoriais do IBGE, ano {ano} (geoftp.ibge.gov.br):")
    base = f"{GEOFTP}municipio_{ano}/Brasil/"
    for nivel, (prefixo, nome_fixo) in NIVEIS.items():
        zip_path = baixar(f"{base}{prefixo}_{ano}.zip", PASTA_BRUTOS / f"{prefixo}_{ano}.zip", forcar)
        _extrair(zip_path, nome_fixo)
        log(f"  extraído: {caminhos[nivel]}")

    if MALHA_SIMPLIFICADA.exists() and (registro or {}).get("ano") != ano:
        MALHA_SIMPLIFICADA.unlink()
        log(f"  malha simplificada antiga apagada (será refeita com a malha {ano}): {MALHA_SIMPLIFICADA.name}")
    REGISTRO.write_text(json.dumps({"ano": ano, "extraido_em": datetime.now().isoformat(timespec="seconds"),
                                    "fonte": base}, indent=2), encoding="utf-8")
    return caminhos


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Baixa as malhas de municípios e UFs do IBGE para data/geo/.")
    parser.add_argument("--ano", type=int, help="ano da malha (padrão: o mais recente publicado)")
    parser.add_argument("--forcar", action="store_true", help="baixa e extrai de novo mesmo se já houver malha (inclusive posta à mão)")
    args = parser.parse_args()
    for nivel, caminho in garante_malhas(args.ano, args.forcar).items():
        print(f"{nivel}: {caminho}")
