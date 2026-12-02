from logging import getLogger
from collections import defaultdict
from math import isfinite

import pandas as pd
import streamlit as tela

from .base_web import formatar_competencia


CORES = {"Receita": "#16858B", "Despesa": "#4772B3"}
LIMITES_EXECUTIVO = (("Alerta", 48.60, "#BB8500"), ("Prudencial", 51.30, "#C25B15"), ("Máximo", 54.00, "#BE3447"))
FONTE_LRF = "https://www.planalto.gov.br/ccivil_03/leis/lcp/lcp101.htm"


def limites_numericos(valores):
    validos = [float(valor) for valor in valores if pd.notna(valor) and isfinite(float(valor))]
    if not validos or not any(validos):
        return 0.0, 1.0
    minimo, maximo = min(validos), max(validos)
    return min(0.0, minimo * 1.1), max(0.0, maximo * 1.1)


def extremos_dos_tracos(figura, eixo):
    valores, pilhas = [], defaultdict(float)
    for traco in figura.data:
        if traco.visible is False or traco.visible == "legendonly":
            continue
        coordenadas = getattr(traco, eixo, None)
        if coordenadas is None:
            continue
        barras = traco.type == "bar" and eixo == ("x" if traco.orientation == "h" else "y")
        categorias = getattr(traco, "y" if eixo == "x" else "x", None)
        base = traco.base if barras else None
        for indice, valor in enumerate(coordenadas):
            if pd.isna(valor) or not isfinite(float(valor)):
                continue
            if base is not None:
                inicio = float(base if pd.api.types.is_scalar(base) else base[indice])
                valores.extend((inicio, inicio + float(valor)))
            else:
                valores.append(valor)
                if barras and figura.layout.barmode in ("stack", "relative") and categorias is not None:
                    chave = (categorias[indice], traco.offsetgroup, valor < 0)
                    pilhas[chave] += float(valor)
    for forma in figura.layout.shapes:
        if getattr(forma, f"{eixo}ref") in (None, eixo):
            valores.extend(float(item) for item in (getattr(forma, f"{eixo}0"), getattr(forma, f"{eixo}1"))
                           if pd.api.types.is_number(item))
    return [*valores, *pilhas.values()]


def enquadrar_grafico(figura, *, datas=None, eixo_numerico="y", identificador=""):
    minimo, maximo = limites_numericos(extremos_dos_tracos(figura, eixo_numerico))
    configuracao = dict(range=[minimo, maximo], minallowed=minimo, maxallowed=maximo,
                        autorangeoptions=dict(minallowed=minimo, maxallowed=maximo))
    (figura.update_xaxes if eixo_numerico == "x" else figura.update_yaxes)(**configuracao)
    if datas is not None and len(datas):
        inicio = pd.Timestamp(min(datas)) - pd.Timedelta(days=16)
        fim = pd.Timestamp(max(datas)) + pd.Timedelta(days=16)
        janela = [inicio.isoformat(), fim.isoformat()]
        figura.update_xaxes(type="date", range=janela, minallowed=janela[0], maxallowed=janela[1],
                            autorangeoptions=dict(minallowed=janela[0], maxallowed=janela[1]))
    figura.update_layout(uirevision=f"{identificador}|{figura.layout.xaxis.range}|{figura.layout.yaxis.range}")


def mostrar_grafico(figura, chave, nome_arquivo, **opcoes):
    tela.plotly_chart(figura, width="stretch", key=chave, config={
        "displaylogo": False, "scrollZoom": True, "doubleClick": "reset",
        "toImageButtonOptions": {"filename": nome_arquivo}, **opcoes,
    })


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


def carregar_plotly():
    try:
        import plotly.graph_objects as graficos
    except ImportError:
        getLogger(__name__).exception("Plotly indisponível. Confira requirements.txt.")
        return None
    return graficos


