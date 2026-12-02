import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from math import isfinite
from numbers import Real
from pathlib import Path
from tempfile import NamedTemporaryFile

import pandas as pd

from .base_web import unir_apuracoes, unir_cobertura
from .fluxos.fiscal.etapas import acumular_indicadores, apurar_meses, importar_matrizes


PASTA_PROJETO = Path(__file__).resolve().parents[2]
PASTA_MSC = PASTA_PROJETO / "dados_msc"
INDICE_COLETAS = PASTA_PROJETO / "coletas_siconfi.json"
CAMPOS_MENSAIS = [
    "receitas_correntes", "deducoes_receita", "rcl_mensal", "rcl_ajustada_mensal",
    "pessoal_bruto", "deducoes_pessoal", "terceirizacao", "indenizacoes",
    "inativos_vinculados", "agentes_vinculados", "pessoal_liquido", "restos_dezembro", "cancelamentos_restos",
]


def caminho_matriz(codigo, mes, pasta=PASTA_MSC):
    if not re.fullmatch(r"[0-9]{7}", codigo) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", str(mes)):
        raise ValueError("Código IBGE ou competência inválidos.")
    return pasta / codigo / str(mes) / "instancia.csv"


def converter_matriz(conteudo, codigo, mes):
    dados = importar_matrizes([(f"{codigo}/{mes}", conteudo)])
    if not dados["municipio"].eq(codigo).all() or not dados["competencia"].eq(mes).all():
        raise ValueError("O conteúdo da MSC não pertence ao município e à competência solicitados.")
    if not dados["conta"].str.fullmatch(r"[0-9]{9}").all():
        raise ValueError("A MSC contém contas contábeis inválidas.")
    return dados


@lru_cache(maxsize=512)
def _validar_arquivo(caminho, codigo, mes, modificado, tamanho):
    try:
        quadro = converter_matriz(caminho.read_bytes(), codigo, mes)
        linha = apurar_meses(quadro).iloc[0]
        return "arquivo válido" if linha["cobertura_receita"] and linha["cobertura_pessoal"] else "arquivo incompleto"
    except (OSError, ValueError, TypeError):
        return "arquivo inválido"


def verificar_arquivo(codigo, mes, pasta=PASTA_MSC):
    caminho = caminho_matriz(codigo, mes, pasta)
    try:
        estado = caminho.stat()
    except FileNotFoundError:
        return None
    except OSError:
        return "arquivo inválido"
    return _validar_arquivo(caminho, codigo, mes, estado.st_mtime_ns, estado.st_size)


def ler_indice(caminho):
    if not caminho.is_file():
        return None
    dados = json.loads(caminho.read_text(encoding="utf-8"))
    if not isinstance(dados, dict) or not all(isinstance(dados.get(chave), tipo) for chave, tipo in
        [("nomes", dict), ("indicadores", list), ("cobertura", list), ("referencias", list)]):
        raise ValueError("O índice da base local não tem a estrutura esperada.")
    return dados


