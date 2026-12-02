from logging import getLogger
from collections import defaultdict
from math import isfinite

import pandas as pd
import streamlit as tela

from .base_web import formatar_competencia


CORES_CONTABEIS = {
    "receitas_correntes": "#16858B", "rcl_mensal": "#55A89E", "pessoal_bruto": "#4772B3",
    "pessoal_liquido": "#7C9FD1", "deducoes_receita": "#D98B79",
    "deducoes_pessoal": "#BE5260", "restos_considerados": "#C69A45",
    "rcl_ajustada": "#116B65", "dtp": "#315D9B",
}
LIMITES_EXECUTIVO = (("Alerta", 48.60, "#BB8500"), ("Prudencial", 51.30, "#C25B15"), ("Máximo", 54.00, "#BE3447"))
FONTE_LRF = "https://www.planalto.gov.br/ccivil_03/leis/lcp/lcp101.htm"


def limites_numericos(valores, incluir_zero=True):
    validos = [float(valor) for valor in valores if pd.notna(valor) and isfinite(float(valor))]
    if not validos or not any(validos):
        return 0.0, 1.0
    minimo, maximo = min(validos), max(validos)
    margem = (maximo - minimo) * 0.09 or max(abs(maximo) * 0.05, 0.5)
    if incluir_zero:
        return (minimo - margem if minimo < 0 else 0.0, maximo + margem if maximo > 0 else 0.0)
    return minimo - margem, maximo + margem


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