def exibir_limites(valor):
    tela.subheader("Limites de pessoal")
    tela.caption("Poder Executivo municipal · percentual da RCL ajustada acumulada em 12 meses")
    if pd.isna(valor):
        tela.info("O monitoramento fica disponível quando a apuração de 12 meses estiver completa.")
        return
    graficos = carregar_plotly()
    if graficos is None:
        tela.caption(f"Comprometimento atual: {percentual(valor)}. Faixa visual indisponível enquanto o Plotly não estiver instalado.")
    else:
        desenhar_faixa(graficos, valor)
    colunas = tela.columns(3)
    for coluna, (nome, limite, _) in zip(colunas, LIMITES_EXECUTIVO):
        distancia = limite - valor
        descricao = "no limite" if abs(distancia) < 0.005 else f"{formatar(abs(distancia))} p.p. {'abaixo' if distancia > 0 else 'acima'}"
        coluna.metric(nome, percentual(limite), descricao, delta_color="off")
    tela.caption(f"[LRF, arts. 20, 22 e 59]({FONTE_LRF})")


def desenhar_faixa(graficos, valor):
    figura = preparar_faixa(graficos, valor)
    mostrar_grafico(figura, "faixa_lrf", "limites_de_pessoal", displayModeBar=False, scrollZoom=False)


@tela.cache_data(max_entries=32, show_spinner=False)
def preparar_faixa(_graficos, valor):
    graficos = _graficos
    extremos = [min(0, valor), 48.6, 51.3, 54.0, max(60, valor * 1.04)]
    faixas = ["Abaixo do alerta", "Faixa de alerta", "Faixa prudencial", "Acima do máximo"]
    cores = ["#2B885B", "#DCB648", "#D37338", "#BE3447"]
    figura = graficos.Figure()
    for esquerda, direita, faixa, cor in zip(extremos, extremos[1:], faixas, cores):
        figura.add_bar(x=[direita - esquerda], y=["Pessoal"], base=[esquerda], orientation="h",
                       width=0.5, marker_color=cor, name=faixa,
                       hovertemplate=f"{faixa}<extra></extra>", showlegend=False)
    figura.add_vline(x=valor, line_width=3, line_color="#164E63")
    figura.add_scatter(x=[valor], y=["Pessoal"], mode="markers",
                       marker=dict(size=12, color="#164E63", line=dict(color="white", width=2)),
                       text=[percentual(valor)], hovertemplate="%{text}<extra>Atual</extra>", showlegend=False)
    figura.update_xaxes(ticksuffix="%", showgrid=False)
    figura.update_yaxes(visible=False, fixedrange=True)
    figura.update_layout(barmode="overlay", height=100, margin=dict(l=8, r=8, t=8, b=28))
    enquadrar_grafico(figura, eixo_numerico="x", identificador=f"faixa-{valor}")
    return figura


def exibir_evolucao(dados, competencia, municipio=None):
    dados = dados.sort_index()
    datas = [mes.to_timestamp().date() for mes in dados.index]
    if len(datas) > 1:
        inicio, fim = tela.slider("Período exibido", min_value=datas[0], max_value=datas[-1],
                                  value=(datas[0], datas[-1]), format="MM/YYYY")
        dados = dados.loc[pd.Period(inicio, freq="M"):pd.Period(fim, freq="M")]
    graficos = carregar_plotly()
    modos = ("Evolução mensal", "Acumulado em 12 meses", "Comprometimento mensal", "Monitoramento da LRF")
    if graficos is None:
        tela.caption("Exibindo a série em tabela enquanto o Plotly não estiver instalado.")
        series = {
            "Evolução mensal": {"RCL": dados["rcl_mensal"], "DLP": dados["pessoal_liquido"]},
            "Acumulado em 12 meses": {"RCL": dados["rcl"], "DTP": dados["dtp"]},
            "Comprometimento mensal": {"Percentual mensal": relacao_mensal(dados)},
            "Monitoramento da LRF": {"Percentual acumulado": dados["percentual"]},
        }
        tabela = pd.concat({modo: pd.DataFrame(serie) for modo, serie in series.items()}, axis=1)
        tabela.columns = [" · ".join(coluna) for coluna in tabela.columns]
        tabela.index = tabela.index.map(formatar_competencia)
        tela.dataframe(tabela.rename_axis("Competência"), width="stretch")
        return
    for inicio in (0, 2):
        for coluna, modo in zip(tela.columns(2), modos[inicio:inicio + 2]):
            with coluna.container(border=True):
                tela.markdown(f"**{modo}**")
                desenhar_evolucao(graficos, dados, competencia, municipio, modo)


