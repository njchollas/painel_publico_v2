import csv
from io import StringIO
import re

import pandas as pd


def importar_matrizes(arquivos):
    quadros = []
    declaracoes = set()
    campos = {
        "ContaContabil": "conta", "Valor": "valor",
        "TipoValor": "tipo", "NaturezaValor": "natureza",
    }
    complementos = [
        (f"TipoInformacaoComplementar{i}", f"InformacaoComplementar{i}")
        for i in range(1, 7)
    ]
    nomes_alternativos = {
        "CONTA": "ContaContabil", "Tipo_valor": "TipoValor", "Natureza_valor": "NaturezaValor",
        **{f"TIPO{i}": tipo for i, (tipo, _) in enumerate(complementos, 1)},
        **{f"IC{i}": valor for i, (_, valor) in enumerate(complementos, 1)},
    }
    for nome, conteudo in arquivos:
        try:
            texto = conteudo.decode("utf-8-sig")
        except UnicodeDecodeError:
            texto = conteudo.decode("cp1252")
        entrada = StringIO(texto)
        cabecalho = next(csv.reader(entrada, delimiter=";"), [])
        if len(cabecalho) < 2:
            raise ValueError(f"{nome}: cabeçalho MSC ausente.")
        ente, mes = (campo.strip() for campo in cabecalho[:2])
        if not re.fullmatch(r"[0-9]{7}(?:EX)?", ente) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", mes):
            raise ValueError(f"{nome}: código do ente ou competência inválidos.")
        competencia = pd.Period(mes, freq="M")
        municipio = ente[:7]
        chave = (municipio, competencia)
        if chave in declaracoes:
            raise ValueError(f"{nome}: dois arquivos para o município {municipio} em {mes}.")
        declaracoes.add(chave)
        quadro = pd.read_csv(entrada, sep=";", dtype=str, keep_default_na=False)
        quadro = quadro.rename(columns=nomes_alternativos)
        exigidos = set(campos) | {campo for par in complementos for campo in par}
        if quadro.empty or not exigidos.issubset(quadro.columns):
            raise ValueError(f"{nome}: faltam colunas ou lançamentos no leiaute da MSC.")
        dados = quadro[list(campos)].rename(columns=campos)
        dados["municipio"] = municipio
        dados["competencia"] = competencia
        dados["conta"] = dados["conta"].str.strip()
        dados["tipo"] = dados["tipo"].str.strip().str.lower().replace({
            "period_change": "movimento", "ending_balance": "saldo_final",
        })
        dados["natureza"] = dados["natureza"].str.strip().str.upper()
        dados = dados.loc[dados["tipo"].isin(["movimento", "saldo_final"])].copy()
        if dados.empty or not dados["natureza"].isin(["C", "D"]).all():
            raise ValueError(f"{nome}: os movimentos e saldos devem indicar crédito ou débito.")
        valores = dados["valor"].str.strip()
        if not valores.str.fullmatch(r"[0-9]+(?:[.,][0-9]{1,2})?").all():
            raise ValueError(f"{nome}: valor monetário fora do formato esperado.")
        partes = valores.str.replace(",", ".", regex=False).str.partition(".")
        centavos = partes[0].astype("int64") * 100 + partes[2].str.ljust(2, "0").astype("int64")
        dados["credito_liquido"] = centavos.where(dados["natureza"].eq("C"), -centavos)
        for sigla, complemento in {
            "NR": "receita", "ND": "despesa", "PO": "poder",
            "FR": "fonte", "CO": "codigo_acompanhamento",
            "AI": "ano_inscricao", "FS": "funcao_subfuncao",
        }.items():
            dados[complemento] = ""
            for coluna_tipo, coluna_valor in complementos:
                selecionados = quadro.loc[dados.index, coluna_tipo].str.strip().str.upper().eq(sigla)
                dados.loc[selecionados, complemento] = quadro.loc[selecionados.index[selecionados], coluna_valor].str.strip()
        quadros.append(dados)
    if not quadros:
        raise ValueError("Selecione pelo menos um CSV mensal da MSC.")
    return pd.concat(quadros, ignore_index=True)


