from pathlib import Path
from datetime import date
import json
from threading import Lock
from unicodedata import combining, normalize

import altair as alt
import pandas as pd
import streamlit as tela
from kedro.io import DatasetError as ErroDeDados
from requests import RequestException as ErroDeConsulta

from src.painel_fiscal_siconfi.fluxos.fiscal.fluxo import calcular_indicadores
from src.painel_fiscal_siconfi.conciliacao import comparar_publicados
from src.painel_fiscal_siconfi.planilha import gerar_planilha, gerar_planilha_comparativa
from src.painel_fiscal_siconfi.siconfi import PILOTO, buscar_matriz, buscar_referencias, listar_municipios_rs


ARQUIVO_SICONFI = Path(__file__).with_name("dados_siconfi.json")
CORES_GRAFICO = ["#007E80", "#3565C3", "#B65317", "#824BA8"]
NOMES_GRAFICO = {
    "rcl": "RCL acumulada",
    "rcl_ajustada": "RCL ajustada acumulada",
    "dtp": "DTP acumulada",
    "percentual": "Despesa com pessoal / RCL ajustada",
    "rcl_mensal": "RCL do mês",
    "pessoal_liquido": "DLP do mês",
}
COLUNAS_REFERENCIAS = ["municipio", "competencia", "indicador", "valor", "origem"]
LEGENDAS_GRAFICO = {
    "RCL do mês": "Receita Corrente Líquida (RCL) do mês",
    "RCL acumulada": "Receita Corrente Líquida (RCL) acumulada",
    "DLP do mês": "Despesa Líquida com Pessoal (DLP) do mês",
    "DTP acumulada": "Despesa Total com Pessoal (DTP) acumulada",
    "Despesa com pessoal / RCL ajustada": "Despesa Total com Pessoal (DTP) / Receita Corrente Líquida (RCL) ajustada",
}
ROTULOS = {
    "rcl": "Receita Corrente Líquida",
    "rcl_ajustada": "RCL ajustada para pessoal",
    "dtp": "Despesa Total com Pessoal",
    "percentual": "Despesa com pessoal sobre a RCL ajustada",
    "receitas_correntes": "Receitas correntes",
    "deducoes_receita": "Deduções da receita",
    "rcl_mensal": "Parcela mensal da RCL",
    "pessoal_bruto": "Despesa bruta com pessoal",
    "deducoes_pessoal": "Deduções da despesa com pessoal",
    "pessoal_liquido": "Parcela mensal líquida da despesa com pessoal",
    "competencia": "Competência",
    "terceirizacao": "Terceirização computada",
    "indenizacoes": "Indenizações por demissão",
    "inativos_vinculados": "Inativos e pensionistas com recursos vinculados",
    "agentes_vinculados": "Agentes de saúde e endemias com recursos vinculados",
    "restos_considerados": "Restos a pagar não processados",
}


def formatar_numero(valor):
    return f"{valor:,.2f}".translate(str.maketrans(",.", ".,"))


def formatar_dinheiro(valor):
    return "Indisponível" if pd.isna(valor) else f"R$ {formatar_numero(valor)}"


def ordenar_municipios(codigos, nomes):
    def chave(codigo):
        nome = normalize("NFKD", nomes.get(codigo, "").casefold())
        return codigo not in nomes, "".join(letra for letra in nome if not combining(letra)), codigo

    return sorted(codigos, key=chave)


def listar_competencias(indicadores):
    meses = indicadores.loc[indicadores["receitas_correntes"].notna(), "competencia"].unique()
    return [str(mes) for mes in sorted(meses, reverse=True)]


@tela.cache_data(max_entries=4, show_spinner="Apurando os dados da MSC…")
def processar(arquivos):
    return calcular_indicadores(arquivos)


@tela.cache_data(ttl=86400, show_spinner="Consultando o cadastro de municípios do RS…")
def consultar_cadastro():
    return listar_municipios_rs()


@tela.cache_resource
def trava_coleta():
    return Lock()