def desenhar_evolucao(graficos, dados, competencia, municipio, modo):
    figura = preparar_evolucao(graficos, dados, competencia, municipio, modo)
    if figura is None:
        tela.info("Não há valores para esta série no período selecionado.")
        return
    if modo == "Comprometimento mensal":
        tela.caption("Despesa líquida com pessoal do mês dividida pela RCL do mesmo mês. Relação descritiva mensal.")
    slug = modo.lower().replace(" ", "_")
    mostrar_grafico(figura, f"evolucao_{slug}", f"evolucao_{slug}")


@tela.cache_data(max_entries=64, show_spinner=False)
def preparar_evolucao(_graficos, dados, competencia, municipio, modo):
    figura = _graficos.Figure()
    if modo in ("Comprometimento mensal", "Monitoramento da LRF"):
        serie = relacao_mensal(dados) if modo == "Comprometimento mensal" else dados["percentual"]
        if not serie.notna().any():
            return None
        indices_validos = serie.index[serie.notna()]
        serie = serie.loc[indices_validos.min():indices_validos.max()]
        x = serie.index.to_timestamp()
        figura.add_scatter(x=x, y=serie, name=modo, mode="lines+markers", line=dict(color=CORES["Despesa"], width=3),
                           customdata=serie.map(percentual), hovertemplate="%{customdata}<extra>%{fullData.name}</extra>")
        if modo == "Monitoramento da LRF":
            for nome, limite, cor in LIMITES_EXECUTIVO:
                figura.add_scatter(x=x, y=[limite] * len(x), name=f"{nome} · {percentual(limite)}",
                                   mode="lines", line=dict(color=cor, dash="dash"))
        figura.update_yaxes(title="Percentual", ticksuffix="%")
    else:
        mensal = modo == "Evolução mensal"
        receita, despesa = ("rcl_mensal", "pessoal_liquido") if mensal else ("rcl", "dtp")
        if not dados[[receita, despesa]].notna().any().any():
            return None
        indices_validos = dados.index[dados[[receita, despesa]].notna().any(axis=1)]
        dados = dados.loc[indices_validos.min():indices_validos.max()]
        x = dados.index.to_timestamp()
        figura.add_bar(x=x, y=dados[despesa] / 1_000_000, name="Despesa Líquida com Pessoal (DLP)" if mensal else "Despesa Total com Pessoal (DTP)",
                       marker_color=CORES["Despesa"], customdata=dados[despesa].map(moeda),
                       hovertemplate="%{customdata}<extra>%{fullData.name}</extra>")
        figura.add_scatter(x=x, y=dados[receita] / 1_000_000, name="Receita Corrente Líquida (RCL)",
                           mode="lines+markers", line=dict(color=CORES["Receita"], width=3),
                           customdata=dados[receita].map(moeda), hovertemplate="%{customdata}<extra>%{fullData.name}</extra>")
        figura.update_yaxes(title="R$ milhões")
    if indices_validos.min() <= competencia <= indices_validos.max():
        figura.add_vline(x=competencia.to_timestamp().to_pydatetime(), line_dash="dot", line_color="#8795A9")
    rotulos_meses = {mes.strftime("%b/%y"): formatar_competencia(mes) for mes in dados.index}
    figura.update_xaxes(tickformat="%b/%y", hoverformat="%m/%y", labelalias=rotulos_meses, title=None)
    figura.update_layout(height=285, hovermode="x unified", margin=dict(l=8, r=8, t=8, b=8),
                         legend=dict(orientation="h", y=-0.20, font=dict(size=10)), bargap=0.36)
    enquadrar_grafico(figura, datas=x, identificador=f"{municipio}-{competencia}-{modo}")
    return figura
