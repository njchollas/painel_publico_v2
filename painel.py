from pathlib import Path
from importlib import import_module
from html import escape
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
from src.painel_fiscal_siconfi.conciliacao import comparacoes_disponiveis
from src.painel_fiscal_siconfi.base_web import (
    diagnosticar, formatar_competencia, janela_ja_disponivel, nome_com_classificacao,
    unir_apuracoes, unir_cobertura,
)
from src.painel_fiscal_siconfi.siconfi import PILOTO, buscar_referencias, listar_municipios_rs
from src.painel_fiscal_siconfi.ranking import ARQUIVO_LOCAL as ARQUIVO_RANKING, consultar_classificacao, ler_base_ranking
from src.painel_fiscal_siconfi.visualizacao import exibir_evolucao, exibir_limites, moeda, percentual, relacao_mensal


ARQUIVO_SICONFI = Path(__file__).with_name("dados_siconfi.json")
COMPETENCIA_INICIAL = "2026-07"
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
GERENCIAMENTO = ["Painel", "Base de dados", "Atualização pelo Siconfi", "Importação de arquivos",
                 "Exportação de dados", "Metodologia"]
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
    return sorted({COMPETENCIA_INICIAL, *(str(mes) for mes in meses)}, reverse=True)


def selecionar_filtro(area, rotulo, opcoes, preferencia, padrao, **opcoes_widget):
    chave_widget = f"filtro_{preferencia}"
    valor = tela.session_state.get(preferencia, padrao)
    if valor not in opcoes:
        valor = padrao if padrao in opcoes else opcoes[0]
    if tela.session_state.get(chave_widget) != valor:
        tela.session_state[chave_widget] = valor

    def guardar():
        tela.session_state[preferencia] = tela.session_state[chave_widget]

    return area.selectbox(rotulo, opcoes, key=chave_widget, on_change=guardar, **opcoes_widget)


def preparar_consulta(codigo=None, competencia=None):
    pagina = tela.session_state.get("pagina")
    if codigo is not None and pagina != "Atualização pelo Siconfi":
        tela.session_state["retorno_coleta"] = (pagina, codigo)
    else:
        tela.session_state.pop("retorno_coleta", None)
    tela.session_state["pagina"] = "Atualização pelo Siconfi"
    tela.session_state["prefill_coleta"] = (codigo, competencia)


def dados_da_base(pacote, coletados):
    indicadores = pd.DataFrame(pacote["indicadores"]) if pacote else pd.DataFrame()
    if not indicadores.empty:
        indicadores["competencia"] = pd.PeriodIndex(indicadores["competencia"], freq="M")
    for dados, _, _ in coletados.values():
        indicadores = unir_apuracoes(indicadores, dados)
    return indicadores


def situacao_fiscal(valor):
    if pd.isna(valor):
        return "sem_dados", None
    if valor > 54:
        return "excesso", "Acima do máximo"
    if valor > 51.30:
        return "prudencial", "Faixa prudencial"
    if valor >= 48.60:
        return "alerta", "Faixa de alerta"
    return "regular", "Abaixo do alerta"


def secao(rotulo, icone, essencial=False):
    geracao, padrao = tela.session_state.get("abertura_secoes", (0, None))
    aberto = essencial if padrao is None else padrao
    tema = {"Indicadores fiscais": "receita", "Limites de pessoal": "comprometimento",
            "Valores mensais": "despesa", "Evolução histórica": "receita", "Composição": "despesa",
            "Conciliação": "margem", "Comparação entre municípios": "despesa", "Ranking Siconfi": "ranking"}
    return tela.expander(rotulo, icon=icone, expanded=aberto,
                         key=f"secao_{geracao}_{tema[rotulo]}_{icone.split('/')[1].strip(':')}", on_change="rerun")


def controlar_secoes(abertas):
    geracao, _ = tela.session_state.get("abertura_secoes", (0, None))
    tela.session_state["abertura_secoes"] = (geracao + 1, abertas)


@tela.cache_data(show_spinner=False, max_entries=2)
def carregar_ranking(modificado_em):
    return ler_base_ranking()


def selo_icf(codigo, ranking):
    item, motivo = consultar_classificacao(ranking, codigo)
    letra = item["classe"][0] if motivo is None else "nd"
    dica = motivo or f"Classificação oficial {item['classe']} · edição {ranking['edicao']}"
    return f'<span class="selo-icf selo-{letra}" title="{escape(dica)}">{escape(motivo or letra)}</span>'