def coletar_na_sessao(cadastro):
    with tela.expander("Baixar dados pelo Siconfi", expanded=True):
        with tela.form("consulta_siconfi"):
            cidades = tela.multiselect("Municípios para baixar", ordenar_municipios(cadastro, cadastro),
                                       format_func=cadastro.get, max_selections=4,
                                       placeholder="Digite o nome para buscar")
            ultimo_mes = (pd.Period(date.today(), freq="M") - 1).end_time.date()
            data = tela.date_input("Mês final da consulta", value=ultimo_mes, max_value=ultimo_mes, format="DD/MM/YYYY",
                                   help="Qualquer dia do mês seleciona a mesma competência.")
            quantidade = tela.selectbox("Quantidade de meses", [1, 6, 12, 18, 24], index=2)
            enviar = tela.form_submit_button("Baixar e apurar")
        tela.caption("Selecione até quatro municípios para o mesmo período. Os dados ficam nesta sessão e podem ser exportados em CSV ou Excel.")
        if not enviar:
            return
        if not cidades:
            tela.warning("Escolha pelo menos um município.")
            return
        trava = trava_coleta()
        if not trava.acquire(blocking=False):
            tela.info("Já existe uma coleta em andamento neste servidor. Tente novamente quando ela terminar.")
            return
        fim = pd.Period(data, freq="M")
        meses = pd.period_range(end=fim, periods=quantidade, freq="M")
        barra = tela.progress(0.0, text="Preparando a consulta…")
        try:
            for ordem, cidade in enumerate(cidades, 1):
                nome = cadastro[cidade]
                try:
                    coletar_municipio(cidade, nome, meses, barra, ordem, len(cidades))
                except (ErroDeConsulta, ErroDeDados, ValueError) as erro:
                    resposta = getattr(erro, "response", None)
                    if resposta is not None and resposta.status_code == 429:
                        tela.error(f"O Siconfi limitou as consultas em {nome}. Os resultados já apurados estão na sessão. "
                                   "Aguarde e selecione as cidades pendentes para tentar novamente.")
                        break
                    tela.error(f"A consulta de {nome} falhou: {erro}")
        finally:
            trava.release()
            barra.empty()


def coletar_municipio(cidade, nome, meses, barra, ordem, total):
    arquivos, cobertura = [], []
    etapas = len(meses) + 1
    inicio = (ordem - 1) * etapas
    for posicao, mes in enumerate(meses, 1):
        barra.progress((inicio + posicao - 1) / (total * etapas),
                       text=f"{ordem}/{total} · {nome} · Consultando {mes:%m/%Y} ({posicao}/{len(meses)})…")
        matriz = buscar_matriz(cidade, mes)
        cobertura.append({"municipio": cidade, "competencia": str(mes), "disponivel": matriz is not None})
        if matriz is not None:
            arquivos.append((f"Siconfi {cidade} {mes}", matriz))
    if not arquivos:
        tela.warning(f"O Siconfi não retornou matrizes de {nome} para a janela informada.")
        return
    barra.progress((inicio + len(meses)) / (total * etapas),
                   text=f"{ordem}/{total} · {nome} · Apurando e buscando o demonstrativo do mês final…")
    apuracao = processar(tuple(arquivos))
    coletados = tela.session_state.setdefault("consultas_siconfi", {})
    coletados[cidade] = (apuracao, cobertura, [])
    tela.success(f"{len(arquivos)} de {len(meses)} competências carregadas para {nome}.")
    try:
        referencias = buscar_referencias(cidade, meses[-1])
    except (ErroDeConsulta, ValueError) as erro:
        resposta = getattr(erro, "response", None)
        if resposta is not None and resposta.status_code == 429:
            raise
        tela.warning(f"A consulta ao RREO ou RGF do mês final falhou para {nome}.")
    else:
        coletados[cidade] = (apuracao, cobertura, referencias)