def enquadrar_grafico(figura, *, datas=None, eixo_numerico="y", identificador="", extremos=(), incluir_zero=True):
    minimo, maximo = limites_numericos([*extremos_dos_tracos(figura, eixo_numerico), *extremos], incluir_zero)
    configuracao = dict(range=[minimo, maximo], minallowed=minimo, maxallowed=maximo,
                        autorangeoptions=dict(minallowed=minimo, maxallowed=maximo))
    (figura.update_xaxes if eixo_numerico == "x" else figura.update_yaxes)(**configuracao)
    if datas is not None and len(datas):
        inicio = pd.Timestamp(min(datas)) - pd.Timedelta(days=16)
        fim = pd.Timestamp(max(datas)) + pd.Timedelta(days=16)
        janela = [inicio.isoformat(), fim.isoformat()]
        meses = pd.DatetimeIndex(datas).to_period("M").unique()
        passo = max(1, (len(meses) + 5) // 6)
        marcas = meses[::passo]
        figura.update_xaxes(tickmode="array", tickvals=marcas.to_timestamp(),
                            ticktext=[formatar_competencia(mes) for mes in marcas])
        figura.update_xaxes(type="date", range=janela, minallowed=janela[0], maxallowed=janela[1],
                            autorangeoptions=dict(minallowed=janela[0], maxallowed=janela[1]))
    figura.update_layout(uirevision=f"{identificador}|{figura.layout.xaxis.range}|{figura.layout.yaxis.range}")


def mostrar_grafico(figura, chave, nome_arquivo, **opcoes):
    figura.update_layout(separators=",.", font=dict(family="system-ui, sans-serif"),
                         legend=dict(orientation="h"), hoverlabel=dict(namelength=-1))
    figura.update_xaxes(showgrid=False, zeroline=False)
    figura.update_xaxes(tickformat=",.2~f", selector={"type": "linear"})
    figura.update_yaxes(tickformat=",.2~f", gridcolor="rgba(128, 145, 162, 0.16)", zeroline=False)
    tela.plotly_chart(figura, width="stretch", key=chave, config={
        "displaylogo": False, "scrollZoom": True, "doubleClick": "reset",
        "toImageButtonOptions": {"filename": nome_arquivo}, **opcoes,
    })


def formatar(valor):
    return f"{valor:,.2f}".translate(str.maketrans(",.", ".,"))


def unidade_monetaria(valores):
    maior = max((abs(valor) for valor in valores if pd.notna(valor)), default=0)
    for divisor, unidade in ((1e9, "bi"), (1e6, "mi"), (1e3, "mil")):
        if maior >= divisor:
            return divisor, unidade
    return 1, ""


def moeda(valor, resumida=False):
    if pd.isna(valor):
        return "Indisponível"
    divisor, unidade = unidade_monetaria([valor]) if resumida else (1, "")
    return f"R$ {formatar(valor / divisor)} {unidade}".rstrip()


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


@tela.cache_data(max_entries=32, show_spinner=False)
def figura_lrf(serie, competencia, municipio):
    graficos = carregar_plotly()
    if graficos is None:
        return None
    validas = serie.dropna()
    if validas.empty:
        return None
    serie = serie.reindex(pd.period_range(validas.index.min(), validas.index.max(), freq="M"))
    datas = serie.index.to_timestamp()
    figura = graficos.Figure()
    inferior, superior = limites_numericos([*validas, *(v for _, v, _ in LIMITES_EXECUTIVO)], False)
    faixas = (inferior, *(v for _, v, _ in LIMITES_EXECUTIVO), superior)
    for baixo, alto, cor in zip(faixas, faixas[1:], ("#34A975", "#DCB648", "#D37338", "#BE3447")):
        figura.add_hrect(y0=baixo, y1=alto, fillcolor=cor, opacity=0.07, line_width=0, layer="below")
    for nome, limite, cor in LIMITES_EXECUTIVO:
        figura.add_hline(y=limite, line_color=cor, line_dash="dot", line_width=1)
        figura.add_annotation(xref="paper", x=1, y=limite, xanchor="left", xshift=5, showarrow=False,
                              text=f"{nome} {percentual(limite)}", font=dict(size=10))
    figura.add_scatter(x=datas, y=serie, mode="lines+markers", connectgaps=False,
                       line=dict(color=CORES_CONTABEIS["receitas_correntes"], width=3),
                       customdata=[formatar_competencia(mes) for mes in serie.index],
                       hovertemplate="%{customdata} · %{y:.2f}%<extra>Apurado</extra>")
    if competencia in validas.index:
        atual = validas.at[competencia]
        figura.add_vline(x=competencia.to_timestamp(), line_dash="dot", line_color="#8795A9")
        figura.add_scatter(x=[competencia.to_timestamp()], y=[atual], mode="markers",
                           marker=dict(size=12, color=CORES_CONTABEIS["rcl_ajustada"]),
                           hovertemplate=f"{formatar_competencia(competencia)} · {percentual(atual)}<extra></extra>")
        figura.add_annotation(x=competencia.to_timestamp(), y=atual, yshift=14, showarrow=False,
                              text=percentual(atual), xanchor="right" if competencia == validas.index[-1] else "auto")
    figura.update_layout(height=350, showlegend=False, margin=dict(l=8, r=115, t=22, b=35))
    figura.update_yaxes(ticksuffix="%", title="DTP / RCL ajustada")
    enquadrar_grafico(figura, datas=datas, identificador=f"lrf-{municipio}-{competencia}", incluir_zero=False)
    # As faixas já foram construídas com a margem calculada.
    figura.update_yaxes(range=[inferior, superior], minallowed=inferior, maxallowed=superior,
                        autorangeoptions=dict(minallowed=inferior, maxallowed=superior))
    return figura


def exibir_monitoramento(dados, competencia, municipio, interpretacao):
    serie = dados["percentual"]
    if not serie.notna().any():
        return
    figura = figura_lrf(serie, competencia, municipio)
    if figura is not None:
        mostrar_grafico(figura, "monitoramento_lrf", "monitoramento_lrf")
    atual = serie.at[competencia]
    if pd.notna(atual):
        tela.write(interpretacao)
        receita = dados.at[competencia, "rcl_ajustada"]
        despesa = dados.at[competencia, "dtp"]
        for coluna, (nome, limite, _) in zip(tela.columns(3), LIMITES_EXECUTIVO):
            margem = receita * limite / 100 - despesa
            coluna.metric(f"{nome} · {percentual(limite)}", moeda(margem, True),
                          f"{formatar(limite - atual)} p.p.", delta_color="off", help=moeda(margem))
        variacoes = [f"{rotulo} {formatar(atual - serie.get(mes))} p.p."
                     for rotulo, mes in (("Ante a competência anterior", competencia - 1),
                                         ("Ante o mesmo mês do ano anterior", competencia - 12))
                     if pd.notna(serie.get(mes))]
        if variacoes:
            tela.caption(" · ".join(variacoes))
        tela.caption("Margem negativa indica que o limite correspondente foi ultrapassado.")
    tela.caption(f"Poder Executivo municipal · valores nominais em 12 meses · [LRF, arts. 20, 22 e 59]({FONTE_LRF})")


@tela.cache_data(max_entries=32, show_spinner=False)
def figuras_composicao(valores, passos, cores=None):
    graficos = carregar_plotly()
    if graficos is None:
        return []
    figuras = []
    if not valores.empty:
        valores = valores.sort_values()
        divisor, unidade = unidade_monetaria(valores)
        figura = graficos.Figure(graficos.Bar(x=valores / divisor, y=valores.index, orientation="h",
                                 marker_color=[(cores or {}).get(nome, "#4772B3") for nome in valores.index],
                                 customdata=valores.map(moeda), hovertemplate="%{y}: %{customdata}<extra></extra>"))
        figura.update_layout(title="Componentes e subtotais da competência", height=350,
                             margin=dict(l=12, r=12, t=50, b=30))
        figura.update_xaxes(title=f"R$ {unidade}".rstrip(), tickformat=",.2~f")
        enquadrar_grafico(figura, eixo_numerico="x", identificador="composicao")
        figuras.append(("componentes", figura))
    for chave, titulo, rotulos, parcelas, paleta in passos:
        if not all(pd.notna(v) for v in parcelas):
            continue
        centavos = [round(v * 100) for v in parcelas]
        if sum(centavos[:-1]) != centavos[-1]:
            continue
        saldos = pd.Series(centavos[:-1]).cumsum().tolist()
        divisor, unidade = unidade_monetaria(v / 100 for v in [*saldos, centavos[-1]])
        escala = 100 * divisor
        bases = [0, *saldos[:-1], 0]
        posicoes = list(range(len(parcelas)))
        textos = [moeda(v / 100, True) for v in centavos]
        figura = graficos.Figure(graficos.Bar(
            x=posicoes, y=[v / escala for v in centavos], base=[v / escala for v in bases],
            width=0.62, marker_color=paleta, text=textos, textposition="auto", insidetextanchor="middle",
            customdata=list(zip(rotulos, [moeda(v / 100) for v in centavos])),
            hovertemplate="%{customdata[0]} · %{customdata[1]}<extra></extra>"))
        for posicao, saldo in enumerate(saldos):
            figura.add_shape(type="line", x0=posicao + .31, x1=posicao + .69,
                             y0=saldo / escala, y1=saldo / escala,
                             line=dict(color="#8795A9", width=1, dash="dot"))
        figura.update_layout(title=titulo, height=350, margin=dict(l=8, r=8, t=50, b=66),
                             uniformtext=dict(minsize=10, mode="hide"))
        figura.update_xaxes(tickmode="array", tickvals=posicoes, ticktext=rotulos, tickangle=-18)
        figura.update_yaxes(title=f"R$ {unidade}".rstrip())
        enquadrar_grafico(figura, identificador=chave)
        figuras.append((chave, figura))
    return figuras


def exibir_evolucao(dados, competencia, municipio=None):
    dados = dados.reindex(pd.period_range(dados.index.min(), dados.index.max(), freq="M"))
    datas = [mes.to_timestamp().date() for mes in dados.index]
    if len(datas) > 1:
        inicio, fim = tela.slider("Período exibido", min_value=datas[0], max_value=datas[-1],
                                  value=(datas[0], datas[-1]), format="MM/YYYY")
        dados = dados.loc[pd.Period(inicio, freq="M"):pd.Period(fim, freq="M")]
    graficos = carregar_plotly()
    modos = ("Evolução mensal", "Acumulado em 12 meses", "Comprometimento mensal")
    if graficos is None:
        tela.caption("Exibindo a série em tabela enquanto o Plotly não estiver instalado.")
        series = {
            "Evolução mensal": {"RCL": dados["rcl_mensal"], "DLP": dados["pessoal_liquido"]},
            "Acumulado em 12 meses": {"RCL": dados["rcl"], "DTP": dados["dtp"]},
            "Comprometimento mensal": {"Percentual mensal": relacao_mensal(dados)},
        }
        tabela = pd.concat({modo: pd.DataFrame(serie) for modo, serie in series.items()}, axis=1)
        tabela.columns = [" · ".join(coluna) for coluna in tabela.columns]
        tabela.index = tabela.index.map(formatar_competencia)
        tela.dataframe(tabela.rename_axis("Competência"), width="stretch")
        return
    for inicio in (0, 2):
        areas = tela.columns(2) if inicio == 0 else [tela]
        for coluna, modo in zip(areas, modos[inicio:inicio + 2]):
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
    if modo == "Comprometimento mensal":
        serie = relacao_mensal(dados)
        if not serie.notna().any():
            return None
        indices_validos = serie.index[serie.notna()]
        serie = serie.loc[indices_validos.min():indices_validos.max()]
        x = serie.index.to_timestamp()
        figura.add_scatter(x=x, y=serie, name=modo, mode="lines+markers", line=dict(color=CORES_CONTABEIS["dtp"], width=3),
                           customdata=serie.map(percentual), hovertemplate="%{customdata}<extra>%{fullData.name}</extra>")
        figura.update_yaxes(title="Percentual", ticksuffix="%")
    else:
        mensal = modo == "Evolução mensal"
        receita, despesa = ("rcl_mensal", "pessoal_liquido") if mensal else ("rcl", "dtp")
        if not dados[[receita, despesa]].notna().any().any():
            return None
        indices_validos = dados.index[dados[[receita, despesa]].notna().any(axis=1)]
        dados = dados.loc[indices_validos.min():indices_validos.max()]
        x = dados.index.to_timestamp()
        divisor, unidade = unidade_monetaria(dados[[receita, despesa]].to_numpy().ravel())
        figura.add_bar(x=x, y=dados[despesa] / divisor, name="Despesa Líquida com Pessoal (DLP)" if mensal else "Despesa Total com Pessoal (DTP)",
                       marker_color=CORES_CONTABEIS["pessoal_liquido" if mensal else "dtp"], customdata=dados[despesa].map(moeda),
                       hovertemplate="%{customdata}<extra>%{fullData.name}</extra>")
        figura.add_scatter(x=x, y=dados[receita] / divisor, name="Receita Corrente Líquida (RCL)",
                           mode="lines+markers", line=dict(color=CORES_CONTABEIS["rcl_mensal"], width=3),
                           customdata=dados[receita].map(moeda), hovertemplate="%{customdata}<extra>%{fullData.name}</extra>")
        figura.update_yaxes(title=f"R$ {unidade}".rstrip())
    if indices_validos.min() <= competencia <= indices_validos.max():
        figura.add_vline(x=competencia.to_timestamp().to_pydatetime(), line_dash="dot", line_color="#8795A9")
    rotulos_meses = {mes.strftime("%b/%y"): formatar_competencia(mes) for mes in dados.index}
    figura.update_xaxes(tickformat="%b/%y", hoverformat="%m/%y", labelalias=rotulos_meses, title=None)
    figura.update_layout(height=320, margin=dict(l=8, r=8, t=12, b=45),
                         legend=dict(orientation="h", y=-0.20, font=dict(size=10)), bargap=0.36)
    enquadrar_grafico(figura, datas=x, identificador=f"{municipio}-{competencia}-{modo}",
                     incluir_zero=modo != "Comprometimento mensal")
    return figura