def exibir_ranking(municipio, nomes, ranking):
    tela.html(f'<div class="municipio-icf"><strong>{escape(nomes.get(municipio, municipio))}</strong>{selo_icf(municipio, ranking)}</div>')
    if not ranking:
        tela.warning("Não foi possível ler a base oficial do ranking. Atualize o arquivo local com atualizar_ranking.py.")
    else:
        tela.caption(f"Edição {ranking['edicao']} · exercício {ranking['exercicio']} · qualidade da informação contábil e fiscal (ICF).")
        item, motivo = consultar_classificacao(ranking, municipio)
        if motivo:
            tela.info(motivo)
        if item:
            painel_icf = tela.container(key="cartao_ranking", border=True)
            with painel_icf:
                for coluna, rotulo, campo in zip(tela.columns(2), ["Posição nacional", "Posição no RS"],
                                                 ["posicao_nacional", "posicao_rs"]):
                    valor = item.get(campo)
                    coluna.metric(rotulo, f"{int(valor)}º" if valor is not None else "Não disponível")
                if item.get("proporcao") is not None:
                    percentual_icf = 100 * item["proporcao"]
                    tela.progress(float(item["proporcao"]), text=f"{formatar_numero(percentual_icf)}% de acertos")
            tela.caption("Posição no RS calculada pelo recorte estadual das posições nacionais oficiais, preservando empates.")
            dimensoes = [item.get(f"d{i}") for i in range(1, 5)]
            if any(valor is not None for valor in dimensoes):
                tela.dataframe(pd.DataFrame({"Dimensão": [f"D{i}" for i in range(1, 5)], "Pontos oficiais": dimensoes}),
                               hide_index=True)
        historico = [linha for linha in ranking["registros"] if linha["codigo"] == municipio and linha["proporcao"] is not None]
        if len(historico) > 1:
            tabela = pd.DataFrame([{"Exercício": linha["exercicio"], "Edição": linha["exercicio"] + 1,
                                  "ICF": linha["classe"], "Acertos (%)": 100 * linha["proporcao"]}
                                 for linha in historico]).sort_values("Exercício", ascending=False)
            with tela.expander("Histórico do ICF"):
                tela.dataframe(tabela, hide_index=True, column_config={
                    "Exercício": tela.column_config.NumberColumn(format="%d"),
                    "Edição": tela.column_config.NumberColumn(format="%d"),
                    "Acertos (%)": tela.column_config.ProgressColumn(min_value=0, max_value=100, format="%.2f%%"),
                })
        with tela.expander("Cobertura do ranking no RS"):
            auditoria = ranking["auditoria"]
            falhas = len(set(auditoria["sem_correspondencia"]) | set(auditoria["codigos_inconsistentes"]))
            for coluna, rotulo, valor in zip(tela.columns(4), ["Cadastrados", "Classificados", "Sem classificação", "Falhas de relacionamento"],
                                            [auditoria["cadastrados"], auditoria["classificados"], auditoria["sem_classificacao"], falhas]):
                coluna.metric(rotulo, valor)
            tela.caption(f"{auditoria['municipios_nacionais']} registros nacionais na edição. Cadastro municipal do IBGE conferido por código.")
    tela.link_button("Consultar Ranking Siconfi", "https://ranking-municipios.tesouro.gov.br/ranking_municipios",
                     icon=":material/open_in_new:")
    tela.caption("O ICF mede a qualidade dos demonstrativos. CAPAG é um indicador distinto de capacidade de pagamento.")


@tela.cache_data(ttl=3600, max_entries=128, show_spinner=False)
def consultar_referencias(municipio, competencia):
    return buscar_referencias(municipio, pd.Period(competencia, freq="M"))


