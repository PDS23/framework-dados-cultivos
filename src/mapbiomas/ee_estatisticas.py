# -*- coding: utf-8 -*-
"""
Área de uma classe do MapBiomas por município e por ano, calculada no Google
Earth Engine. Substitui o download manual da planilha de estatísticas do
MapBiomas: o resultado tem o mesmo conteúdo que o estágio 01 tirava dela
(hectares da classe por município, um valor por ano).

Como calcula:
- Imagem: a cobertura da Coleção 11 do MapBiomas, asset público no Earth Engine,
  uma banda por ano (classification_1985 ... classification_2025). É o mesmo
  asset do datawarehouse_dados_brasil_geo (fontes/mapbiomas/uso_do_solo).
- Municípios: a malha do IBGE em data/geo/ (baixada sozinha por
  src/comum/malhas_ibge.py), levemente simplificada (~11 m, menos de meio pixel)
  para caber nas requisições.
- Área: pixels da classe x área do pixel (ee.Image.pixelArea), somados por
  município na grade nativa do asset (30 m), em hectares. Cada pixel conta
  inteiro para o município que contém o seu centro (soma não ponderada), então
  um pixel nunca é dividido entre vizinhos.
- Execução: em lote (Export.table.toAsset), um lote de municípios por tarefa,
  para não esbarrar no limite de tempo das consultas interativas. Os resultados
  vão para assets temporários no seu projeto, são lidos e depois apagados. Se o
  processo cair no meio, rodar de novo reaproveita as tarefas já feitas.
- Cache: data/mapbiomas/brutos/ee/classe_<codigo>_col11_malha<ano>.csv com
  manifesto (.json). Com o cache, nada é recalculado.

Requisitos: `pip install earthengine-api`, uma vez `earthengine authenticate`,
e a variável EE_PROJECT com um projeto do Google Cloud que tenha o Earth
Engine habilitado (o mesmo do datawarehouse serve). MAPBIOMAS_EE_ASSET troca o
asset, se o MapBiomas publicar outra versão.

Diferenças possíveis contra a planilha oficial do MapBiomas: a malha municipal
(aqui a do IBGE mais recente) e o tratamento de pixels de borda (aqui a área
de cada pixel vai inteira para o município do seu centro). A tendência por município é a mesma.

Uso direto (o estágio 01 já chama isto quando não há planilha):
    EE_PROJECT=... python src/mapbiomas/ee_estatisticas.py 47 [--forcar]
    EE_PROJECT=... python src/mapbiomas/ee_estatisticas.py 47 --ufs SP   # teste rápido, só alguns estados

O Brasil inteiro (33 lotes) leva uns 30 min numa conta não comercial do Earth Engine, que roda
~3 tarefas por vez; é custo único por classe, depois vale o cache. Um estado leva ~1-2 min.
"""
import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "comum"))
import malhas_ibge  # noqa: E402
from config import DATA  # noqa: E402

ASSET_PADRAO = "projects/mapbiomas-public/assets/brazil/lulc/collection11/mapbiomas_brazil_collection11_coverage_v3"
PASTA_CACHE = DATA / "mapbiomas" / "brutos" / "ee"
TOLERANCIA_GRAUS = 0.0001      # ~11 m; o pixel do MapBiomas tem 30 m
BYTES_POR_LOTE = 4_000_000     # GeoJSON por tarefa; a requisição do Earth Engine aceita até ~10 MB
PREFIXO_ASSET = "fdc_tmp_mapbiomas"
ESPERA_SEGUNDOS = 30

_projeto = None


def log(*a):
    print(*a, flush=True)


def inicializa(projeto=None):
    """ee.Initialize com o projeto de EE_PROJECT (credenciais de `earthengine authenticate`)."""
    global _projeto
    import ee
    projeto = projeto or os.environ.get("EE_PROJECT")
    if _projeto and ee.data.is_initialized():
        return ee
    if not projeto:
        raise RuntimeError(
            "Defina EE_PROJECT com o projeto do Google Cloud que tem o Earth Engine habilitado "
            "(e rode `earthengine authenticate` uma vez), ou ponha a planilha do MapBiomas em data/mapbiomas/brutos/."
        )
    if projeto.isdigit():
        # o Earth Engine aceita o número para cobrar a cota, mas não num caminho de asset
        # (projects/<número>/assets/... vira um caminho legado e a exportação falha)
        raise RuntimeError(
            f"EE_PROJECT={projeto} é o número do projeto; use o ID (coluna PROJECT_ID de `gcloud projects list`, "
            "ex.: meu-projeto-123), que é onde os resultados temporários são gravados."
        )
    if not ee.data.is_initialized():
        ee.Initialize(project=projeto)
    _projeto = projeto
    return ee


def _ano_malha():
    """Garante a malha do IBGE e devolve o ano dela ("manual" para malha posta à mão)."""
    malhas_ibge.garante_malhas()
    registro = json.loads(malhas_ibge.REGISTRO.read_text(encoding="utf-8")) if malhas_ibge.REGISTRO.exists() else {}
    return registro.get("ano", "manual")


