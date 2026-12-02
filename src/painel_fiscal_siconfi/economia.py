from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import requests
import streamlit as tela

from .base_web import formatar_competencia
from .visualizacao import (
    CORES_CONTABEIS, carregar_plotly, rotular_pontos, enquadrar_grafico, mostrar_grafico, moeda, percentual, unidade_monetaria,
)

SERIES = {"IPCA": 433, "INPC": 188, "IGP-M": 189, "Selic": 4390}
CORES = {"RCL": CORES_CONTABEIS["rcl_mensal"], "DTP": CORES_CONTABEIS["dtp"],
         "IPCA": "#A27123", "INPC": "#8759AB", "IGP-M": "#357F53", "Selic": "#8759AB", "Margem legal": CORES_CONTABEIS["rcl_ajustada"]}


def buscar_serie(item, inicio, fim):
    nome, codigo = item
    try:
        resposta = requests.get(
            f"https://api.bcb.gov.br/dados/serie/bcdata.sgs.{codigo}/dados",
            params={"formato": "json", "dataInicial": inicio, "dataFinal": fim},
            timeout=(3, 5),
        )
        resposta.raise_for_status()
        linhas = resposta.json()
        return pd.Series(
            {pd.Period(pd.to_datetime(linha["data"], format="%d/%m/%Y"), "M"): float(linha["valor"])
             for linha in linhas}, name=nome, dtype=float,
        )
    except (requests.RequestException, ValueError, TypeError, KeyError):
        return pd.Series(name=nome, dtype=float)


@tela.cache_data(ttl=3600, max_entries=4, show_spinner=False)
def consultar_sgs(ano_inicial, fim):
    # Consultas independentes. Uma falha não bloqueia as demais séries.
    with ThreadPoolExecutor(max_workers=len(SERIES)) as executor:
        series = list(executor.map(lambda item: buscar_serie(item, f"01/01/{ano_inicial}", fim), SERIES.items()))
    return pd.concat(series, axis=1).sort_index()


def fator_precos(taxas, base):
    fatores = 1 + taxas.div(100)
    fatores = fatores.where(fatores.gt(0))
    posteriores = fatores.loc[fatores.index > base].cumprod(skipna=False)
    anteriores = fatores.loc[:base].iloc[::-1].cumprod(skipna=False).shift(1).iloc[::-1]
    anteriores = 1 / anteriores.loc[anteriores.index < base]
    valor_base = pd.Series({base: 1.0})
    if pd.isna(fatores.get(base)):
        return fatores * float("nan")
    return pd.concat([anteriores, valor_base, posteriores]).reindex(taxas.index).where(fatores.notna())


@tela.cache_data(max_entries=24, show_spinner=False)
def preparar_economia(dados, taxas, indice, base):
    meses = pd.period_range(dados.index.min(), dados.index.max(), freq="M")
    dados = dados.reindex(meses)
    taxas = taxas.reindex(meses)
    precos = pd.DataFrame({nome: fator_precos(taxas[nome], base) for nome in SERIES if nome != "Selic"})
    nominais = dados[["rcl", "dtp"]].rename(columns={"rcl": "RCL", "dtp": "DTP"})
    reais = pd.DataFrame({
        "RCL": (dados["rcl_mensal"] / precos[indice]).rolling(12, min_periods=12).sum(),
        "DTP": (dados["pessoal_liquido"] / precos[indice]).rolling(12, min_periods=12).sum()
        + dados["restos_considerados"] / precos[indice],
    }).where(nominais.notna())
    base_nominal = nominais.loc[base]
    relativo = nominais.div(base_nominal.where(base_nominal.ne(0)))
    base_cem = pd.concat([relativo, precos], axis=1) * 100
    return base_cem, relativo - 1, precos[indice] - 1, reais, nominais