def preparar_valores(serie, percentual):
    serie = serie.copy()
    serie["Total"] = serie["Valor"].map(
        lambda valor: None if pd.isna(valor) else
        f"{formatar_numero(valor)}%" if percentual else formatar_dinheiro(valor)
    )
    serie["Rótulo"] = serie["Valor"].map(
        lambda valor: "" if pd.isna(valor) else
        f"{formatar_numero(valor)}%" if percentual else f"{formatar_numero(valor / 1_000_000)} mi"
    )
    if not percentual:
        serie["Valor"] = serie["Valor"] / 1_000_000
    return serie


def desenhar_grafico(dados, percentual=False, referencia=None, legendas=None):
    unidade = "Percentual (%)" if percentual else "R$ milhões"
    serie = dados.rename_axis("Competência").reset_index().melt(
        id_vars="Competência", var_name="Série", value_name="Valor"
    )
    serie["Mês"] = serie["Competência"].dt.strftime("%m/%Y")
    serie = preparar_valores(serie, percentual)
    expressao_legenda = "datum.label"
    for sigla, descricao in (legendas or {}).items():
        nome_curto = json.dumps(sigla, ensure_ascii=False)
        nome_completo = json.dumps(descricao, ensure_ascii=False)
        expressao_legenda = f"datum.label === {nome_curto} ? {nome_completo} : ({expressao_legenda})"
    base = alt.Chart(serie).encode(
        x=alt.X("Competência:T", axis=alt.Axis(format="%m/%y", tickCount=min(len(dados), 8), grid=False), title=None),
        y=alt.Y("Valor:Q", title=unidade, scale=alt.Scale(zero=True), axis=alt.Axis(tickCount=5)),
        color=alt.Color("Série:N", scale=alt.Scale(domain=list(dados.columns), range=CORES_GRAFICO),
                        legend=alt.Legend(orient="top", title=None, labelLimit=520,
                                          columns=1 if legendas else 2, symbolSize=90,
                                          labelExpr=expressao_legenda)),
        tooltip=[alt.Tooltip("Série:N", title="Série"), "Mês:N", alt.Tooltip("Total:N", title="Valor")],
    )
    linhas = base.mark_line(strokeWidth=2.5, invalid="break-paths-show-domains")
    pontos = base.transform_filter("isValid(datum.Valor)").mark_point(filled=True, size=42)
    if referencia is not None:
        marca = referencia.to_timestamp()
        guia = alt.Chart(pd.DataFrame({"Competência": [marca]})).mark_rule(
            color="#8995AA", strokeDash=[4, 4]
        ).encode(x=alt.X("Competência:T", title=None))
        pontos = pontos.encode(size=alt.condition(alt.datum["Mês"] == referencia.strftime("%m/%Y"),
                                                  alt.value(125), alt.value(42)))
        linhas = guia + linhas
    tela.altair_chart(
        (linhas + pontos).properties(height=300).configure_view(stroke=None)
        .configure_axis(domain=False, ticks=False, labelPadding=8, gridOpacity=0.18),
        width="stretch",
    )


def desenhar_comparacao(valores, percentual, cores):
    dados = preparar_valores(valores.dropna().rename("Valor").rename_axis("Município").reset_index(), percentual)
    dados = dados.sort_values("Valor", ascending=False)
    if dados.empty:
        tela.info("Não há valores para este indicador no mês selecionado.")
        return
    base = alt.Chart(dados).encode(
        y=alt.Y("Município:N", sort=list(dados["Município"]), title=None, axis=alt.Axis(labelLimit=210)),
        x=alt.X("Valor:Q", title="Percentual (%)" if percentual else "R$ milhões", axis=alt.Axis(tickCount=5),
                scale=alt.Scale(zero=True, padding=42)),
        tooltip=["Município:N", alt.Tooltip("Total:N", title="Valor")],
    )
    barras = base.mark_bar(size=24, cornerRadiusEnd=4).encode(
        color=alt.Color("Município:N", scale=alt.Scale(domain=list(cores), range=list(cores.values())), legend=None)
    )
    positivos = base.transform_filter(alt.datum.Valor >= 0).mark_text(align="left", dx=7, fontWeight="bold").encode(text="Rótulo:N")
    negativos = base.transform_filter(alt.datum.Valor < 0).mark_text(align="right", dx=-7, fontWeight="bold").encode(text="Rótulo:N")
    tela.altair_chart(
        (barras + positivos + negativos).properties(height=max(95, 43 * len(dados)))
        .configure_view(stroke=None).configure_axis(domain=False, ticks=False, labelPadding=8, gridOpacity=0.18),
        width="stretch",
    )