def apurar_meses(lancamentos):
    resultados = []
    dimensoes_restos = ["municipio", "poder", "despesa", "fonte",
                       "codigo_acompanhamento", "funcao_subfuncao", "ano_inscricao"]
    inscricoes = lancamentos.loc[
        lancamentos["competencia"].dt.month.eq(12)
        & lancamentos["tipo"].eq("saldo_final")
        & lancamentos["conta"].str.startswith(("6221305", "6221306"))
    ].copy()
    inscricoes["ano_inscricao"] = inscricoes["competencia"].dt.year.astype(str)
    chaves_inscritas = pd.MultiIndex.from_frame(inscricoes[dimensoes_restos])
    for (municipio, competencia), quadro in lancamentos.groupby(["municipio", "competencia"]):
        conta = quadro["conta"].str
        receita = quadro["receita"].str
        despesa = quadro["despesa"].str
        poder = quadro["poder"]
        fonte = quadro["fonte"].str.slice(1, 4)
        acompanhamento = quadro["codigo_acompanhamento"]
        movimento = quadro["tipo"].eq("movimento")
        valor = quadro["credito_liquido"]

        receitas = movimento & conta.startswith(("6212", "62132", "62133", "62138", "62139"))
        correntes = receitas & receita.startswith(("11", "12", "13", "14", "15", "16", "17", "19"))
        previdencia = correntes & receita.startswith(("121501", "121502", "121503", "121550", "121551", "199903", "132104"))
        fundeb = movimento & conta.startswith("6213101")
        transferencias = correntes & receita.startswith("171")
        emendas = transferencias & (
            acompanhamento.isin(["3110", "3111"])
            | (acompanhamento.isin(["3120", "3121"]) & fonte.ne("604"))
        )
        agentes_receita = transferencias & fonte.eq("604")
        rcl = valor[correntes].sum() - valor[previdencia].sum() + valor[fundeb].sum()
        rcl_ajustada = rcl - valor[emendas | agentes_receita].sum()

        executivo = poder.isin(["10131", "10132"])
        elemento = despesa.slice(4, 6)
        grupo_pessoal = despesa.startswith("31")
        terceirizacao = despesa.startswith(("33909134", "33909234")) | (
            despesa.startswith("33") & elemento.eq("34")
        )
        pessoal = executivo & grupo_pessoal
        liquidado = movimento & conta.startswith(("6221303", "6221304", "6221307"))
        restos = quadro["tipo"].eq("saldo_final") & conta.startswith(("6221305", "6221306"))
        fora_orcamento = movimento & executivo & conta.startswith("86331") & quadro["natureza"].eq("C")
        terceirizacao_liquidada = liquidado & executivo & terceirizacao
        indireta = movimento & executivo & terceirizacao & conta.startswith("86332")
        # Se há controle específico, ele identifica a terceirização daquela competência.
        terceirizacao_computada = indireta if indireta.any() else terceirizacao_liquidada
        recursos_previdenciarios = fonte.isin(["800", "801", "803", "804"])
        vinculos_executivo = poder.eq("10131") | (
            poder.eq("10132") & acompanhamento.isin(["", "1111", "2111"])
        )
        indenizacoes = grupo_pessoal & elemento.eq("94") & vinculos_executivo & (
            ~fonte.isin(["800", "801", "803", "804", "604", "605"])
        )
        inativos = grupo_pessoal & vinculos_executivo & (
            (elemento.isin(["01", "03", "86", "91", "92", "94"]) & recursos_previdenciarios)
            | (elemento.isin(["01", "03"]) & fonte.eq("802"))
        )
        agentes = (grupo_pessoal | terceirizacao) & fonte.eq("604")
        # A natureza 91/92 sozinha não informa a competência de origem da despesa.
        exclusoes = indenizacoes | inativos | agentes
        base_liquidada = (liquidado & pessoal) | terceirizacao_computada
        bruta = valor[base_liquidada | fora_orcamento].sum()
        deducoes = valor[base_liquidada & exclusoes].sum()
        pessoal_restos = executivo & (grupo_pessoal | terceirizacao) & ~exclusoes
        restos_liquidos = valor[restos & pessoal_restos].sum()
        cancelamentos = movimento & conta.startswith("6319") & pessoal_restos
        cancelamentos &= quadro["ano_inscricao"].eq(str(competencia.year - 1))
        chaves_canceladas = pd.MultiIndex.from_frame(quadro.loc[cancelamentos, dimensoes_restos])
        vinculado = quadro.index[cancelamentos][chaves_canceladas.isin(chaves_inscritas)]
        resultados.append({
            "municipio": municipio, "competencia": competencia,
            "receitas_correntes": valor[correntes].sum(),
            "deducoes_receita": valor[previdencia].sum() - valor[fundeb].sum(),
            "rcl_mensal": rcl, "rcl_ajustada_mensal": rcl_ajustada,
            "pessoal_bruto": bruta, "deducoes_pessoal": deducoes,
            "terceirizacao": valor[terceirizacao_computada].sum(),
            "indenizacoes": valor[base_liquidada & indenizacoes].sum(),
            "inativos_vinculados": valor[base_liquidada & inativos].sum(),
            "agentes_vinculados": valor[base_liquidada & agentes].sum(),
            "pessoal_liquido": bruta - deducoes,
            "restos_dezembro": restos_liquidos if competencia.month == 12 else None,
            "cancelamentos_restos": valor.loc[vinculado].sum(),
            "cobertura_receita": correntes.any(),
            "cobertura_pessoal": (liquidado & pessoal).any(),
        })
    return pd.DataFrame(resultados)