@tela.cache_data(max_entries=48, show_spinner=False)
def figura_economica(series, titulo, modo, referencia=None, competencia=None, nominais=None, reais=None):
    grafico = carregar_plotly()
    series = series.dropna(how="all")
    if grafico is None or series.empty:
        return None
    figura = grafico.Figure()
    meses = pd.period_range(series.index.min(), series.index.max(), freq="M")
    datas = meses.to_timestamp()
    monetario = modo == "monetario"
    divisor, unidade = unidade_monetaria(series.to_numpy().ravel()) if monetario else (1, "")
    for nome, valores in series.reindex(meses).items():
        if valores.notna().any():
            rotulos = valores.map(moeda if monetario else percentual if modo != "base" else lambda v: f"{v:.2f}".replace(".", ","))
            parametros = dict(x=datas, y=valores/divisor, name=nome,
                              customdata=list(zip(map(formatar_competencia, meses), rotulos)),
                              hovertemplate="%{customdata[0]} · %{customdata[1]}<extra>%{fullData.name}</extra>")
            if nominais is not None and nome in nominais:
                parametros["customdata"] = list(zip(map(formatar_competencia, meses), rotulos,
                    nominais[nome].reindex(meses).map(moeda), (reais[nome].reindex(meses)*100).map(percentual)))
                parametros["hovertemplate"] = "%{customdata[0]} · %{customdata[1]}<br>Nominal %{customdata[2]}<br>Crescimento real %{customdata[3]}<extra>%{fullData.name}</extra>"
            if modo == "variacao" and nome in ("RCL", "DTP"):
                figura.add_bar(**parametros, marker_color=CORES[nome])
            else:
                figura.add_scatter(**parametros, mode="lines+markers", connectgaps=False,
                                   marker=dict(size=7), line=dict(color=CORES[nome], width=3.25 if nome == referencia or monetario else 2,
                                             dash="solid" if nome == referencia or monetario else "dot"))
    if monetario and len(series.columns) == 1:
        rotular_pontos(figura, datas, (series.iloc[:, 0].reindex(meses)/divisor).tolist(), competencia,
                       lambda valor: moeda(valor*divisor, True))
    if modo == "variacao" and referencia in series:
        rotular_pontos(figura, datas, series[referencia].reindex(meses).tolist(), competencia, percentual)
    figura.update_layout(title=titulo, height=335, barmode="group", hovermode="x unified",
                         margin=dict(l=8, r=8, t=52, b=52))
    figura.update_yaxes(title=f"R$ {unidade}".rstrip() if monetario else None,
                        ticksuffix="%" if modo in ("variacao", "taxa") else "")
    if modo == "variacao" or "Margem legal" in series:
        figura.add_hline(y=0, line_color="#8795A9", line_width=1)
    if competencia in meses:
        figura.add_vline(x=competencia.to_timestamp(), line_color="#8795A9", line_dash="dot")
    enquadrar_grafico(figura, datas=datas, identificador=f"{titulo}-{referencia}", incluir_zero=modo == "variacao")
    return figura


def exibir_margem(dados, competencia):
    margem = (dados["rcl_ajustada"] * .54 - dados["dtp"]).rename("Margem legal")
    figura = figura_economica(margem.to_frame(), "Margem até o limite máximo · 12 meses",
                              "monetario", competencia=competencia)
    if figura is not None:
        mostrar_grafico(figura, "economia_margem", "economia_margem")
        tela.caption("54% da RCL ajustada menos a DTP, ambas nominais. Margem negativa indica excesso.")