def _municipios():
    """GeoDataFrame (Codigo, Nome, Estado, geometry) em WGS84, simplificado."""
    import geopandas as gpd
    caminhos = {"municipios": malhas_ibge.MALHA_MUNICIPIOS}
    log(f"Lendo a malha municipal ({caminhos['municipios'].name})...")
    gdf = gpd.read_file(caminhos["municipios"])
    gdf["CD_MUN"] = gdf["CD_MUN"].astype(str)
    if "SIGLA_UF" not in gdf.columns:  # malha posta à mão sem a sigla: fica o código da UF
        gdf["SIGLA_UF"] = gdf["CD_MUN"].str[:2]
    gdf = gdf[["CD_MUN", "NM_MUN", "SIGLA_UF", "geometry"]]
    gdf.columns = ["Codigo", "Nome", "Estado", "geometry"]
    gdf = gdf.to_crs(epsg=4326)
    gdf["geometry"] = gdf.geometry.simplify(TOLERANCIA_GRAUS, preserve_topology=True)
    return gdf


def _lotes(gdf):
    """Divide os municípios em lotes de até BYTES_POR_LOTE de GeoJSON (ordem por código, estável entre execuções)."""
    from shapely.geometry import mapping
    lotes, atual, tamanho = [], [], 0
    for linha in gdf.sort_values("Codigo").itertuples():
        geo = json.loads(json.dumps(mapping(linha.geometry)), parse_float=lambda x: round(float(x), 6))
        n = len(json.dumps(geo))
        if atual and tamanho + n > BYTES_POR_LOTE:
            lotes.append(atual)
            atual, tamanho = [], 0
        atual.append((linha.Codigo, geo))
        tamanho += n
    if atual:
        lotes.append(atual)
    return lotes


def _imagem_area(ee, asset, classe):
    """Imagem com uma banda por ano: hectares da classe em cada pixel. Devolve (imagem, bandas, projeção nativa)."""
    cobertura = ee.Image(asset)
    bandas = [b for b in cobertura.bandNames().getInfo() if b.startswith("classification_")]
    if not bandas:
        raise RuntimeError(f"O asset {asset} não tem bandas classification_<ano>.")
    proj = cobertura.select(bandas[0]).projection().getInfo()
    area = cobertura.select(bandas).eq(int(classe)).multiply(ee.Image.pixelArea().divide(1e4))
    return area, bandas, proj


def _tarefas(ee):
    """Estado das tarefas do projeto, numa chamada só: ({descrição: (estado, erro)} da execução mais
    recente de cada descrição, {id da tarefa: (estado, erro)})."""
    ultimas, por_id = {}, {}
    for op in ee.data.listOperations():
        meta = op.get("metadata", {})
        desc, criada = meta.get("description"), meta.get("createTime", "")
        estado = (meta.get("state"), (op.get("error") or {}).get("message"))
        por_id[op.get("name", "").rsplit("/", 1)[-1]] = estado
        if desc and (desc not in ultimas or criada > ultimas[desc][0]):
            ultimas[desc] = (criada, *estado)
    return {d: (estado, erro) for d, (_, estado, erro) in ultimas.items()}, por_id


ATIVAS = ("PENDING", "RUNNING", "READY")
FALHAS = ("FAILED", "CANCELLED", "CANCELLING")


def _asset_existe(ee, asset_id):
    try:
        ee.data.getAsset(asset_id)
        return True
    except ee.EEException:
        return False


def _le_asset(ee, asset_id):
    fc = ee.FeatureCollection(asset_id)
    total = fc.size().getInfo()
    linhas = []
    for inicio in range(0, total, 4000):  # getInfo devolve até 5000 feições por chamada
        pedaco = ee.FeatureCollection(fc.toList(4000, inicio)).getInfo()["features"]
        linhas.extend(f["properties"] for f in pedaco)
    return linhas