def exibir_conciliacao(dados, municipio, competencia, referencias):
    consultadas = tela.session_state.setdefault("referencias_consultadas", {})
    novas = [linha for (codigo, _), linhas in consultadas.items() if codigo == municipio for linha in linhas]
    if novas:
        referencias = pd.concat([referencias, pd.DataFrame(novas, columns=COLUNAS_REFERENCIAS)], ignore_index=True)
        referencias = referencias.drop_duplicates(["municipio", "competencia", "indicador"], keep="last")
    comparacoes = comparacoes_disponiveis(dados, municipio, referencias)
    if comparacoes:
        def rotular_periodo(periodo):
            parcial = comparacoes[periodo]["apurado"].isna().any()
            return f"{formatar_competencia(periodo)} · parcial" if parcial else formatar_competencia(periodo)

        periodo = selecionar_filtro(tela, "Competência da conciliação", list(comparacoes),
                                    f"competencia_conciliacao_{municipio}", str(competencia),
                                    format_func=rotular_periodo)
        tabela = comparacoes[periodo].copy()
        if tabela["apurado"].isna().any():
            tela.caption(f"Conciliação parcial: {tabela['apurado'].notna().sum()} de {len(tabela)} valores publicados têm apuração local comparável.")
        if tabela["situacao"].eq("Divergente").any():
            tela.caption("Diferença calculada como valor apurado menos valor publicado.")
        for campo in ("valor", "apurado", "diferenca"):
            unidade = "p.p." if campo == "diferenca" else "%"
            tabela[campo] = [
                (f"{formatar_numero(valor)} {unidade}" if pd.notna(valor) else "Indisponível")
                if indicador == "percentual" else formatar_dinheiro(valor)
                for indicador, valor in zip(tabela["indicador"], tabela[campo])
            ]
        tabela["indicador"] = tabela["indicador"].map(ROTULOS)
        tela.dataframe(tabela[["indicador", "apurado", "valor", "diferenca", "situacao", "origem"]].rename(columns={
            "indicador": "Indicador", "apurado": "Apurado pela MSC", "valor": "Publicado",
            "diferenca": "Diferença", "situacao": "Resultado", "origem": "Fonte oficial",
        }), hide_index=True)
    else:
        tem_oficiais = referencias["municipio"].eq(municipio).any()
        tela.info("Há referências oficiais, mas falta apuração comparável da MSC." if tem_oficiais else
                  "A base ainda não contém referências oficiais para este município.")
    tela.caption("O RREO fecha a cada bimestre. O RGF é quadrimestral ou semestral. Este seletor não altera a competência global.")
    periodos = [str(mes) for mes in sorted(dados.index, reverse=True) if mes.month % 2 == 0]
    if not periodos:
        tela.caption("Nenhum encerramento bimestral está no recorte local. Baixe as competências necessárias para conciliar.")
        return
    with tela.popover("Buscar referências oficiais"):
        periodo = tela.selectbox("Período para consultar no Siconfi", periodos, format_func=formatar_competencia,
                                 key=f"periodo_busca_{municipio}")
        chave = (municipio, periodo)
        if tela.button("Consultar RREO e RGF", key="buscar_referencias_oficiais"):
            trava = trava_coleta()
            if not trava.acquire(blocking=False):
                tela.info("Aguarde a coleta da MSC terminar antes de consultar os demonstrativos.")
            else:
                try:
                    with tela.spinner("Consultando os demonstrativos do Siconfi…"):
                        consultadas[chave] = consultar_referencias(municipio, periodo)
                except (ErroDeConsulta, ValueError):
                    tela.error("Não foi possível consultar o Siconfi. Tente novamente mais tarde.")
                else:
                    tela.rerun()
                finally:
                    trava.release()
        if chave in consultadas:
            if not consultadas[chave]:
                tela.caption("O Siconfi não retornou valores oficiais para esse encerramento na consulta.")
            elif periodo not in comparacoes:
                tela.caption("As referências foram obtidas. Ainda falta uma apuração local comparável.")
            else:
                tela.caption("Referências oficiais carregadas nesta sessão.")


