from pathlib import Path
from datetime import date
from importlib import import_module
import json
from logging import getLogger
from queue import Empty
from threading import Lock
from unicodedata import combining, normalize

import altair as alt
import pandas as pd
import streamlit as tela
from kedro.io import DatasetError as ErroDeDados
from requests import RequestException as ErroDeConsulta

from src.painel_fiscal_siconfi.fluxos.fiscal.fluxo import calcular_indicadores
from src.painel_fiscal_siconfi.conciliacao import comparar_publicados
from src.painel_fiscal_siconfi.siconfi import PILOTO, listar_municipios_rs
from src.painel_fiscal_siconfi.visualizacao import exibir_evolucao, exibir_limites, moeda, percentual, relacao_mensal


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
ICONES_PAGINAS = {
    "Visão geral": "◈", "Evolução histórica": "↗", "Composição": "▤",
    "Comparação entre municípios": "⇄", "Conciliação": "≋", "Ranking Siconfi": "☆",
    "Base de dados": "▦", "Atualização pelo Siconfi": "↻", "Importação de arquivos": "↑",
    "Exportação de dados": "↓", "Metodologia": "≡",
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


def oferecer_excel(rotulo, arquivo, gerador, *argumentos):
    try:
        modulo = import_module("src.painel_fiscal_siconfi.planilha")
        gerar = getattr(modulo, gerador)
    except (ImportError, AttributeError):
        getLogger(__name__).exception("Falha ao carregar o gerador de Excel %s.", gerador)
        tela.warning("Este download em Excel está indisponível. Confira a revisão de planilha.py e a instalação de openpyxl.")
        return
    tela.download_button(rotulo, gerar(*argumentos), file_name=arquivo,
                         mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@tela.cache_data(max_entries=4, show_spinner="Apurando os dados da MSC…")
def processar(arquivos):
    return calcular_indicadores(arquivos)


@tela.cache_data(ttl=86400, show_spinner="Consultando o cadastro de municípios do RS…")
def consultar_cadastro():
    return listar_municipios_rs()


@tela.cache_resource
def trava_coleta():
    return Lock()


def coletar_na_sessao(cadastro, iniciar_coleta):
    ativa = tela.session_state.get("coleta_web") is not None
    with tela.expander("Baixar dados pelo Siconfi", expanded=True):
        with tela.form("consulta_siconfi"):
            cidades = tela.multiselect("Municípios para baixar", ordenar_municipios(cadastro, cadastro),
                                       format_func=cadastro.get, max_selections=4,
                                       placeholder="Digite o nome para buscar")
            ultimo_mes = (pd.Period(date.today(), freq="M") - 1).end_time.date()
            data = tela.date_input("Mês final da consulta", value=ultimo_mes, max_value=ultimo_mes, format="DD/MM/YYYY",
                                   help="Qualquer dia do mês seleciona a mesma competência.")
            quantidade = tela.selectbox("Quantidade de meses", [1, 6, 12, 18, 24], index=2)
            enviar = tela.form_submit_button("Baixar e apurar", disabled=ativa)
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
        try:
            coleta = iniciar_coleta({codigo: cadastro[codigo] for codigo in cidades}, meses, trava)
            coleta.trabalho.start()
        except RuntimeError:
            trava.release()
            tela.error("Não foi possível iniciar a coleta.")
            return
        tela.session_state["coleta_web"] = coleta
        tela.session_state["progresso_coleta"] = (0.0, "Preparando a consulta…")
        tela.session_state["avisos_coleta"] = []
        tela.rerun()


@tela.fragment(run_every=1)
def acompanhar_coleta():
    coleta = tela.session_state.get("coleta_web")
    avisos = tela.session_state.setdefault("avisos_coleta", [])
    if coleta is not None:
        while True:
            try:
                tipo, valor = coleta.eventos.get_nowait()
            except Empty:
                break
            if tipo == "fim":
                del tela.session_state["coleta_web"]
                tela.rerun()
            elif tipo == "progresso":
                tela.session_state["progresso_coleta"] = valor
            elif tipo == "resultado":
                codigo, dados = valor
                tela.session_state.setdefault("consultas_siconfi", {})[codigo] = dados
                tela.session_state.setdefault("atualizacoes_sessao", {})[codigo] = pd.Timestamp.now(tz="America/Sao_Paulo")
            else:
                avisos.append((tipo, valor))
        progresso, mensagem = tela.session_state["progresso_coleta"]
        tela.progress(progresso, text=mensagem)
        if tela.button("Cancelar coleta", disabled=coleta.cancelamento.is_set()):
            coleta.cancelamento.set()
        if coleta.cancelamento.is_set():
            tela.caption("Cancelamento solicitado. A requisição em curso pode levar alguns segundos para terminar.")
    for tipo, mensagem in avisos:
        (tela.success if tipo == "sucesso" else tela.warning)(mensagem)


def gerenciar_downloads(nomes):
    tela.subheader("Dados baixados nesta sessão")
    dados = tela.session_state.get("consultas_siconfi", {})
    if not dados:
        tela.info("Nenhum município foi baixado nesta sessão.")
        return
    apagar = tela.multiselect("Municípios para excluir da sessão", list(dados),
                              format_func=lambda codigo: nomes.get(codigo, codigo))
    ativo = tela.session_state.get("coleta_web") is not None
    if ativo:
        tela.caption("Aguarde a coleta terminar ou cancele-a para excluir os resultados.")
    if tela.button("Excluir dados selecionados", disabled=not apagar or ativo):
        for codigo in apagar:
            del dados[codigo]
            tela.session_state.get("atualizacoes_sessao", {}).pop(codigo, None)
        tela.session_state["aviso_exclusao"] = f"Dados da sessão excluídos para {len(apagar)} município(s)."
        tela.rerun()
    tela.caption("A exclusão afeta apenas esta sessão. A base pública e os arquivos já exportados permanecem disponíveis.")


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


def desenhar_grafico(dados, percentual=False, referencia=None):
    unidade = "Percentual (%)" if percentual else "R$ milhões"
    serie = dados.rename_axis("Competência").reset_index().melt(
        id_vars="Competência", var_name="Série", value_name="Valor"
    )
    serie["Mês"] = serie["Competência"].dt.strftime("%m/%Y")
    serie = preparar_valores(serie, percentual)
    base = alt.Chart(serie).encode(
        x=alt.X("Competência:T", axis=alt.Axis(format="%m/%y", tickCount=min(len(dados), 8), grid=False), title=None),
        y=alt.Y("Valor:Q", title=unidade, scale=alt.Scale(zero=True), axis=alt.Axis(tickCount=5)),
        color=alt.Color("Série:N", scale=alt.Scale(domain=list(dados.columns), range=CORES_GRAFICO),
                        legend=alt.Legend(orient="top", title=None, labelLimit=240, columns=2, symbolSize=90)),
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
        oferecer_excel("Baixar comparação em Excel com fórmulas", "comparacao_municipios.xlsx",
                       "gerar_planilha_comparativa", bases, nomes, mes)


def exibir_painel():
    tela.set_page_config(page_title="Painel Fiscal Municipal 3.0", layout="wide")
    estilo = Path(__file__).with_name("estilos.css")
    tela.html(estilo)
    tela.title("Painel Fiscal Municipal")
    tela.caption("Inteligência de dados e contabilidade pública")
    grupo = tela.sidebar.radio("Navegação", ["Análise fiscal", "Gerenciamento"])
    if grupo == "Análise fiscal":
        paginas = ["Visão geral", "Evolução histórica", "Composição", "Comparação entre municípios",
                   "Conciliação", "Ranking Siconfi"]
    else:
        paginas = ["Base de dados", "Atualização pelo Siconfi", "Importação de arquivos",
                   "Exportação de dados", "Metodologia"]
    pagina = tela.sidebar.radio(grupo, paginas, key=f"pagina_{grupo}",
                               format_func=lambda nome: f"{ICONES_PAGINAS[nome]}  {nome}")
    if pagina == "Ranking Siconfi":
        tela.header("Destaques gaúchos no Ranking Siconfi")
        tela.caption("Edição 2026 · dados do exercício de 2025 · melhor desempenho nacional entre municípios abaixo de 100 mil habitantes")
        for coluna, nome in zip(tela.columns(2), ["Capitão", "Morro Reuter"]):
            coluna.metric(nome, "100%", "1º lugar · empate", delta_color="off", border=True)
        tela.write("O indicador avalia a qualidade e a consistência das informações contábeis e fiscais enviadas ao Tesouro Nacional.")
        tela.link_button("Ver a classificação completa", "https://ranking-municipios.tesouro.gov.br/ranking_municipios")
        tela.caption("[Premiação oficial de 2026](https://ranking-municipios.tesouro.gov.br/premio)")
        return
    if pagina == "Metodologia":
        tela.header("Metodologia")
        tela.write("A apuração usa a MSC e o fluxo fiscal do Kedro. A RCL e a DTP abrangem 12 competências consecutivas. "
                   "O percentual legal usa a RCL ajustada. A DTP considera os restos a pagar não processados e os cancelamentos vinculados.")
        tela.write("A despesa é do Poder Executivo municipal. A relação mensal usa as parcelas do mês e é descritiva. "
                   "A página de conciliação compara a apuração com o RREO e o RGF disponíveis.")
        tela.caption("[Documentação do Siconfi](https://apidatalake.tesouro.gov.br/docs/siconfi/) · "
                     "[Lei de Responsabilidade Fiscal](https://www.planalto.gov.br/ccivil_03/leis/lcp/lcp101.htm)")
        return
    nomes = {**PILOTO, **tela.session_state.get("cadastro_siconfi", {})}
    referencias = pd.DataFrame(columns=COLUNAS_REFERENCIAS)
    cobertura = []
    if ARQUIVO_SICONFI.is_file():
        pacote = json.loads(ARQUIVO_SICONFI.read_text(encoding="utf-8"))
        nomes.update(pacote["nomes"])
        if pacote["referencias"]:
            referencias = pd.DataFrame(pacote["referencias"])
    else:
        pacote = None
    if pagina == "Atualização pelo Siconfi":
        tela.header("Atualização pelo Siconfi")
        if tela.session_state.get("coleta_web") is not None:
            acompanhar_coleta()
            return
        try:
            from src.painel_fiscal_siconfi.coleta_web import ColetaWeb
        except ImportError:
            getLogger(__name__).exception("Falha ao carregar a coleta web do Siconfi.")
            tela.error("A atualização pelo Siconfi está indisponível. Publique painel.py, coleta_web.py e "
                       "siconfi.py juntos, a partir da mesma revisão do projeto.")
            return
        try:
            cadastro = consultar_cadastro()
        except (ErroDeConsulta, ValueError):
            tela.warning("O cadastro de municípios do Siconfi está indisponível no momento.")
        else:
            tela.session_state["cadastro_siconfi"] = cadastro
            coletar_na_sessao(cadastro, ColetaWeb)
        acompanhar_coleta()
        return
    if tela.session_state.get("coleta_web") is not None:
        acompanhar_coleta()
    if pagina == "Base de dados":
        tela.header("Base de dados")
        if pacote:
            tela.caption(f"Base compartilhada · {len(pacote['nomes'])} município(s) no arquivo dados_siconfi.json")
        mensagem = tela.session_state.pop("aviso_exclusao", None)
        if mensagem:
            tela.success(mensagem)
        gerenciar_downloads(nomes)
        return
    if pagina == "Importação de arquivos":
        tela.header("Importação de arquivos MSC")
        enviados = tela.file_uploader("Selecione os CSVs mensais da MSC", type="csv", accept_multiple_files=True)
        if enviados and tela.button("Apurar arquivos importados"):
            arquivos = tuple((arquivo.name, arquivo.getvalue()) for arquivo in enviados)
            try:
                tela.session_state["indicadores_importados"] = processar(arquivos)
                tela.session_state["atualizacao_importacao"] = pd.Timestamp.now(tz="America/Sao_Paulo")
            except (ValueError, ErroDeDados) as erro:
                tela.error(str(erro.__cause__ or erro))
        if "indicadores_importados" in tela.session_state:
            tela.success("Arquivos apurados. Selecione Arquivos enviados na origem dos dados da análise fiscal.")
        return
    origens = ["Base Siconfi e dados da sessão"]
    if "indicadores_importados" in tela.session_state:
        origens.append("Arquivos enviados")
    fonte = tela.sidebar.selectbox("Origem dos dados", origens) if len(origens) > 1 else origens[0]
    data_coleta = None
    if fonte != "Arquivos enviados":
        coletados = tela.session_state.get("consultas_siconfi", {})
        if pacote is None and not coletados:
            tela.info("Use Atualização pelo Siconfi ou Importação de arquivos para carregar a base.")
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
        indicadores = tela.session_state["indicadores_importados"].copy()
        municipios = indicadores["municipio"].unique()
    municipios = ordenar_municipios(municipios, nomes)
    for parcela, cobertura_parcela in [("rcl_mensal", "cobertura_receita"), ("pessoal_liquido", "cobertura_pessoal")]:
        indicadores[parcela] = indicadores[parcela].where(indicadores[cobertura_parcela].eq(True))
    if pagina == "Comparação entre municípios":
        exibir_comparador(indicadores, municipios, nomes)
        return
    filtro_municipio, filtro_mes = tela.columns([2, 1])
    municipio = filtro_municipio.selectbox(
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
    competencia = pd.Period(filtro_mes.selectbox(
        "Mês de referência", competencias,
        format_func=lambda mes: pd.Period(mes).strftime("%m/%Y"), key="mes_individual",
    ), freq="M")
    if competencia not in dados.index:
        dados = dados.reindex(dados.index.union(pd.PeriodIndex([competencia], freq="M")))
    selecionado = dados.loc[competencia]
    tela.header(nomes.get(municipio, f"Município {municipio}"))
    if pd.isna(selecionado["receitas_correntes"]):
        tela.info(f"Este município não tem uma matriz disponível em {competencia:%m/%Y}. O mês selecionado foi mantido.")
    atualizacao = tela.session_state.get("atualizacoes_sessao", {}).get(municipio, data_coleta)
    origem = "CSV da MSC" if fonte == "Arquivos enviados" else "MSC · Siconfi"
    if fonte == "Arquivos enviados":
        atualizacao = tela.session_state.get("atualizacao_importacao")
    contexto = f"{competencia:%m/%Y} · {origem} · Poder Executivo municipal"
    if atualizacao is not None:
        contexto += f" · Atualizado em {atualizacao:%d/%m/%Y às %H:%M} (Brasília)"
    tela.caption(contexto)
    oferecer_excel("Baixar Excel com fórmulas", f"painel_{municipio}.xlsx", "gerar_planilha",
                   dados, municipio, nomes.get(municipio, f"Município {municipio}"), competencia)
    if pagina == "Visão geral":
        tela.subheader("Indicadores de 12 meses")
        tela.caption(f"Janela de {competencia - 11:%m/%Y} a {competencia:%m/%Y}")
        receita, despesa, proporcao, margem = tela.columns(4)
        ajustada = selecionado["rcl_ajustada"]
        comprometimento = selecionado["percentual"]
        distancia = 54 - comprometimento
        saldo = ajustada * distancia / 100
        receita.metric("Receita Corrente Líquida", moeda(selecionado["rcl"], True),
                       help=f"RCL: {moeda(selecionado['rcl'])}. RCL ajustada: {moeda(ajustada)}.", border=True)
        receita.caption(f"RCL ajustada: {moeda(ajustada, True)}")
        despesa.metric("Despesa Total com Pessoal", moeda(selecionado["dtp"], True),
                       help=moeda(selecionado["dtp"]), border=True)
        proporcao.metric("Comprometimento da RCL ajustada", percentual(comprometimento), border=True)
        margem.metric("Margem até o limite máximo", moeda(saldo, True),
                      delta=f"{formatar_numero(distancia)} p.p." if pd.notna(distancia) else None,
                      delta_color="off", help=f"{moeda(saldo)}. Valor negativo indica excesso.", border=True)
        exibir_limites(comprometimento)
        if selecionado[["rcl", "dtp"]].isna().any():
            janela = dados.reindex(pd.period_range(end=competencia, periods=12, freq="M"))
            quantidade = janela["receitas_correntes"].notna().sum()
            tela.info(f"A janela até {competencia:%m/%Y} tem {quantidade} de 12 competências na base. "
                      "Os acumulados exigem cobertura consecutiva. A DTP também usa a inscrição de restos a pagar em dezembro.")
        tela.subheader("Valores do mês")
        mensal = dados[["rcl_mensal", "pessoal_liquido"]].assign(relacao=relacao_mensal(dados))
        for coluna, (campo, titulo, formato) in zip(tela.columns(3), [
            ("rcl_mensal", "RCL do mês", moeda), ("pessoal_liquido", "DLP do mês", moeda),
            ("relacao", "Relação mensal DLP / RCL", percentual),
        ]):
            valor = mensal.at[competencia, campo]
            coluna.metric(titulo, formato(valor), border=True)
            for rotulo, anterior in [("Mês anterior", competencia - 1), ("Mesmo mês do ano anterior", competencia - 12)]:
                if anterior in mensal.index and pd.notna(valor) and pd.notna(mensal.at[anterior, campo]):
                    diferenca = valor - mensal.at[anterior, campo]
                    mostrar = f"{diferenca:+.2f} p.p.".replace(".", ",") if campo == "relacao" else moeda(diferenca)
                    coluna.caption(f"{rotulo}: {mostrar}")
        tela.caption("A relação mensal tem finalidade descritiva. O limite fiscal usa o comprometimento acumulado em 12 meses.")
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
    if pagina == "Evolução histórica":
        exibir_evolucao(dados, competencia)
    if pagina == "Composição":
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
    if pagina in ("Composição", "Exportação de dados"):
        exportacao = dados.reset_index().rename(columns=ROTULOS).to_csv(index=False, sep=";", decimal=",")
        tela.download_button("Baixar dados da apuração", exportacao.encode("utf-8-sig"),
                             file_name=f"apuracao_{municipio}.csv", mime="text/csv")
    if pagina == "Conciliação":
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