def calcula(classe, asset=None, forcar=False, ufs=None):
    """DataFrame (Codigo, Nome, Estado, <ano>...) com hectares da classe por município, para todos os anos do asset.

    ufs: lista de siglas para calcular só esses estados (teste rápido); o padrão é o Brasil inteiro,
    que é o que o estágio 01 usa."""
    asset = asset or os.environ.get("MAPBIOMAS_EE_ASSET", ASSET_PADRAO)
    ano_malha = _ano_malha()
    ufs = sorted(u.upper() for u in ufs) if ufs else None
    sufixo = f"_{'-'.join(ufs)}" if ufs else ""
    cache = PASTA_CACHE / f"classe_{classe}_col11_malha{ano_malha}{sufixo}.csv"
    if cache.exists() and not forcar:
        log(f"Usando o cálculo já feito no Earth Engine: {cache}")
        return pd.read_csv(cache, dtype={"Codigo": str}, encoding="utf-8-sig")

    ee = inicializa()
    gdf = _municipios()
    if ufs:
        gdf = gdf[gdf["Estado"].isin(ufs)]
        if gdf.empty:
            raise ValueError(f"Nenhum município nas UFs {ufs}.")
    projeto = _projeto
    imagem, bandas, proj = _imagem_area(ee, asset, classe)
    lotes = _lotes(gdf)
    assinatura = hashlib.sha1(f"{asset}|{classe}|{ano_malha}|{TOLERANCIA_GRAUS}|{ufs}|{len(lotes)}".encode()).hexdigest()[:8]
    log(f"Earth Engine: classe {classe}, {len(bandas)} anos, {len(gdf)} municípios em {len(lotes)} lote(s), projeto {projeto}")

    def ids(i):
        nome = f"{PREFIXO_ASSET}_{classe}_{assinatura}_{i:03d}"
        return nome, f"projects/{projeto}/assets/{nome}"

    por_descricao, _ = _tarefas(ee)
    enviadas = {}  # lote -> id da tarefa enviada nesta execução
    for i, lote in enumerate(lotes):
        nome, asset_id = ids(i)
        if _asset_existe(ee, asset_id) or por_descricao.get(nome, (None,))[0] in ATIVAS:
            continue
        fc = ee.FeatureCollection([
            ee.Feature(ee.Geometry(geo, "EPSG:4326", False), {"Codigo": codigo}) for codigo, geo in lote
        ])
        somas = imagem.reduceRegions(collection=fc, reducer=ee.Reducer.sum().unweighted(), crs=proj["crs"],
                                     crsTransform=proj["transform"], tileScale=4)
        # tira o polígono do resultado (só os números importam); a exportação para asset não aceita
        # geometria nula, então fica um ponto fixo, que não pesa
        somas = somas.map(lambda f: ee.Feature(ee.Geometry.Point([0, 0]), f.toDictionary()))
        tarefa = ee.batch.Export.table.toAsset(collection=somas, description=nome, assetId=asset_id)
        tarefa.start()
        enviadas[i] = tarefa.id
        log(f"  lote {i + 1}/{len(lotes)}: tarefa enviada ({len(lote)} municípios)")

    pendentes = set(range(len(lotes)))
    inicio = time.time()
    while pendentes:
        for i in sorted(pendentes):
            nome, asset_id = ids(i)
            if _asset_existe(ee, asset_id):
                pendentes.discard(i)
        if not pendentes:
            break
        por_descricao, por_id = _tarefas(ee)
        for i in pendentes:
            # tarefa desta execução: pelo id (uma falha antiga com a mesma descrição não conta)
            estado, erro = por_id.get(enviadas[i], (None, None)) if i in enviadas else por_descricao.get(ids(i)[0], (None, None))
            if estado in FALHAS:
                raise RuntimeError(f"Tarefa {ids(i)[0]} terminou como {estado}: {erro}. Rode de novo para reenviar só os lotes que faltam.")
        log(f"  aguardando {len(pendentes)} de {len(lotes)} lote(s) no Earth Engine ({(time.time() - inicio) / 60:.0f} min)")
        time.sleep(ESPERA_SEGUNDOS)

    linhas = []
    for i in range(len(lotes)):
        linhas.extend(_le_asset(ee, ids(i)[1]))
    df = pd.DataFrame(linhas)
    renomear = {b: b.replace("classification_", "") for b in bandas}
    df = df.rename(columns=renomear)
    anos = [renomear[b] for b in bandas]
    for ano in anos:
        df[ano] = df[ano].fillna(0.0) if ano in df else 0.0
    df["Codigo"] = df["Codigo"].astype(str)
    df = gdf[["Codigo", "Nome", "Estado"]].merge(df[["Codigo"] + anos], on="Codigo", how="left").fillna({a: 0.0 for a in anos})
    if len(df) != len(gdf):
        raise RuntimeError(f"Resultado com {len(df)} linhas para {len(gdf)} municípios.")

    PASTA_CACHE.mkdir(parents=True, exist_ok=True)
    df.to_csv(cache, index=False, encoding="utf-8-sig")
    cache.with_suffix(".json").write_text(json.dumps({
        "asset": asset, "classe": int(classe), "anos": [anos[0], anos[-1]], "malha_ibge": ano_malha,
        "municipios": len(df), "lotes": len(lotes), "tolerancia_graus": TOLERANCIA_GRAUS,
        "calculado_em": datetime.now().isoformat(timespec="seconds"), "projeto_ee": projeto}, indent=2), encoding="utf-8")
    log(f"Salvo em {cache}")

    for i in range(len(lotes)):
        try:
            ee.data.deleteAsset(ids(i)[1])
        except ee.EEException as e:
            log(f"  AVISO: não consegui apagar o asset temporário {ids(i)[1]}: {e}")
    return df


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Área de uma classe do MapBiomas por município, no Earth Engine.")
    parser.add_argument("classe", type=int, help="código da classe do MapBiomas (ex.: 47 = Citrus)")
    parser.add_argument("--forcar", action="store_true", help="recalcula mesmo com cache")
    parser.add_argument("--ufs", help="só estas UFs, separadas por vírgula (ex.: SP,MG), para um teste rápido")
    args = parser.parse_args()
    resultado = calcula(args.classe, forcar=args.forcar, ufs=args.ufs.split(",") if args.ufs else None)
    ultimo = resultado.columns[-1]
    print(f"{len(resultado)} municípios; área da classe em {ultimo}: {resultado[ultimo].sum():,.0f} ha")