def oferecer_excel(rotulo, arquivo, gerador, *argumentos, principal=False):
    try:
        modulo = import_module("src.painel_fiscal_siconfi.planilha")
        gerar = getattr(modulo, gerador)
    except (ImportError, AttributeError):
        getLogger(__name__).exception("Falha ao carregar o gerador de Excel %s.", gerador)
        tela.warning("Este download em Excel está indisponível. Confira a revisão de planilha.py e a instalação de openpyxl.")
        return
    tela.download_button(rotulo, gerar(*argumentos), file_name=arquivo,
                         type="primary" if principal else "secondary", icon=":material/download:",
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


def coletar_na_sessao(cadastro, iniciar_coleta, indicadores, ranking):
    ativa = tela.session_state.get("coleta_web") is not None
    municipio_preferido, mes_preferido = tela.session_state.pop("prefill_coleta", (None, None))
    agora = pd.Timestamp.now(tz="America/Sao_Paulo").tz_localize(None)
    ultimo_mes = (agora.to_period("M") - 1).end_time.date()
    if municipio_preferido in cadastro:
        tela.session_state["cidades_coleta"] = [municipio_preferido]
    if mes_preferido is not None:
        tela.session_state["fim_coleta"] = min(pd.Period(mes_preferido).end_time.date(), ultimo_mes)
    with tela.expander("Baixar dados pelo Siconfi", expanded=True):
        with tela.form("consulta_siconfi"):
            cidades = tela.multiselect("Municípios para baixar", ordenar_municipios(cadastro, cadastro),
                                       format_func=lambda codigo: nome_com_classificacao(codigo, cadastro, ranking), max_selections=4,
                                       placeholder="Digite o nome para buscar", key="cidades_coleta")
            if "fim_coleta" not in tela.session_state:
                tela.session_state["fim_coleta"] = ultimo_mes
            data = tela.date_input("Mês final da consulta", value=None, max_value=ultimo_mes, format="DD/MM/YYYY",
                                   help="Qualquer dia do mês seleciona a mesma competência.", key="fim_coleta")
            quantidade = tela.selectbox("Quantidade de meses", [1, 6, 12, 18, 24], index=2)
            forcar = tela.checkbox("Reconsultar mesmo se a janela já estiver completa")
            enviar = tela.form_submit_button("Baixar e apurar", disabled=ativa)
        tela.caption("Selecione até quatro municípios para o mesmo período. Os dados ficam nesta sessão e podem ser exportados em CSV ou Excel.")
        if not enviar:
            return
        if not cidades:
            tela.warning("Escolha pelo menos um município.")
            return
        if data is None:
            tela.warning("Escolha o mês final da consulta.")
            return
        fim = pd.Period(data, freq="M")
        meses = pd.period_range(end=fim, periods=quantidade, freq="M")
        pendentes = [codigo for codigo in cidades if forcar or not janela_ja_disponivel(indicadores, codigo, meses)]
        reaproveitados = [cadastro[codigo] for codigo in cidades if codigo not in pendentes]
        if reaproveitados:
            tela.info(f"Janela já disponível; dados reaproveitados: {', '.join(reaproveitados)}.")
        if not pendentes:
            return
        trava = trava_coleta()
        if not trava.acquire(blocking=False):
            tela.info("Já existe uma coleta em andamento neste servidor. Tente novamente quando ela terminar.")
            return
        try:
            coleta = iniciar_coleta({codigo: cadastro[codigo] for codigo in pendentes}, meses, trava)
            coleta.trabalho.start()
        except RuntimeError:
            trava.release()
            tela.error("Não foi possível iniciar a coleta.")
            return
        tela.session_state["coleta_web"] = coleta
        tela.session_state["progresso_coleta"] = (0.0, "Preparando a consulta…")
        tela.session_state["avisos_coleta"] = []
        tela.session_state["municipios_concluidos"] = set()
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
                retorno = tela.session_state.pop("retorno_coleta", None)
                if retorno and retorno[1] in tela.session_state.get("municipios_concluidos", set()):
                    tela.session_state["proxima_pagina"] = retorno[0]
                tela.rerun()
            elif tipo == "progresso":
                tela.session_state["progresso_coleta"] = valor
            elif tipo == "resultado":
                codigo, dados = valor
                coletados = tela.session_state.setdefault("consultas_siconfi", {})
                apuracao, meses, referencias = dados
                anterior, cobertura_anterior, referencias_anteriores = coletados.get(codigo, (pd.DataFrame(), [], []))
                publicados = {(linha["competencia"], linha["indicador"]): linha
                              for linha in [*referencias_anteriores, *referencias]}
                coletados[codigo] = (unir_apuracoes(anterior, apuracao), unir_cobertura(cobertura_anterior, meses),
                                     list(publicados.values()))
                tela.session_state.setdefault("municipios_concluidos", set()).add(codigo)
                erros = tela.session_state.setdefault("falhas_conexao_siconfi", {})
                for mes in meses:
                    erros.pop((codigo, mes["competencia"]), None)
                tela.session_state.setdefault("atualizacoes_sessao", {})[codigo] = pd.Timestamp.now(tz="America/Sao_Paulo")
            elif tipo == "cobertura":
                tela.session_state["tentativas_siconfi"] = unir_cobertura(tela.session_state.get("tentativas_siconfi", []), valor)
                erros = tela.session_state.setdefault("falhas_conexao_siconfi", {})
                for mes in valor:
                    erros.pop((mes["municipio"], mes["competencia"]), None)
            elif tipo == "conexao":
                tela.session_state.setdefault("falhas_conexao_siconfi", {})[valor] = True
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


def exibir_comparador(indicadores, municipios, nomes, mes, area_graficos=None, ranking=None):
    disponiveis = set(indicadores["municipio"])
    iniciais = [codigo for codigo in municipios if codigo in disponiveis][:2]
    anteriores = tela.session_state.get("cidades_comparadas", iniciais)
    selecionaveis = [codigo for codigo in anteriores if codigo in municipios]
    if tela.session_state.get("filtro_cidades_comparadas") != selecionaveis:
        tela.session_state["filtro_cidades_comparadas"] = selecionaveis

    def guardar_cidades():
        tela.session_state["cidades_comparadas"] = tela.session_state["filtro_cidades_comparadas"]

    escolhidos = tela.multiselect(
        "Municípios da comparação", municipios, max_selections=4,
        format_func=lambda codigo: nome_com_classificacao(codigo, nomes, ranking),
        placeholder="Digite o nome de um município",
        filter_mode="fuzzy", key="filtro_cidades_comparadas", on_change=guardar_cidades,
    )
    if len(escolhidos) < 2:
        tela.info("Selecione pelo menos dois municípios.")
        return
    selecao = indicadores[indicadores["municipio"].isin(escolhidos)].copy()
    if selecao.empty:
        tela.info("A coleta ainda não trouxe dados para os municípios selecionados.")
        return
    tela.caption(f"Competência comparada: {formatar_competencia(mes)}")
    selecionado = selecao[selecao["competencia"].eq(mes)].set_index("municipio").reindex(escolhidos)
    janela = tela.radio("Período dos valores", ["Acumulado de 12 meses", "Parcelas do mês"], horizontal=True)
    colunas = ["rcl", "rcl_ajustada", "dtp", "percentual"] if janela.startswith("Acumulado") else ["rcl_mensal", "pessoal_liquido"]
    indicador = tela.selectbox("Indicador dos gráficos", colunas, index=len(colunas) - 1,
                               format_func=lambda codigo: NOMES_GRAFICO[codigo])
    nomes_selecionados = [nomes.get(codigo, codigo) for codigo in escolhidos]
    valores_mes = selecionado[indicador].rename(index=lambda codigo: nomes.get(codigo, codigo))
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
    serie = selecao.pivot(index="competencia", columns="municipio", values=indicador)
    serie = serie.reindex(pd.period_range(serie.index.min(), serie.index.max(), freq="M"))
    serie = serie.reindex(columns=escolhidos).rename(columns=lambda codigo: nomes.get(codigo, codigo))
    if area_graficos is None:
        tela.caption("Abra Evolução histórica para visualizar os gráficos comparativos.")
    else:
        with area_graficos:
            tela.markdown(f"**Comparação · {NOMES_GRAFICO[indicador]} em {formatar_competencia(mes)}**")
            desenhar_comparacao(valores_mes, indicador == "percentual", dict(zip(nomes_selecionados, CORES_GRAFICO)))
            if serie.notna().any().any():
                serie.index = serie.index.to_timestamp()
                desenhar_grafico(serie, indicador == "percentual", mes)
                tela.caption(f"A linha tracejada marca {formatar_competencia(mes)}. Trechos sem dados ficam em branco.")
            else:
                tela.info("O indicador ainda está indisponível na série selecionada.")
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


def exibir_gerenciamento(pagina, pacote, nomes, coletados, ranking):
    with tela.sidebar:
        if pagina == "Atualização pelo Siconfi" and tela.session_state.get("coleta_web") is None:
            try:
                from src.painel_fiscal_siconfi.coleta_web import ColetaWeb
            except ImportError:
                getLogger(__name__).exception("Falha ao carregar a coleta web do Siconfi.")
                tela.error("A coleta está indisponível. Publique os módulos do painel na mesma revisão.")
            else:
                try:
                    cadastro = consultar_cadastro()
                except (ErroDeConsulta, ValueError):
                    tela.warning("O cadastro do Siconfi está indisponível. Você pode tentar uma das cidades conhecidas.")
                    cadastro = nomes
                else:
                    tela.session_state["cadastro_siconfi"] = cadastro
                    nomes.update(cadastro)
                coletar_na_sessao(cadastro, ColetaWeb, dados_da_base(pacote, coletados), ranking)
        if pagina == "Atualização pelo Siconfi" or tela.session_state.get("coleta_web") is not None:
            acompanhar_coleta()
        if pagina == "Base de dados":
            if pacote:
                tela.caption(f"Base compartilhada · {len(pacote['nomes'])} municípios")
            tela.button("Baixar dados pelo Siconfi", on_click=preparar_consulta, key="baixar_base")
            mensagem = tela.session_state.pop("aviso_exclusao", None)
            if mensagem:
                tela.success(mensagem)
            gerenciar_downloads(nomes)
        if pagina == "Importação de arquivos":
            enviados = tela.file_uploader("Selecione os CSVs mensais da MSC", type="csv", accept_multiple_files=True)
            if enviados and tela.button("Apurar arquivos importados"):
                arquivos = tuple((arquivo.name, arquivo.getvalue()) for arquivo in enviados)
                try:
                    tela.session_state["indicadores_importados"] = processar(arquivos)
                    tela.session_state["atualizacao_importacao"] = pd.Timestamp.now(tz="America/Sao_Paulo")
                except (ValueError, ErroDeDados) as erro:
                    tela.error(str(erro.__cause__ or erro))
            if "indicadores_importados" in tela.session_state:
                tela.success("Arquivos apurados. Escolha Arquivos enviados na origem dos dados.")


def exibir_painel():
    tela.set_page_config(page_title="Painel Fiscal Municipal 3.0", layout="wide")
    estilo = Path(__file__).with_name("estilos.css")
    tela.html(estilo)
    titulo, expandir, recolher, acoes = tela.columns([4, 1, 1, 1], vertical_alignment="center")
    titulo.title("Painel Fiscal Municipal")
    titulo.caption("Inteligência de dados e contabilidade pública")
    expandir.button("Expandir tudo", on_click=controlar_secoes, args=(True,), type="tertiary")
    recolher.button("Recolher tudo", on_click=controlar_secoes, args=(False,), type="tertiary")
    proxima_pagina = tela.session_state.pop("proxima_pagina", None)
    if proxima_pagina in GERENCIAMENTO:
        tela.session_state["pagina"] = proxima_pagina
    if tela.session_state.get("pagina") not in GERENCIAMENTO:
        tela.session_state["pagina"] = "Painel"
    pagina = tela.sidebar.selectbox("Gerenciamento", GERENCIAMENTO, key="pagina")
    if pagina == "Metodologia":
        tela.sidebar.caption("A apuração usa a MSC e o Kedro. A RCL e a DTP abrangem 12 competências consecutivas. "
                            "O percentual legal usa a RCL ajustada. A DTP inclui restos a pagar não processados e cancelamentos vinculados.")
        tela.sidebar.caption("[Siconfi](https://apidatalake.tesouro.gov.br/docs/siconfi/) · [LRF](https://www.planalto.gov.br/ccivil_03/leis/lcp/lcp101.htm)")
    nomes = {**PILOTO, "4314902": "Porto Alegre (RS)", "4304697": "Capitão (RS)",
             **tela.session_state.get("cadastro_siconfi", {})}
    try:
        ranking_oficial = carregar_ranking(ARQUIVO_RANKING.stat().st_mtime_ns)
    except (OSError, ValueError, KeyError):
        getLogger(__name__).exception("Não foi possível ler a base independente do Ranking Siconfi.")
        ranking_oficial = None
    if ranking_oficial:
        nomes.update({codigo: f"{nome} (RS)" for codigo, nome in ranking_oficial["cadastro"].items()})
    referencias = pd.DataFrame(columns=COLUNAS_REFERENCIAS)
    cobertura = []
    if ARQUIVO_SICONFI.is_file():
        pacote = json.loads(ARQUIVO_SICONFI.read_text(encoding="utf-8"))
        nomes.update(pacote["nomes"])
        if pacote["referencias"]:
            referencias = pd.DataFrame(pacote["referencias"])
    else:
        pacote = None
    coletados = tela.session_state.get("consultas_siconfi", {})
    exibir_gerenciamento(pagina, pacote, nomes, coletados, ranking_oficial)
    origens = ["Base Siconfi e dados da sessão"]
    if "indicadores_importados" in tela.session_state:
        origens.append("Arquivos enviados")
    fonte = tela.sidebar.selectbox("Origem dos dados", origens) if len(origens) > 1 else origens[0]
    data_coleta = None
    if fonte != "Arquivos enviados":
        indicadores = dados_da_base(pacote, coletados)
        if pacote:
            cobertura = pacote["cobertura"]
            data_coleta = pd.Timestamp(pacote["coletado_em"]).tz_convert("America/Sao_Paulo")
            tela.sidebar.caption(f"Base salva em {data_coleta:%d/%m/%Y às %H:%M} (Brasília)")
        municipios = list(pacote["nomes"]) if pacote else []
        if coletados:
            for _, meses, publicados in coletados.values():
                cobertura = unir_cobertura(cobertura, meses)
                if publicados:
                    novas = pd.DataFrame(publicados, columns=COLUNAS_REFERENCIAS)
                    referencias = pd.concat([referencias, novas], ignore_index=True).drop_duplicates(
                        subset=["municipio", "competencia", "indicador"], keep="last"
                    )
            municipios = list(dict.fromkeys([*municipios, *coletados]))
            tela.sidebar.caption(f"{len(coletados)} município(s) consultado(s) nesta sessão.")
        cobertura = unir_cobertura(cobertura, tela.session_state.get("tentativas_siconfi", []))
        if indicadores.empty:
            indicadores = pd.DataFrame(columns=["municipio", *ROTULOS, "cobertura_receita", "cobertura_pessoal"])
            indicadores["competencia"] = pd.PeriodIndex([], freq="M")
        municipios = list(dict.fromkeys([*municipios, *nomes]))
    else:
        indicadores = tela.session_state["indicadores_importados"].copy()
        municipios = list(dict.fromkeys([*indicadores["municipio"].unique(), *nomes]))
    municipios = ordenar_municipios(municipios, nomes)
    for parcela, cobertura_parcela in [("rcl_mensal", "cobertura_receita"), ("pessoal_liquido", "cobertura_pessoal")]:
        indicadores[parcela] = indicadores[parcela].where(indicadores[cobertura_parcela].eq(True))
    filtro_municipio, filtro_mes = tela.columns([2, 1])
    municipio = selecionar_filtro(
        filtro_municipio, "Município", municipios, "municipio_selecionado", "4312476",
        format_func=lambda codigo: nome_com_classificacao(codigo, nomes, ranking_oficial),
        help="Abra a lista e digite o nome do município para filtrar.",
        filter_mode="fuzzy",
    )
    dados = indicadores[indicadores["municipio"].eq(municipio)].set_index("competencia")
    competencias = listar_competencias(indicadores)
    if not competencias:
        tela.info("Ainda não há competências disponíveis nesta base.")
        return
    competencia = pd.Period(selecionar_filtro(filtro_mes, "Competência", competencias,
                                           "competencia_selecionada", COMPETENCIA_INICIAL,
                                           format_func=formatar_competencia), freq="M")
    if competencia not in dados.index:
        dados = dados.reindex(dados.index.union(pd.PeriodIndex([competencia], freq="M")))
    selecionado = dados.loc[competencia]
    tela.html(f'<div class="municipio-icf"><h2>{escape(nomes.get(municipio, municipio))}</h2>{selo_icf(municipio, ranking_oficial)}</div>')
    atualizacao = tela.session_state.get("atualizacoes_sessao", {}).get(municipio, data_coleta)
    origem = "CSV da MSC" if fonte == "Arquivos enviados" else "MSC · Siconfi"
    if fonte == "Arquivos enviados":
        atualizacao = tela.session_state.get("atualizacao_importacao")
    contexto = f"{formatar_competencia(competencia)} · {origem} · Poder Executivo municipal"
    if atualizacao is not None:
        contexto += f" · Atualizado em {atualizacao:%d/%m/%Y às %H:%M} (Brasília)"
    tela.caption(contexto)
    with acoes:
        if dados["receitas_correntes"].notna().any():
            oferecer_excel("Baixar Excel", f"painel_{municipio}.xlsx", "gerar_planilha",
                           dados, municipio, nomes.get(municipio, f"Município {municipio}"), competencia,
                           principal=True)
        else:
            tela.download_button("Baixar Excel", b"", disabled=True, type="primary",
                                 icon=":material/download:", help="Baixe a MSC para habilitar a exportação.")
    status_fonte = {linha["competencia"]: linha["disponivel"] for linha in cobertura if linha["municipio"] == municipio}
    falhas = tela.session_state.get("falhas_conexao_siconfi", {})
    erro_atual = fonte != "Arquivos enviados" and any(
        falhas.get((municipio, str(competencia - deslocamento)), False) for deslocamento in range(12)
    )
    situacao = diagnosticar(dados, status_fonte if fonte != "Arquivos enviados" else {}, competencia, erro_atual)
    if situacao:
        mensagem, acao = tela.columns([4, 2], vertical_alignment="center")
        mensagem.caption(situacao)
        acao.button("Baixar dados pelo Siconfi", on_click=preparar_consulta, args=(municipio, str(competencia)), type="primary")
    comprometimento = selecionado["percentual"]
    indicadores_fiscais = secao("Indicadores fiscais", ":material/monitoring:", essencial=True)
    if indicadores_fiscais.open:
        with indicadores_fiscais:
            tela.caption(f"Acumulado de {formatar_competencia(competencia - 11)} a {formatar_competencia(competencia)}")
            colunas = tela.container(key="cartoes_fiscais").columns(4)
            faixa, mensagem_fiscal = situacao_fiscal(comprometimento)
            receita = colunas[0].container(key="cartao_receita")
            despesa = colunas[1].container(key="cartao_despesa")
            proporcao = colunas[2].container(key=f"cartao_comprometimento_{faixa}")
            margem = colunas[3].container(key=f"cartao_margem_{'excesso' if faixa == 'excesso' else 'normal'}")
            ajustada = selecionado["rcl_ajustada"]
            distancia = 54 - comprometimento
            saldo = ajustada * distancia / 100
            receita.metric(":material/payments: Receita Corrente Líquida", moeda(selecionado["rcl"], True),
                           help=f"RCL: {moeda(selecionado['rcl'])}. RCL ajustada: {moeda(ajustada)}.", border=True)
            receita.caption(f"RCL ajustada: {moeda(ajustada, True)}")
            despesa.metric(":material/account_balance_wallet: Despesa Total com Pessoal", moeda(selecionado["dtp"], True),
                           help=moeda(selecionado["dtp"]), border=True)
            proporcao.metric(":material/speed: Comprometimento da RCL ajustada", percentual(comprometimento),
                             delta=mensagem_fiscal, delta_color="off", border=True)
            margem.metric(":material/balance: Margem até o limite máximo", moeda(saldo, True),
                          delta=f"{formatar_numero(distancia)} p.p." if pd.notna(distancia) else None,
                          delta_color="off", help=f"{moeda(saldo)}. Valor negativo indica excesso.", border=True)
    limites = secao("Limites de pessoal", ":material/balance:")
    if limites.open:
        with limites:
            exibir_limites(comprometimento)
    valores_mensais = secao("Valores mensais", ":material/calendar_month:")
    if valores_mensais.open:
        with valores_mensais:
            mensal = dados[["rcl_mensal", "pessoal_liquido"]].assign(relacao=relacao_mensal(dados))
            for coluna, (campo, titulo, formato) in zip(tela.columns(3), [
                ("rcl_mensal", "RCL do mês", moeda), ("pessoal_liquido", "DLP do mês", moeda),
                ("relacao", "Relação mensal DLP / RCL", percentual),
            ]):
                valor = mensal.at[competencia, campo]
                coluna.metric(titulo, formato(valor), border=True)
                with coluna.popover("Variações"):
                    for rotulo, anterior in [("Mês anterior", competencia - 1), ("Mesmo mês do ano anterior", competencia - 12)]:
                        mostrar = "Não disponível"
                        if anterior in mensal.index and pd.notna(valor) and pd.notna(mensal.at[anterior, campo]):
                            diferenca = valor - mensal.at[anterior, campo]
                            mostrar = f"{formatar_numero(diferenca)} p.p." if campo == "relacao" else moeda(diferenca)
                        tela.caption(f"{rotulo}: {mostrar}")
            tela.caption("A relação mensal não representa o limite fiscal de 12 meses.")
            if selecionado[["rcl", "dtp"]].isna().any():
                publicados = referencias.loc[
                    referencias["municipio"].eq(municipio) & referencias["competencia"].eq(str(competencia))
                    & referencias["indicador"].isin(["rcl", "rcl_ajustada", "dtp"])
                ]
                if not publicados.empty:
                    with tela.expander("Valores oficiais publicados para a competência"):
                        tela.dataframe(publicados.assign(
                            Indicador=publicados["indicador"].map(ROTULOS),
                            Valor=publicados["valor"].map(formatar_dinheiro),
                        )[["Indicador", "Valor", "origem"]].rename(columns={"origem": "Fonte"}), hide_index=True)
    evolucao = secao("Evolução histórica", ":material/stacked_line_chart:")
    area_graficos = None
    if evolucao.open:
        with evolucao:
            exibir_evolucao(dados, competencia, municipio)
            area_graficos = tela.container()
    composicao = secao("Composição", ":material/table_chart:")
    if composicao.open:
        with composicao:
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
    if pagina == "Exportação de dados":
        with tela.sidebar:
            exportacao = dados.reset_index().rename(columns=ROTULOS).to_csv(index=False, sep=";", decimal=",")
            tela.download_button("Baixar dados da apuração (CSV)", exportacao.encode("utf-8-sig"),
                                 file_name=f"apuracao_{municipio}.csv", mime="text/csv")
            tela.caption("Use Baixar Excel no cabeçalho para exportar a planilha com fórmulas.")
    conciliacao = secao("Conciliação", ":material/fact_check:")
    if conciliacao.open:
        with conciliacao:
            exibir_conciliacao(dados, municipio, competencia, referencias)
    comparacao = secao("Comparação entre municípios", ":material/compare_arrows:")
    if comparacao.open:
        with comparacao:
            exibir_comparador(indicadores, municipios, nomes, competencia, area_graficos, ranking_oficial)
    ranking = secao("Ranking Siconfi", ":material/workspace_premium:")
    if ranking.open:
        with ranking:
            exibir_ranking(municipio, nomes, ranking_oficial)

exibir_painel()