def exibir_economia(dados, competencia, municipio):
    if not dados[["rcl", "dtp"]].notna().any().any():
        return
    fim = pd.Timestamp.now(tz="America/Sao_Paulo").normalize().strftime("%d/%m/%Y")
    taxas = consultar_sgs(min(2018, dados.index.min().year), fim)
    if taxas.empty:
        tela.caption("Séries do Banco Central temporariamente indisponíveis.")
        exibir_margem(dados, competencia)
        return
    opcoes = dados.index[dados[["rcl", "dtp"]].notna().any(axis=1)]
    esquerda, direita = tela.columns(2)
    indices = [nome for nome in ("IPCA", "INPC", "IGP-M") if taxas[nome].notna().any()]
    if not indices:
        tela.caption("Nenhum índice de inflação retornou observações.")
        exibir_margem(dados, competencia)
        return
    indice = esquerda.selectbox("Índice inflacionário", indices)
    base = direita.selectbox("Competência-base", sorted(opcoes), format_func=formatar_competencia, key=f"base_economica_{municipio}")
    base_cem, nominal, inflacao, reais, nominais = preparar_economia(dados, taxas, indice, base)
    real = (1 + nominal).div(1 + inflacao, axis=0) - 1
    recorte = base_cem.loc[base:]
    if recorte.notna().any().any():
        tela.caption(f"Base {formatar_competencia(base)} · gráfico até {formatar_competencia(recorte.dropna(how='all').index[-1])}. "
                     f"Indicadores de {formatar_competencia(base)} a {formatar_competencia(competencia)} · referência {indice}.")
    extras = tela.multiselect("Linhas de inflação adicionais", [nome for nome in indices if nome != indice],
                              default=["INPC"] if indice == "IPCA" and "INPC" in indices else [],
                              key=f"indices_{indice}")
    recorte = recorte[["RCL", "DTP", indice, *extras]]
    formato = tela.radio("Escala da comparação", ["Variação acumulada (%)", "Base 100"], horizontal=True)
    comparativo = recorte if formato == "Base 100" else recorte - 100
    figura = figura_economica(comparativo.round(10), formato, "base" if formato == "Base 100" else "variacao",
                              indice, competencia, nominais, real)
    if figura is not None:
        mostrar_grafico(figura, "economia_base", "economia_variacao")
    inflacao_atual = inflacao.loc[competencia] * 100
    for coluna, nome in zip(tela.columns(3), ("RCL", "DTP", indice)):
        tema = {"RCL": "receita", "DTP": "despesa"}.get(nome, "ranking")
        coluna.container(key=f"cartao_{tema}_nominal_{nome}").metric(
            f"{nome} · nominal" if nome != indice else f"{indice} acumulado",
            percentual(nominal.at[competencia, nome] * 100 if nome != indice else inflacao_atual))
    leituras = []
    for coluna, nome in zip(tela.columns(2), ("RCL", "DTP")):
        crescimento = real.at[competencia, nome] * 100
        diferenca = nominal.at[competencia, nome] * 100 - inflacao_atual
        tema = "receita" if nome == "RCL" else "despesa"
        coluna.container(key=f"cartao_{tema}_real").metric(f"{nome} · crescimento real", percentual(crescimento))
        if pd.notna(diferenca):
            coluna.caption(f"Diferença ante a inflação · {diferenca:+.2f} p.p.".replace(".", ",", 1))
            if abs(diferenca) >= 0.005:
                leituras.append(f"A {nome} variou {'acima' if diferenca > 0 else 'abaixo'} da inflação.")
    if (real.at[competencia, "DTP"] - real.at[competencia, "RCL"]) >= 0.00005:
        leituras.append("A variação real da DTP superou a da RCL.")
    if leituras:
        tela.caption(" ".join(leituras))
    exibir_margem(dados, competencia)
    with tela.expander("Valores nominais e reais · 12 meses"):
        quadro = pd.concat({"Nominal": nominais, f"Real · {indice}": reais}, axis=1)
        quadro.columns = [" · ".join(coluna) for coluna in quadro.columns]
        quadro.index = quadro.index.map(formatar_competencia)
        tela.dataframe(quadro.map(moeda), width="stretch")
    mensais = {nome: taxas.loc[:competencia, nome].dropna() for nome in ("IPCA", "INPC", "Selic")}
    if any(not serie.empty for serie in mensais.values()):
        with tela.expander("Resumo econômico · taxas mensais"):
            for coluna, (nome, serie) in zip(tela.columns(3), mensais.items()):
                if not serie.empty:
                    coluna.metric(f"{nome} · {formatar_competencia(serie.index[-1])}", percentual(serie.iloc[-1]))
            tela.caption("IPCA e INPC são variações mensais de preços. Selic é a taxa de juros acumulada no mês.")
    with tela.expander("Método e fonte econômica"):
        tela.caption("As correções usam juros compostos e preços da competência-base. As parcelas mensais são corrigidas antes da soma em 12 meses. O saldo líquido de restos a pagar é corrigido na competência em que é informado. A Selic é contextual. Lacunas no índice interrompem a correção.")
        tela.link_button("Banco Central · Séries Temporais", "https://dadosabertos.bcb.gov.br/")
