from pathlib import Path
import json

import pandas as pd
import streamlit as tela
from kedro.io import DatasetError as ErroDeDados

from src.painel_fiscal_siconfi.fluxos.fiscal.fluxo import calcular_indicadores
from src.painel_fiscal_siconfi.conciliacao import comparar_publicados
from src.painel_fiscal_siconfi.planilha import gerar_planilha
from src.painel_fiscal_siconfi.siconfi import PILOTO


ARQUIVO_SICONFI = Path(__file__).with_name("dados_siconfi.json")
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


@tela.cache_data(max_entries=4, show_spinner="Apurando os dados da MSC…")
def processar(arquivos):
    return calcular_indicadores(arquivos)


def exibir_comparador(indicadores, municipios, nomes):
    tela.header("Comparar municípios")
    escolhidos = tela.multiselect(
        "Municípios da comparação", municipios, default=list(municipios)[:2], max_selections=10,
        format_func=lambda codigo: nomes.get(codigo, f"Município {codigo}"),
    )
    if len(escolhidos) < 2:
        tela.info("Selecione pelo menos dois municípios.")
        return
    selecao = indicadores[indicadores["municipio"].isin(escolhidos)].copy()
    competencias = sorted(selecao["competencia"].unique(), reverse=True)
    if not competencias:
        tela.info("A coleta ainda não trouxe dados para os municípios selecionados.")
        return
    mes = tela.selectbox("Competência comum de referência", competencias, format_func=lambda valor: valor.strftime("%m/%Y"))
    selecionado = selecao[selecao["competencia"].eq(mes)].set_index("municipio").reindex(escolhidos)
    colunas = ["rcl", "rcl_ajustada", "dtp", "percentual"]
    tabela = selecionado[colunas].copy()
    for coluna in colunas[:-1]:
        tabela[coluna] = tabela[coluna].map(formatar_dinheiro)
    tabela["percentual"] = tabela["percentual"].map(
        lambda valor: "Indisponível" if pd.isna(valor) else f"{formatar_numero(valor)}%"
    )
    tabela.index = [nomes.get(codigo, f"Município {codigo}") for codigo in tabela.index]
    tela.dataframe(tabela.rename(columns=ROTULOS).rename_axis("Município").reset_index(), hide_index=True)
    tela.caption("Valores dos últimos 12 meses. A despesa abrange o Poder Executivo de cada município.")
    indicador = tela.selectbox(
        "Indicador para ver ao longo do tempo",
        ["rcl_mensal", "pessoal_liquido", "percentual"],
        format_func=lambda codigo: ROTULOS[codigo],
    )
    serie = selecao.pivot(index="competencia", columns="municipio", values=indicador)
    serie = serie.reindex(pd.period_range(serie.index.min(), serie.index.max(), freq="M"))
    serie = serie.dropna(axis=1, how="all").rename(columns=nomes)
    if serie.empty:
        tela.info("O indicador ainda está indisponível na série selecionada.")
    else:
        serie.index = serie.index.to_timestamp()
        tela.line_chart(serie, x_label="Competência", y_label="Percentual (%)" if indicador == "percentual" else "Valor em reais")


def exibir_painel():
    tela.set_page_config(page_title="Painel Fiscal Municipal 2.0", layout="wide")
    tela.title("Painel Fiscal Municipal 2.0")
    tela.write("Veja a receita do município e quanto dela é comprometido com pessoal.")
    fonte = tela.sidebar.radio("Origem dos dados", ["API do Siconfi", "Arquivos enviados"])
    nomes = dict(PILOTO)
    referencias = pd.DataFrame(columns=["municipio", "competencia", "indicador", "valor", "origem"])
    cobertura = []
    if ARQUIVO_SICONFI.is_file():
        pacote = json.loads(ARQUIVO_SICONFI.read_text(encoding="utf-8"))
        nomes.update(pacote["nomes"])
        if pacote["referencias"]:
            referencias = pd.DataFrame(pacote["referencias"])
    else:
        pacote = None
    if fonte == "API do Siconfi":
        if pacote is None:
            tela.info("Execute a coleta do Siconfi para carregar a demonstração.")
            return
        indicadores = pd.DataFrame(pacote["indicadores"])
        if indicadores.empty:
            tela.info("Nenhuma matriz disponível nas competências coletadas.")
            return
        indicadores["competencia"] = pd.PeriodIndex(indicadores["competencia"], freq="M")
        cobertura = pacote["cobertura"]
        data_coleta = pd.Timestamp(pacote["coletado_em"]).tz_convert("America/Sao_Paulo")
        tela.sidebar.caption(f"Última coleta da API: {data_coleta:%d/%m/%Y às %H:%M} (Brasília)")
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
    municipios = list(pacote["nomes"]) if fonte == "API do Siconfi" else indicadores["municipio"].unique()
    modo = tela.sidebar.radio("Visualização", ["Município", "Comparar municípios"])
    if modo == "Comparar municípios":
        exibir_comparador(indicadores, municipios, nomes)
        return
    municipio = tela.sidebar.selectbox(
        "Município", municipios,
        format_func=lambda codigo: nomes.get(codigo, f"Município {codigo}"),
    )
    dados = indicadores[indicadores["municipio"].eq(municipio)].set_index("competencia")
    faltas = [item["competencia"] for item in cobertura if item["municipio"] == municipio and not item["disponivel"]]
    if faltas:
        tela.warning(f"Competências sem matriz na coleta: {', '.join(faltas)}.")
    if dados.empty:
        return
    competencias = dados.index[dados["receitas_correntes"].notna()]
    competencia = tela.sidebar.selectbox(
        "Mês de referência", list(reversed(competencias)),
        format_func=lambda mes: mes.strftime("%m/%Y"),
    )
    selecionado = dados.loc[competencia]
    tela.header(nomes.get(municipio, f"Município {municipio}"))
    tela.caption(f"Fonte: Matriz de Saldos Contábeis · referência {competencia:%m/%Y} · despesa do Poder Executivo")
    tela.caption("Painel acadêmico com apuração própria. Consulte a aba Conciliação para comparar com os demonstrativos publicados.")
    resumo, evolucao, composicao, conciliacao = tela.tabs(
        ["Indicadores", "Evolução mensal", "Composição", "Conciliação"]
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
            tela.info("Os acumulados exigem 12 competências consecutivas com dados. A despesa total também usa a posição de restos a pagar de dezembro.")
    with evolucao:
        tela.subheader("Movimentação registrada a cada mês")
        grafico = dados[["rcl_mensal", "pessoal_liquido"]].rename(columns=ROTULOS)
        grafico.index = grafico.index.to_timestamp()
        tela.line_chart(grafico, x_label="Competência", y_label="Valor em reais")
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
        planilha = gerar_planilha(dados, municipio, nomes.get(municipio, f"Município {municipio}"), competencia)
        tela.download_button("Baixar Excel com fórmulas", planilha, file_name=f"painel_{municipio}.xlsx",
                             mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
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