def acumular_indicadores(apuracao):
    series = []
    for municipio, quadro in apuracao.groupby("municipio"):
        quadro = quadro.set_index("competencia").sort_index()
        meses = pd.period_range(quadro.index.min(), quadro.index.max(), freq="M")
        quadro = quadro.reindex(meses).rename_axis("competencia")
        janela = quadro[["rcl_mensal", "rcl_ajustada_mensal", "pessoal_liquido"]].copy()
        janela.loc[quadro["cobertura_receita"].ne(True), ["rcl_mensal", "rcl_ajustada_mensal"]] = float("nan")
        janela.loc[quadro["cobertura_pessoal"].ne(True), "pessoal_liquido"] = float("nan")
        acumulado = janela.rolling(12, min_periods=12).sum()
        quadro["rcl"] = acumulado["rcl_mensal"]
        quadro["rcl_ajustada"] = acumulado["rcl_ajustada_mensal"]
        cancelamentos = quadro["cancelamentos_restos"].groupby(quadro.index.year).cumsum()
        quadro["restos_inscritos"] = quadro["restos_dezembro"].ffill()
        quadro["restos_considerados"] = (
            quadro["restos_inscritos"] - cancelamentos.where(quadro.index.month != 12, 0)
        ).clip(lower=0)
        quadro["dtp"] = acumulado["pessoal_liquido"] + quadro["restos_considerados"]
        quadro["percentual"] = 100 * quadro["dtp"] / quadro["rcl_ajustada"].where(quadro["rcl_ajustada"] > 0)
        quadro["municipio"] = municipio
        colunas_monetarias = quadro.columns.difference([
            "municipio", "percentual", "cobertura_receita", "cobertura_pessoal",
        ])
        quadro[colunas_monetarias] = quadro[colunas_monetarias] / 100
        series.append(quadro.reset_index())
    return pd.concat(series, ignore_index=True)