def exibir_comparador(indicadores, municipios, nomes):
    tela.header("Comparar municípios")
    escolhidos = tela.multiselect(
        "Municípios da comparação", municipios, default=list(municipios)[:2], max_selections=4,
        format_func=lambda codigo: nomes.get(codigo, f"Município {codigo}"),
        placeholder="Digite o nome de um município",
        filter_mode="fuzzy",
    )
    if len(escolhidos) < 2:
        tela.info("Selecione pelo menos dois municípios.")
        return
    selecao = indicadores[indicadores["municipio"].isin(escolhidos)].copy()
    if selecao.empty:
        tela.info("A coleta ainda não trouxe dados para os municípios selecionados.")
        return
    mes = pd.Period(tela.selectbox(
        "Competência comum de referência", listar_competencias(indicadores),
        format_func=lambda valor: pd.Period(valor).strftime("%m/%Y"), key="mes_comparacao",
    ), freq="M")
    selecionado = selecao[selecao["competencia"].eq(mes)].set_index("municipio").reindex(escolhidos)
    janela = tela.radio("Período dos valores", ["Acumulado de 12 meses", "Parcelas do mês"], horizontal=True)
    colunas = ["rcl", "rcl_ajustada", "dtp", "percentual"] if janela.startswith("Acumulado") else ["rcl_mensal", "pessoal_liquido"]
    indicador = tela.selectbox("Indicador dos gráficos", colunas, index=len(colunas) - 1,
                               format_func=lambda codigo: NOMES_GRAFICO[codigo])
    nomes_selecionados = [nomes.get(codigo, codigo) for codigo in escolhidos]
    tela.subheader(f"{NOMES_GRAFICO[indicador]} em {mes:%m/%Y}")
    valores_mes = selecionado[indicador].rename(index=lambda codigo: nomes.get(codigo, codigo))
    desenhar_comparacao(valores_mes, indicador == "percentual", dict(zip(nomes_selecionados, CORES_GRAFICO)))
    faltam = list(valores_mes.index[valores_mes.isna()])
    if faltam and valores_mes.notna().any():
        tela.caption(f"Sem valor nessa competência: {', '.join(faltam)}.")
    tabela = selecionado[colunas].copy()
    for coluna in colunas:
        tabela[coluna] = tabela[coluna].map(
            (lambda valor: "Indisponível" if pd.isna(valor) else f"{formatar_numero(valor)}%")
            if coluna == "percentual" else formatar_dinheiro
        )
    tabela.index = [nomes.get(codigo, f"Município {codigo}") for codigo in tabela.index]
    tela.subheader("Evolução no tempo")
    serie = selecao.pivot(index="competencia", columns="municipio", values=indicador)
    serie = serie.reindex(pd.period_range(serie.index.min(), serie.index.max(), freq="M"))
    serie = serie.reindex(columns=escolhidos).rename(columns=lambda codigo: nomes.get(codigo, codigo))
    if not serie.notna().any().any():
        tela.info("O indicador ainda está indisponível na série selecionada.")
    else:
        serie.index = serie.index.to_timestamp()
        desenhar_grafico(serie, indicador == "percentual", mes)
        tela.caption(f"A linha tracejada marca {mes:%m/%Y}. Trechos sem dados ficam em branco.")
    with tela.expander("Ver valores da competência"):
        tela.dataframe(tabela.rename(columns=ROTULOS).rename_axis("Município").reset_index(), hide_index=True)
        tela.caption("A despesa abrange o Poder Executivo. O acumulado exige 12 competências consecutivas.")
    bases = {
        codigo: selecao[selecao["municipio"].eq(codigo)].set_index("competencia")
        for codigo in escolhidos
    }
    if bases:
        tela.download_button("Baixar comparação em Excel com fórmulas",
                             gerar_planilha_comparativa(bases, nomes, mes),
                             file_name="comparacao_municipios.xlsx",
                             mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def exibir_painel():
    tela.set_page_config(page_title="Painel Fiscal Municipal 2.0", layout="wide")
    tela.title("Painel Fiscal Municipal 2.0")
    tela.write("Veja a receita do município e quanto dela é comprometido com pessoal.")
    fonte = tela.sidebar.radio("Origem dos dados", ["Base já coletada", "Consultar Siconfi agora", "Arquivos enviados"])
    nomes = dict(PILOTO)
    referencias = pd.DataFrame(columns=COLUNAS_REFERENCIAS)
    cobertura = []
    if ARQUIVO_SICONFI.is_file():
        pacote = json.loads(ARQUIVO_SICONFI.read_text(encoding="utf-8"))
        nomes.update(pacote["nomes"])
        if pacote["referencias"]:
            referencias = pd.DataFrame(pacote["referencias"])
    else:
        pacote = None
    if fonte != "Arquivos enviados":
        if fonte == "Consultar Siconfi agora":
            try:
                cadastro = consultar_cadastro()
            except (ErroDeConsulta, ValueError):
                tela.warning("O cadastro de municípios do Siconfi está indisponível no momento.")
            else:
                nomes.update(cadastro)
                coletar_na_sessao(cadastro)
        coletados = tela.session_state.get("consultas_siconfi", {}) if fonte == "Consultar Siconfi agora" else {}
        if pacote is None and not coletados:
            if fonte == "Base já coletada":
                tela.info("Execute a coleta do Siconfi para carregar a demonstração.")
            return
        indicadores = pd.DataFrame(pacote["indicadores"]) if pacote else pd.DataFrame()
        if pacote:
            cobertura = pacote["cobertura"]
            data_coleta = pd.Timestamp(pacote["coletado_em"]).tz_convert("America/Sao_Paulo")
            tela.sidebar.caption(f"Base salva em {data_coleta:%d/%m/%Y às %H:%M} (Brasília)")
        if not indicadores.empty:
            indicadores["competencia"] = pd.PeriodIndex(indicadores["competencia"], freq="M")
        municipios = list(pacote["nomes"]) if pacote else []
        if coletados:
            participantes = set(coletados)
            if not indicadores.empty:
                indicadores = indicadores.loc[~indicadores["municipio"].isin(participantes)]
            indicadores = pd.concat([indicadores, *(dados[0] for dados in coletados.values())], ignore_index=True)
            cobertura = [linha for linha in cobertura if linha["municipio"] not in participantes]
            for _, meses, publicados in coletados.values():
                cobertura.extend(meses)
                if publicados:
                    novas = pd.DataFrame(publicados, columns=COLUNAS_REFERENCIAS)
                    referencias = pd.concat([referencias, novas], ignore_index=True).drop_duplicates(
                        subset=["municipio", "competencia", "indicador"], keep="last"
                    )
            municipios = list(dict.fromkeys([*municipios, *coletados]))
            tela.sidebar.caption(f"{len(coletados)} município(s) consultado(s) nesta sessão.")
        if indicadores.empty:
            tela.info("Nenhuma matriz disponível nas competências coletadas.")
            return
    else:
        enviados = tela.sidebar.file_uploader(
            "Selecione os CSVs mensais da MSC", type="csv", accept_multiple_files=True,
            help="Você pode enviar arquivos de vários municípios e competências juntos.",
        )
        arquivos = tuple((arquivo.name, arquivo.getvalue()) for arquivo in enviados)
        if not arquivos:
            tela.info("Selecione os CSVs mensais da Matriz de Saldos Contábeis para visualizar a apuração.")
            return
        try:
            indicadores = processar(arquivos)
        except (ValueError, ErroDeDados) as erro:
            tela.error(str(erro.__cause__ or erro))
            return
        municipios = indicadores["municipio"].unique()
    municipios = ordenar_municipios(municipios, nomes)
    for parcela, cobertura_parcela in [("rcl_mensal", "cobertura_receita"), ("pessoal_liquido", "cobertura_pessoal")]:
        indicadores[parcela] = indicadores[parcela].where(indicadores[cobertura_parcela].eq(True))
    modo = tela.sidebar.radio("Visualização", ["Município", "Comparar municípios"])
    if modo == "Comparar municípios":
        exibir_comparador(indicadores, municipios, nomes)
        return
    municipio = tela.sidebar.selectbox(
        "Município", municipios,
        index=municipios.index("4312476") if "4312476" in municipios else 0,
        format_func=lambda codigo: nomes.get(codigo, f"Município {codigo}"),
        help="Abra a lista e digite o nome do município para filtrar.",
        filter_mode="fuzzy",
    )
    dados = indicadores[indicadores["municipio"].eq(municipio)].set_index("competencia")
    faltas = [item["competencia"] for item in cobertura if item["municipio"] == municipio and not item["disponivel"]]
    if faltas:
        tela.warning(f"Competências sem matriz na coleta: {', '.join(faltas)}.")
    competencias = listar_competencias(indicadores)
    if not competencias:
        tela.info("Ainda não há competências disponíveis nesta base.")
        return
    competencia = pd.Period(tela.sidebar.selectbox(
        "Mês de referência", competencias,
        format_func=lambda mes: pd.Period(mes).strftime("%m/%Y"), key="mes_individual",
    ), freq="M")
    if competencia not in dados.index:
        dados = dados.reindex(dados.index.union(pd.PeriodIndex([competencia], freq="M")))
    selecionado = dados.loc[competencia]
    tela.header(nomes.get(municipio, f"Município {municipio}"))
    if pd.isna(selecionado["receitas_correntes"]):
        tela.info(f"Este município não tem uma matriz disponível em {competencia:%m/%Y}. O mês selecionado foi mantido.")
    tela.caption(f"Fonte: Matriz de Saldos Contábeis · referência {competencia:%m/%Y} · despesa do Poder Executivo")
    tela.caption("Painel acadêmico com apuração própria. Consulte a aba Conciliação para comparar com os demonstrativos publicados.")
    plano = gerar_planilha(dados, municipio, nomes.get(municipio, f"Município {municipio}"), competencia)
    tela.download_button("Baixar Excel com fórmulas", plano, file_name=f"painel_{municipio}.xlsx",
                         mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resumo, evolucao, composicao, conciliacao = tela.tabs(
        ["Indicadores", "Evolução", "Composição", "Conciliação"]
    )
    with resumo:
        tela.subheader("Indicadores dos últimos 12 meses")
        receita, despesa, proporcao = tela.columns(3)
        receita.metric("Receita Corrente Líquida", formatar_dinheiro(selecionado["rcl"]))
        despesa.metric("Despesa Total com Pessoal", formatar_dinheiro(selecionado["dtp"]))
        percentual = selecionado["percentual"]
        proporcao.metric(
            "Receita ajustada comprometida com pessoal",
            "Indisponível" if pd.isna(percentual) else f"{formatar_numero(percentual)}%",
        )
        tela.caption(f"Receita ajustada usada para o percentual: {formatar_dinheiro(selecionado['rcl_ajustada'])}.")
        if selecionado[["rcl", "dtp"]].isna().any():
            janela = dados.reindex(pd.period_range(end=competencia, periods=12, freq="M"))
            quantidade = janela["receitas_correntes"].notna().sum()
            tela.info(f"A janela até {competencia:%m/%Y} tem {quantidade} de 12 competências na base. "
                      "Os acumulados exigem cobertura consecutiva. A DTP também usa a inscrição de restos a pagar em dezembro.")
        tela.subheader("Valores do mês")
        receita_mes, pessoal_mes = tela.columns(2)
        receita_mes.metric("Parcela mensal da RCL", formatar_dinheiro(selecionado["rcl_mensal"]))
        pessoal_mes.metric("Parcela mensal líquida da despesa com pessoal", formatar_dinheiro(selecionado["pessoal_liquido"]))
        if selecionado[["rcl", "dtp"]].isna().any():
            publicados = referencias.loc[
                referencias["municipio"].eq(municipio) & referencias["competencia"].eq(str(competencia))
                & referencias["indicador"].isin(["rcl", "rcl_ajustada", "dtp"])
            ]
            if not publicados.empty:
                tela.caption("Valores oficiais publicados para a competência")
                tela.dataframe(publicados.assign(
                    Indicador=publicados["indicador"].map(ROTULOS),
                    Valor=publicados["valor"].map(formatar_dinheiro),
                )[["Indicador", "Valor", "origem"]].rename(columns={"origem": "Fonte"}), hide_index=True)
    with evolucao:
        tipo_serie = tela.radio("Período dos valores", ["Mensal", "Acumulado de 12 meses", "Percentual"], horizontal=True)
        colunas = {"Mensal": ["rcl_mensal", "pessoal_liquido"], "Acumulado de 12 meses": ["rcl", "dtp"],
                   "Percentual": ["percentual"]}[tipo_serie]
        grafico = dados[colunas].rename(columns=NOMES_GRAFICO)
        grafico.index = grafico.index.to_timestamp()
        if grafico.notna().any().any():
            desenhar_grafico(grafico, tipo_serie == "Percentual", competencia, LEGENDAS_GRAFICO)
            tela.caption(f"A linha tracejada marca {competencia:%m/%Y}. Passe sobre um ponto para ver o valor exato.")
        else:
            tela.info("Ainda não há dados suficientes para essa série.")
    with composicao:
        tela.subheader("Composição no mês selecionado")
        campos = ["receitas_correntes", "deducoes_receita", "rcl_mensal",
                  "pessoal_bruto", "terceirizacao", "deducoes_pessoal", "indenizacoes",
                  "inativos_vinculados", "agentes_vinculados", "pessoal_liquido",
                  "restos_considerados"]
        tabela = selecionado[campos].rename(index=ROTULOS).map(formatar_dinheiro)
        tela.dataframe(tabela.rename_axis("Componente").reset_index(name="Valor em reais"), hide_index=True)
        tela.caption(
            "A apuração usa os movimentos de crédito e débito e os filtros de conta, natureza, poder e fonte. "
            "Os restos a pagar consideram os cancelamentos vinculados à inscrição de dezembro na MSC."
        )
        exportacao = dados.reset_index().rename(columns=ROTULOS).to_csv(index=False, sep=";", decimal=",")
        tela.download_button("Baixar dados da apuração", exportacao.encode("utf-8-sig"),
                             file_name=f"apuracao_{municipio}.csv", mime="text/csv")
    with conciliacao:
        tela.subheader("Comparação com o RREO e o RGF publicados")
        comparacao = comparar_publicados(dados, municipio, competencia, referencias)
        if comparacao.empty:
            tela.info("Ainda não há demonstrativo cadastrado para este município e competência.")
            return
        if comparacao["situacao"].eq("Divergente").any():
            tela.warning("Há diferenças nesta competência. A tabela mostra o valor apurado menos o publicado.")
        for coluna in ["valor", "apurado", "diferenca"]:
            unidade = "p.p." if coluna == "diferenca" else "%"
            comparacao[coluna] = [
                ("Indisponível" if pd.isna(valor) else f"{formatar_numero(valor)} {unidade}")
                if indicador == "percentual" else formatar_dinheiro(valor)
                for indicador, valor in zip(comparacao["indicador"], comparacao[coluna])
            ]
        comparacao["indicador"] = comparacao["indicador"].map(ROTULOS)
        tela.dataframe(comparacao[["indicador", "apurado", "valor", "diferenca", "situacao", "origem"]].rename(columns={
            "indicador": "Indicador", "apurado": "Apurado pela MSC", "valor": "Publicado",
            "diferenca": "Diferença", "situacao": "Resultado", "origem": "Fonte publicada",
        }), hide_index=True)


exibir_painel()
