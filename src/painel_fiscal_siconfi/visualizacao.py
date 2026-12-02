import pandas as pd
import plotly.graph_objects as go
import streamlit as tela


CORES = {"Receita": "#16858B", "Despesa": "#4772B3"}
LIMITES_EXECUTIVO = (("Alerta", 48.60, "#BB8500"), ("Prudencial", 51.30, "#C25B15"), ("Máximo", 54.00, "#BE3447"))
FONTE_LRF = "https://www.planalto.gov.br/ccivil_03/leis/lcp/lcp101.htm"


def formatar(valor):
    return f"{valor:,.2f}".translate(str.maketrans(",.", ".,"))


def moeda(valor, resumida=False):
    if pd.isna(valor):
        return "Indisponível"
    return f"R$ {formatar(valor / 1_000_000)} mi" if resumida else f"R$ {formatar(valor)}"


def percentual(valor):
    return "Indisponível" if pd.isna(valor) else f"{formatar(valor)}%"


def relacao_mensal(dados):
    receita = dados["rcl_mensal"]
    return 100 * dados["pessoal_liquido"] / receita.where(receita > 0)


def exibir_limites(valor):
    tela.subheader("Limites de pessoal")
    tela.caption("Poder Executivo municipal · percentual da RCL ajustada acumulada em 12 meses")
    if pd.isna(valor):
        tela.info("O monitoramento fica disponível quando a apuração de 12 meses estiver completa.")
        return
    extremos = [min(0, valor), 48.6, 51.3, 54.0, max(60, valor * 1.04)]
    faixas = ["Abaixo do alerta", "Faixa de alerta", "Faixa prudencial", "Acima do máximo"]
    cores = ["#2B885B", "#DCB648", "#D37338", "#BE3447"]
    figura = go.Figure()
    for esquerda, direita, faixa, cor in zip(extremos, extremos[1:], faixas, cores):
        figura.add_bar(x=[direita - esquerda], y=["Pessoal"], base=[esquerda], orientation="h",
                       width=0.5, marker_color=cor, name=faixa,
                       hovertemplate=f"{faixa}<extra></extra>", showlegend=False)
    figura.add_vline(x=valor, line_width=3, line_color="#164E63")
    figura.add_scatter(x=[valor], y=["Pessoal"], mode="markers",
                       marker=dict(size=12, color="#164E63", line=dict(color="white", width=2)),
                       text=[percentual(valor)], hovertemplate="%{text}<extra>Atual</extra>", showlegend=False)
    figura.update_xaxes(ticksuffix="%", range=[extremos[0], extremos[-1]], fixedrange=True, showgrid=False)
    figura.update_yaxes(visible=False, fixedrange=True)
    figura.update_layout(barmode="overlay", height=100, margin=dict(l=8, r=8, t=8, b=28))
    tela.plotly_chart(figura, width="stretch", config={"displayModeBar": False}, key="faixa_lrf")
    colunas = tela.columns(3)
    for coluna, (nome, limite, _) in zip(colunas, LIMITES_EXECUTIVO):
        distancia = limite - valor
        descricao = "no limite" if abs(distancia) < 0.005 else f"{formatar(abs(distancia))} p.p. {'abaixo' if distancia > 0 else 'acima'}"
        coluna.metric(nome, percentual(limite), descricao, delta_color="off")
    tela.caption(f"[LRF, arts. 20, 22 e 59]({FONTE_LRF})")


def exibir_evolucao(dados, competencia):
    tela.subheader("Evolução histórica")
    modo = tela.segmented_control("Série", ["Mensal", "Acumulado em 12 meses", "Comprometimento mensal",
                                          "Monitoramento da LRF"], default="Mensal") or "Mensal"
    dados = dados.sort_index()
    datas = [mes.to_timestamp().date() for mes in dados.index]
    if len(datas) > 1:
        inicio, fim = tela.slider("Período exibido", min_value=datas[0], max_value=datas[-1],
                                  value=(datas[0], datas[-1]), format="MM/YYYY")
        dados = dados.loc[pd.Period(inicio, freq="M"):pd.Period(fim, freq="M")]
    figura = go.Figure()
    x = dados.index.to_timestamp()
    if modo in ("Comprometimento mensal", "Monitoramento da LRF"):
        serie = relacao_mensal(dados) if modo == "Comprometimento mensal" else dados["percentual"]
        if not serie.notna().any():
            tela.info("Não há valores para esta série no período selecionado.")
            return
        figura.add_scatter(x=x, y=serie, name=modo, mode="lines+markers", line=dict(color=CORES["Despesa"], width=3),
                           customdata=serie.map(percentual), hovertemplate="%{customdata}<extra>%{fullData.name}</extra>")
        if modo == "Monitoramento da LRF":
            for nome, limite, cor in LIMITES_EXECUTIVO:
                figura.add_scatter(x=x, y=[limite] * len(x), name=f"{nome} · {percentual(limite)}",
                                   mode="lines", line=dict(color=cor, dash="dash"))
        else:
            tela.caption("Despesa líquida com pessoal do mês dividida pela RCL do mesmo mês. Relação descritiva mensal.")
        figura.update_yaxes(title="Percentual", ticksuffix="%")
    else:
        mensal = modo == "Mensal"
        receita, despesa = ("rcl_mensal", "pessoal_liquido") if mensal else ("rcl", "dtp")
        if not dados[[receita, despesa]].notna().any().any():
            tela.info("Não há valores para esta série no período selecionado.")
            return
        figura.add_bar(x=x, y=dados[despesa] / 1_000_000, name="Despesa Líquida com Pessoal (DLP)" if mensal else "Despesa Total com Pessoal (DTP)",
                       marker_color=CORES["Despesa"], customdata=dados[despesa].map(moeda),
                       hovertemplate="%{customdata}<extra>%{fullData.name}</extra>")
        figura.add_scatter(x=x, y=dados[receita] / 1_000_000, name="Receita Corrente Líquida (RCL)",
                           mode="lines+markers", line=dict(color=CORES["Receita"], width=3),
                           customdata=dados[receita].map(moeda), hovertemplate="%{customdata}<extra>%{fullData.name}</extra>")
        figura.update_yaxes(title="R$ milhões")
    if competencia in dados.index:
        figura.add_vline(x=competencia.to_timestamp().to_pydatetime(), line_dash="dot", line_color="#8795A9")
    figura.update_xaxes(tickformat="%m/%y", hoverformat="%m/%Y", title=None)
    figura.update_layout(height=460, hovermode="x unified", margin=dict(l=8, r=8, t=28, b=8),
                         legend=dict(orientation="h", y=1.1), bargap=0.36)
    tela.plotly_chart(figura, width="stretch", config={"displaylogo": False, "scrollZoom": True,
                       "toImageButtonOptions": {"filename": "evolucao_fiscal"}}, key="evolucao_fiscal")