def quadro_indice(linhas):
    validas = [linha for linha in linhas if isinstance(linha, dict)
               and re.fullmatch(r"[0-9]{7}", str(linha.get("municipio")))
               and re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", str(linha.get("competencia")))]
    if not validas:
        return pd.DataFrame()
    dados = pd.DataFrame(validas).reindex(columns=[
        "municipio", "competencia", *CAMPOS_MENSAIS, "cobertura_receita", "cobertura_pessoal",
        "rcl", "rcl_ajustada", "dtp", "percentual", "restos_inscritos", "restos_considerados",
    ])
    dados["competencia"] = pd.PeriodIndex(dados["competencia"], freq="M")
    return dados.drop_duplicates(["municipio", "competencia"], keep="last")


def inventariar(indicadores, codigo, meses, pasta=PASTA_MSC):
    cidade = indicadores[indicadores["municipio"].eq(codigo)].set_index("competencia") if not indicadores.empty else pd.DataFrame()
    situacoes = {}
    for mes in meses:
        arquivo = verificar_arquivo(codigo, mes, pasta)
        if arquivo:
            situacoes[mes] = arquivo
        elif mes not in cidade.index:
            situacoes[mes] = "ausente"
        else:
            linha = cidade.loc[mes]
            flags = ["cobertura_receita", "cobertura_pessoal"]
            valores = ["receitas_correntes", "rcl_mensal", "rcl_ajustada_mensal", "pessoal_liquido"]
            parcelas = linha[valores]
            if linha[flags].isna().all() and parcelas.isna().all():
                situacoes[mes] = "ausente"
            elif not linha[flags].dropna().isin([True, False]).all() or any(
                not isinstance(valor, Real) or isinstance(valor, bool) or not isfinite(valor)
                for valor in parcelas.dropna()
            ):
                situacoes[mes] = "registro inválido"
            elif linha[flags].eq(True).all() and parcelas.notna().all():
                situacoes[mes] = "registro válido"
            else:
                situacoes[mes] = "registro incompleto"
    return situacoes


def gravar_atomico(caminho, conteudo):
    caminho.parent.mkdir(parents=True, exist_ok=True)
    pendente = None
    try:
        with NamedTemporaryFile(dir=caminho.parent, delete=False) as temporario:
            pendente = Path(temporario.name)
            temporario.write(conteudo)
        pendente.replace(caminho)
    finally:
        if pendente is not None:
            pendente.unlink(missing_ok=True)


def combinar_indices(publicado, local, ocultos=()):
    if local and ocultos:
        local = {**local, "nomes": {codigo: nome for codigo, nome in local["nomes"].items() if codigo not in ocultos}}
        for campo in ("indicadores", "cobertura", "referencias"):
            local[campo] = [linha for linha in local[campo] if linha.get("municipio") not in ocultos]
    if not publicado or not local:
        return local or publicado
    dados = unir_apuracoes(quadro_indice(publicado["indicadores"]), quadro_indice(local["indicadores"]))
    if not dados.empty:
        dados["competencia"] = dados["competencia"].astype(str)
    referencias = {(linha["municipio"], linha["competencia"], linha["indicador"]): linha
                   for linha in [*publicado["referencias"], *local["referencias"]]}
    return {
        "nomes": {**publicado["nomes"], **local["nomes"]},
        "indicadores": json.loads(dados.to_json(orient="records", double_precision=15)),
        "cobertura": unir_cobertura(publicado["cobertura"], local["cobertura"]),
        "referencias": list(referencias.values()),
        "coletado_em": max(publicado.get("coletado_em", ""), local.get("coletado_em", "")),
    }


def atualizar_indice(codigo, nome, apuracao, cobertura, referencias=(), destino=INDICE_COLETAS):
    anterior = ler_indice(destino) or {}
    dados = unir_apuracoes(quadro_indice(anterior.get("indicadores", [])), apuracao)
    if not dados.empty:
        dados["competencia"] = dados["competencia"].astype(str)
    publicados = {(linha["municipio"], linha["competencia"], linha["indicador"]): linha
                  for linha in [*anterior.get("referencias", []), *referencias]}
    pacote = {
        "nomes": {**anterior.get("nomes", {}), codigo: nome},
        "coletado_em": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "indicadores": json.loads(dados.to_json(orient="records", double_precision=15)),
        "cobertura": unir_cobertura(anterior.get("cobertura", []), cobertura),
        "referencias": list(publicados.values()),
    }
    gravar_atomico(destino, json.dumps(pacote, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def reprocessar_municipio(codigo, meses, anterior, pasta=PASTA_MSC):
    # Reutiliza dezembro para a regra existente de vinculação dos cancelamentos.
    inicio = min(meses[0], pd.Period(f"{meses[0].year - 1}-12", freq="M"))
    bruto = []
    for mes in pd.period_range(inicio, meses[-1], freq="M"):
        caminho = caminho_matriz(codigo, mes, pasta)
        if verificar_arquivo(codigo, mes, pasta) == "arquivo válido":
            bruto.append(converter_matriz(caminho.read_bytes(), codigo, mes))
    if not bruto:
        return pd.DataFrame()
    lancamentos = pd.concat(bruto, ignore_index=True)
    novas = apurar_meses(lancamentos)
    dezembros = set(novas.loc[novas["competencia"].dt.month.eq(12), "competencia"].dt.year)
    # Sem a matriz de dezembro, a inscrição publicada não permite vincular cancelamentos individuais.
    cancelaveis = lancamentos.loc[lancamentos["conta"].str.startswith("6319")
                                  & lancamentos["tipo"].eq("movimento")
                                  & lancamentos["poder"].isin(["10131", "10132"])
                                  & lancamentos["ano_inscricao"].eq((lancamentos["competencia"].dt.year - 1).astype(str))]
    incertos = set(cancelaveis["competencia"])
    novas["cancelamentos_restos"] = novas["cancelamentos_restos"].astype("float64")
    for mes in incertos:
        if mes.month != 12 and mes.year - 1 not in dezembros:
            novas.loc[novas["competencia"].eq(mes), "cancelamentos_restos"] = float("nan")
    campos = ["municipio", "competencia", *CAMPOS_MENSAIS, "cobertura_receita", "cobertura_pessoal"]
    if not anterior.empty:
        legado = anterior[anterior["municipio"].eq(codigo)].reindex(columns=campos).copy()
        legado = legado[legado["receitas_correntes"].notna()]
        legado[CAMPOS_MENSAIS] = (legado[CAMPOS_MENSAIS].apply(pd.to_numeric, errors="coerce") * 100).round()
        novas = pd.concat([legado, novas], ignore_index=True).drop_duplicates(["municipio", "competencia"], keep="last")
    novas = novas.sort_values("competencia")
    for mes in novas.loc[novas["cancelamentos_restos"].isna(), "competencia"]:
        if mes.month != 12:
            posteriores = novas["competencia"].between(mes, pd.Period(f"{mes.year}-11", freq="M"))
            novas.loc[posteriores, "cancelamentos_restos"] = float("nan")
    return acumular_indicadores(novas)
