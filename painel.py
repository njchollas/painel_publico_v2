from pathlib import Path
from importlib import import_module
from html import escape
import json
from logging import getLogger
from queue import Empty
from threading import Lock
from unicodedata import combining, normalize

import pandas as pd
import streamlit as tela
from kedro.io import DatasetError as ErroDeDados
from requests import RequestException as ErroDeConsulta

from src.painel_fiscal_siconfi.fluxos.fiscal.fluxo import calcular_indicadores
from src.painel_fiscal_siconfi.conciliacao import comparacoes_disponiveis
from src.painel_fiscal_siconfi.base_web import (
    diagnosticar, formatar_competencia, nome_com_classificacao,
    unir_apuracoes, unir_cobertura,
)
from src.painel_fiscal_siconfi.base_coleta import INDICE_COLETAS, combinar_indices, inventariar, ler_indice, quadro_indice
from src.painel_fiscal_siconfi.siconfi import PILOTO, buscar_referencias
from src.painel_fiscal_siconfi.ranking import ARQUIVO_LOCAL as ARQUIVO_RANKING, consultar_classificacao, ler_base_ranking
from src.painel_fiscal_siconfi.economia import exibir_economia
from src.painel_fiscal_siconfi.visualizacao import (
    CORES_CONTABEIS, LIMITES_EXECUTIVO, exibir_evolucao, figuras_simulacao, exibir_monitoramento, figuras_composicao, moeda,
    mostrar_grafico, percentual, relacao_mensal, unidade_monetaria,
)


ARQUIVO_SICONFI = Path(__file__).with_name("dados_siconfi.json")
COMPETENCIA_INICIAL = "2026-07"
CORES_GRAFICO = ["#16858B", "#527DB7", "#A27123", "#8966A9"]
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


def preparar_consulta(codigo=None, competencia=None, cidades=None):
    tela.session_state["pedido_coleta"] = (
        codigo or tela.session_state.get("filtro_municipio_selecionado", "4312476"),
        competencia or tela.session_state.get("filtro_competencia_selecionada", COMPETENCIA_INICIAL),
        cidades,
    )


@tela.cache_data(show_spinner=False, max_entries=2)
def carregar_base(versao, ocultos):
    indices, avisos = [], []
    for caminho, modificacao in versao:
        try:
            indices.append(ler_indice(caminho) if modificacao is not None else None)
        except (OSError, ValueError):
            indices.append(None)
            avisos.append(f"O índice {caminho.name} está inválido ou não pôde ser lido.")
    pacote = combinar_indices(*indices, ocultos=ocultos)
    if not pacote:
        return None, pd.DataFrame(), avisos
    apuracao = quadro_indice(pacote.pop("indicadores"))
    return pacote, apuracao, avisos


def dados_da_base(indicadores, coletados):
    for dados, _, _ in coletados.values():
        indicadores = unir_apuracoes(indicadores, dados)
    return indicadores


@tela.cache_data(max_entries=32, show_spinner=False)
def dados_mensais(dados):
    return dados[["rcl_mensal", "pessoal_liquido"]].assign(relacao=relacao_mensal(dados))


@tela.cache_data(max_entries=32, show_spinner=False)
def tabela_composicao(parcelas):
    tabela = parcelas.rename(index=ROTULOS).map(formatar_dinheiro)
    return tabela.rename_axis("Componente").reset_index(name="Valor em reais")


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
    estado = "abertura_sob_demanda" if rotulo in ("Comparação entre municípios", "Simulação fiscal") else "abertura_secoes"
    geracao, padrao = tela.session_state.get(estado, (0, None))
    aberto = essencial if padrao is None else padrao
    tema = {"Indicadores fiscais": "receita", "Monitoramento da LRF": "comprometimento",
            "Valores mensais": "despesa", "Evolução histórica": "receita", "Composição contábil": "despesa",
            "Conciliação e validação": "margem", "Comparação entre municípios": "despesa",
            "Ranking Siconfi": "ranking", "Análise econômica": "receita", "Simulação fiscal": "margem"}
    return tela.expander(rotulo, icon=icone, expanded=aberto,
                         key=f"secao_{geracao}_{tema[rotulo]}_{icone.split('/')[1].strip(':')}", on_change="ignore")


def controlar_secoes(abertas):
    geracao, _ = tela.session_state.get("abertura_secoes", (0, None))
    tela.session_state["abertura_secoes"] = (geracao + 1, abertas)
    if not abertas:
        geracao, _ = tela.session_state.get("abertura_sob_demanda", (0, None))
        tela.session_state["abertura_sob_demanda"] = (geracao + 1, False)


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


comparacoes_em_cache = tela.cache_data(max_entries=24, show_spinner=False)(comparacoes_disponiveis)


def exibir_conciliacao(dados, municipio, competencia, referencias):
    consultadas = tela.session_state.setdefault("referencias_consultadas", {})
    novas = [linha for (codigo, _), linhas in consultadas.items() if codigo == municipio for linha in linhas]
    if novas:
        referencias = pd.concat([referencias, pd.DataFrame(novas, columns=COLUNAS_REFERENCIAS)], ignore_index=True)
        referencias = referencias.drop_duplicates(["municipio", "competencia", "indicador"], keep="last")
    comparacoes = comparacoes_em_cache(dados, municipio, referencias.loc[referencias["municipio"].eq(municipio)])
    if comparacoes:
        def rotular_periodo(periodo):
            parcial = comparacoes[periodo]["apurado"].isna().any()
            return f"{formatar_competencia(periodo)} · parcial" if parcial else formatar_competencia(periodo)

        periodo = selecionar_filtro(tela, "Competência da conciliação", list(comparacoes),
                                    f"competencia_conciliacao_{municipio}", str(competencia),
                                    format_func=rotular_periodo)
        tabela = comparacoes[periodo].copy()
        monetarios = tabela["indicador"].ne("percentual")
        relativa = (100 * tabela["diferenca"] / tabela["valor"].abs().where(tabela["valor"].ne(0))).where(monetarios)
        tabela["Diferença relativa"] = relativa.map(lambda v: percentual(v) if pd.notna(v) else "—")
        divergencias = tabela.loc[monetarios & tabela["diferenca"].ne(0), ["indicador", "diferenca"]].dropna()
        if not divergencias.empty:
            graficos = figuras_composicao(divergencias.set_index("indicador")["diferenca"].rename(index=ROTULOS), ())
            for _, figura in graficos:
                figura.update_layout(title="Diferença em reais · apurado menos publicado")
                mostrar_grafico(figura, "divergencias_conciliacao", "divergencias_conciliacao")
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
        tela.dataframe(tabela[["indicador", "apurado", "valor", "diferenca", "Diferença relativa", "situacao", "origem"]].rename(columns={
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
    tela.download_button(rotulo, lambda: gerar(*argumentos), file_name=arquivo, on_click="ignore",
                         type="primary" if principal else "secondary", icon=":material/download:",
                         mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@tela.cache_data(max_entries=4, show_spinner="Apurando os dados da MSC…")
def processar(arquivos):
    return calcular_indicadores(arquivos)


@tela.cache_resource
def trava_coleta():
    return Lock()


def iniciar_consulta(cidades, meses, tarefas, estados, indicadores):
    from src.painel_fiscal_siconfi.coleta_web import ColetaWeb

    trava = trava_coleta()
    if not trava.acquire(blocking=False):
        tela.info("Outra coleta está em andamento neste servidor. Tente novamente quando terminar.")
        return False
    try:
        coleta = ColetaWeb(cidades, meses, trava, tarefas, indicadores)
        coleta.trabalho.start()
    except RuntimeError:
        trava.release()
        tela.error("Não foi possível iniciar a coleta.")
        return False
    tela.session_state["coleta_web"] = coleta
    tela.session_state["plano_coleta"] = (cidades, meses)
    tela.session_state["estados_coleta"] = estados
    tela.session_state["progresso_coleta"] = (0.0, "Preparando a consulta…")
    tela.session_state["avisos_coleta"] = []
    tela.session_state.setdefault("coletas_ocultas", set()).difference_update(cidades)
    tela.session_state.pop("pedido_coleta", None)
    return True


@tela.dialog("Configurar coleta pelo Siconfi", width="large", dismissible=False)
def configurar_coleta(nomes, indicadores, ranking):
    codigo, competencia, preselecionadas = tela.session_state["pedido_coleta"]
    competencia = pd.Period(competencia, freq="M")
    tela.html(f'<div class="municipio-icf"><strong>{escape(nomes.get(codigo, codigo))}</strong>{selo_icf(codigo, ranking)}</div>')
    cidades = tela.multiselect("Municípios para baixar", ordenar_municipios(nomes, nomes),
                               default=preselecionadas or ([codigo] if codigo in nomes else []), max_selections=4,
                               format_func=lambda item: nome_com_classificacao(item, nomes, ranking))
    opcoes = [12, 24, 36, 60, "Personalizado"]
    quantidade = tela.selectbox("Período da coleta", opcoes, index=1,
                                format_func=lambda opcao: f"{opcao} meses" if isinstance(opcao, int) else opcao)
    limite = max(competencia, pd.Timestamp.now(tz="America/Sao_Paulo").tz_localize(None).to_period("M") - 1)
    inicio = competencia - (quantidade - 1 if isinstance(quantidade, int) else 23)
    fim = competencia
    if quantidade == "Personalizado":
        esquerda, direita = tela.columns(2)
        data_inicio = esquerda.date_input("Competência inicial", inicio.start_time.date(), max_value=limite.end_time.date(), format="DD/MM/YYYY")
        data_fim = direita.date_input("Competência final", fim.start_time.date(), max_value=limite.end_time.date(), format="DD/MM/YYYY")
        inicio, fim = pd.Period(data_inicio, freq="M"), pd.Period(data_fim, freq="M")
    meses = pd.period_range(inicio, fim, freq="M")
    tela.caption(f"Janela de {formatar_competencia(inicio)} a {formatar_competencia(fim)}.")
    somente_ausentes = tela.checkbox("Baixar somente competências ausentes", value=True,
                                     help="Arquivos ou registros incompletos e inválidos também serão consultados.")
    validas = {"arquivo válido", "registro válido"}
    tarefas, estados, linhas = {}, {}, []
    for cidade in cidades:
        inventario = inventariar(indicadores, cidade, meses)
        tarefas[cidade] = [mes for mes, estado in inventario.items() if not somente_ausentes or estado not in validas]
        for mes, estado in inventario.items():
            baixar = mes in tarefas[cidade]
            estados[cidade, str(mes)] = "pendente" if baixar else "reaproveitada"
            linhas.append({"Município": nomes[cidade], "Competência": formatar_competencia(mes),
                           "Base local": estado, "Ação": "Consultar" if baixar else "Reaproveitar"})
    if not len(meses):
        tela.warning("A competência inicial deve ser anterior ou igual à final.")
    if linhas:
        disponiveis = sum(linha["Base local"] in validas for linha in linhas)
        pendentes = sum(map(len, tarefas.values()))
        tela.caption(f"{disponiveis} de {len(linhas)} competências válidas na base. {pendentes} consultas planejadas.")
        tela.dataframe(pd.DataFrame(linhas), hide_index=True, height=230)
    cancelar, iniciar = tela.columns(2)
    if cancelar.button("Cancelar"):
        tela.session_state.pop("pedido_coleta", None)
        tela.rerun()
    if iniciar.button("Iniciar coleta", type="primary", disabled=not cidades or not len(meses)):
        if iniciar_consulta({cidade: nomes[cidade] for cidade in cidades}, meses, tarefas, estados, indicadores):
            tela.rerun()


@tela.fragment(run_every=1)
def acompanhar_coleta(indicadores):
    coleta = tela.session_state.get("coleta_web")
    avisos = tela.session_state.setdefault("avisos_coleta", [])
    estados = tela.session_state.get("estados_coleta", {})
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
            elif tipo == "estado":
                chave, estado = valor
                estados[chave] = estado
                erros = tela.session_state.setdefault("falhas_conexao_siconfi", {})
                if estado == "erro de conexão":
                    erros[chave] = True
                else:
                    erros.pop(chave, None)
            elif tipo == "resultado":
                codigo, dados = valor
                coletados = tela.session_state.setdefault("consultas_siconfi", {})
                apuracao, meses, referencias = dados
                anterior, cobertura_anterior, referencias_anteriores = coletados.get(codigo, (pd.DataFrame(), [], []))
                publicados = {(linha["competencia"], linha["indicador"]): linha
                              for linha in [*referencias_anteriores, *referencias]}
                coletados[codigo] = (unir_apuracoes(anterior, apuracao), unir_cobertura(cobertura_anterior, meses),
                                     list(publicados.values()))
                tela.session_state.setdefault("atualizacoes_sessao", {})[codigo] = pd.Timestamp.now(tz="America/Sao_Paulo")
            elif tipo == "cobertura":
                tela.session_state["tentativas_siconfi"] = unir_cobertura(tela.session_state.get("tentativas_siconfi", []), valor)
            else:
                avisos.append(valor)
        progresso, mensagem = tela.session_state["progresso_coleta"]
        tela.progress(progresso, text=mensagem)
        if tela.button("Cancelar coleta", disabled=coleta.cancelamento.is_set()):
            coleta.cancelamento.set()
        if coleta.cancelamento.is_set():
            tela.caption("Cancelamento solicitado. A requisição em andamento pode precisar terminar.")
    for mensagem in avisos:
        tela.warning(mensagem)
    cidades, meses = tela.session_state.get("plano_coleta", ({}, []))
    if estados:
        contagem = pd.Series(list(estados.values())).value_counts()
        resumo = " · ".join(f"{contagem.get(estado, 0)} {rotulo}" for estado, rotulo in [
            ("coletada", "coletadas"), ("reaproveitada", "reaproveitadas"),
            ("indisponível na fonte", "indisponíveis"), ("erro de conexão", "falhas de conexão"),
            ("erro de processamento", "erros de processamento"), ("pendente", "pendentes"),
        ])
        with tela.expander("Resumo da coleta", expanded=coleta is not None):
            tela.caption(resumo)
            linhas = [{"Município": cidades[codigo], "Competência": formatar_competencia(mes), "Resultado": estado}
                      for (codigo, mes), estado in estados.items()]
            tela.dataframe(pd.DataFrame(linhas), hide_index=True, height=210)
            falhas = {"indisponível na fonte", "erro de conexão", "erro de processamento"}
            tarefas = {codigo: [mes for mes in meses if estados[codigo, str(mes)] in falhas] for codigo in cidades}
            if coleta is None and any(tarefas.values()) and tela.button("Tentar novamente somente as falhas"):
                novos = {chave: "pendente" if estado in falhas else estado for chave, estado in estados.items()}
                if iniciar_consulta(cidades, meses, tarefas, novos, indicadores):
                    tela.rerun()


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
        tela.session_state.setdefault("coletas_ocultas", set()).update(apagar)
        tela.session_state["aviso_exclusao"] = f"Dados da sessão excluídos para {len(apagar)} município(s)."
        tela.rerun()
    tela.caption("A exclusão oculta a coleta nesta sessão. A base pública, as matrizes gravadas e as exportações permanecem disponíveis.")


def preparar_valores(serie, percentual):
    serie = serie.copy()
    serie["Total"] = serie["Valor"].map(
        lambda valor: None if pd.isna(valor) else
        f"{formatar_numero(valor)}%" if percentual else formatar_dinheiro(valor)
    )
    serie["Rótulo"] = serie["Valor"].map(
        lambda valor: "" if pd.isna(valor) else
        f"{formatar_numero(valor)}%" if percentual else moeda(valor, True)
    )
    divisor, sufixo = unidade_monetaria(serie["Valor"]) if not percentual else (1, "%")
    serie["Valor"] = serie["Valor"] / divisor
    return serie, "Percentual (%)" if percentual else f"R$ {sufixo}".rstrip()


def desenhar_grafico(dados, percentual=False, referencia=None):
    import altair as alt

    serie = dados.rename_axis("Competência").reset_index().melt(
        id_vars="Competência", var_name="Série", value_name="Valor"
    )
    serie["Mês"] = serie["Competência"].map(formatar_competencia)
    serie, unidade = preparar_valores(serie, percentual)
    base = alt.Chart(serie).encode(
        x=alt.X("Competência:T", axis=alt.Axis(labelExpr="['jan','fev','mar','abr','mai','jun','jul','ago','set','out','nov','dez'][month(datum.value)] + timeFormat(datum.value, '/%y')",
                                                   tickCount=dict(interval="month", step=max(1, (len(dados)+7)//8)), grid=False), title=None),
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
        pontos = pontos.encode(size=alt.condition(alt.datum["Mês"] == formatar_competencia(referencia),
                                                  alt.value(125), alt.value(42)))
        linhas = guia + linhas
    tela.altair_chart(
        (linhas + pontos).properties(height=300).configure_view(stroke=None)
        .configure_axis(domain=False, ticks=False, labelPadding=8, gridOpacity=0.18),
        width="stretch",
    )


def desenhar_comparacao(valores, percentual, cores):
    import altair as alt

    dados, unidade = preparar_valores(valores.dropna().rename("Valor").rename_axis("Município").reset_index(), percentual)
    dados = dados.sort_values("Valor", ascending=False)
    if dados.empty:
        tela.info("Não há valores para este indicador no mês selecionado.")
        return
    base = alt.Chart(dados).encode(
        y=alt.Y("Município:N", sort=list(dados["Município"]), title=None, axis=alt.Axis(labelLimit=210)),
        x=alt.X("Valor:Q", title=unidade, axis=alt.Axis(tickCount=5),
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


@tela.cache_data(max_entries=12, show_spinner=False)
def preparar_comparacao(selecao, escolhidos, mes, indicador):
    selecionado = selecao[selecao["competencia"].eq(mes)].set_index("municipio").reindex(escolhidos)
    serie = selecao.pivot(index="competencia", columns="municipio", values=indicador)
    if not serie.empty:
        serie = serie.reindex(pd.period_range(serie.index.min(), serie.index.max(), freq="M"))
    return selecionado, serie.reindex(columns=escolhidos)


def exibir_comparador(indicadores, municipios, nomes, mes, principal, ranking):
    anterior = tela.session_state.get("referencia_comparacao", principal)
    escolhidos = tela.session_state.get("filtro_cidades_comparadas", [])
    desejados = [principal, *(codigo for codigo in escolhidos if codigo not in (anterior, principal) and codigo in municipios)]
    tela.session_state["referencia_comparacao"] = principal
    if desejados != escolhidos:
        tela.session_state["filtro_cidades_comparadas"] = desejados[:4]
    escolhidos = tela.multiselect(
        "Municípios da comparação", municipios, max_selections=4,
        format_func=lambda codigo: nome_com_classificacao(codigo, nomes, ranking),
        placeholder="Digite o nome de um município",
        filter_mode="fuzzy", key="filtro_cidades_comparadas",
    )
    pedido = (tuple(escolhidos), mes)
    if tela.button("Comparar municípios", disabled=len(escolhidos) < 2):
        tela.session_state["pedido_comparacao"] = pedido
    if len(escolhidos) < 2 or tela.session_state.get("pedido_comparacao") != pedido:
        return
    selecao = indicadores[indicadores["municipio"].isin(escolhidos)]
    tela.caption(f"Competência comparada: {formatar_competencia(mes)}")
    janela = tela.radio("Período dos valores", ["Acumulado de 12 meses", "Parcelas do mês"], horizontal=True)
    colunas = ["rcl", "rcl_ajustada", "dtp", "percentual"] if janela.startswith("Acumulado") else ["rcl_mensal", "pessoal_liquido"]
    indicador = tela.selectbox("Indicador dos gráficos", colunas, index=len(colunas) - 1,
                               format_func=lambda codigo: NOMES_GRAFICO[codigo])
    selecionado, serie = preparar_comparacao(selecao, escolhidos, mes, indicador)
    nomes_selecionados = [nomes.get(codigo, codigo) for codigo in escolhidos]
    valores_mes = selecionado[indicador].rename(index=lambda codigo: nomes.get(codigo, codigo))
    faltam = selecionado.index[selecionado[indicador].isna()].tolist()
    if faltam:
        tela.caption("Sem valor nessa competência: " + ", ".join(nomes.get(codigo, codigo) for codigo in faltam) + ".")
        tela.button("Baixar dados pelo Siconfi", key="baixar_comparacao", on_click=preparar_consulta,
                    args=(faltam[0], str(mes), faltam), disabled=tela.session_state.get("coleta_web") is not None)
    tabela = selecionado[colunas].copy()
    for coluna in colunas:
        tabela[coluna] = tabela[coluna].map(
            (lambda valor: "Indisponível" if pd.isna(valor) else f"{formatar_numero(valor)}%")
            if coluna == "percentual" else formatar_dinheiro
        )
    tabela.index = [nomes.get(codigo, f"Município {codigo}") for codigo in tabela.index]
    serie = serie.rename(columns=lambda codigo: nomes.get(codigo, codigo))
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


def exibir_gerenciamento(pagina, pacote, nomes):
    with tela.sidebar:
        ativa = tela.session_state.get("coleta_web") is not None
        if pagina == "Atualização pelo Siconfi":
            tela.button("Baixar dados pelo Siconfi", on_click=preparar_consulta, key="baixar_atualizacao", disabled=ativa)
        if pagina == "Base de dados":
            if pacote:
                tela.caption(f"Base compartilhada · {len(pacote['nomes'])} municípios")
            tela.button("Baixar dados pelo Siconfi", on_click=preparar_consulta, key="baixar_base", disabled=ativa)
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


def exibir_memoria(dados, competencia):
    janela = dados.reindex(pd.period_range(end=competencia, periods=12, freq="M"))
    atual = dados.loc[competencia]
    with tela.expander("Memória de cálculo"):
        tela.markdown(
            "**RCL** = receitas correntes − deduções da receita, incluindo o tratamento do Fundeb. "
            "**RCL ajustada** = RCL − ajustes de emendas e agentes de saúde. "
            "**DTP** = soma da despesa líquida mensal com pessoal + restos a pagar considerados. "
            "**Comprometimento** = DTP ÷ RCL ajustada."
        )
        campos = ["receitas_correntes", "deducoes_receita", "rcl_mensal", "rcl_ajustada_mensal",
                  "pessoal_bruto", "deducoes_pessoal", "pessoal_liquido"]
        tabela = janela[campos + ["restos_dezembro", "cancelamentos_restos"]].rename(columns={
            **ROTULOS, "rcl_ajustada_mensal": "RCL ajustada do mês",
            "restos_dezembro": "Inscrição líquida de dezembro", "cancelamentos_restos": "Cancelamentos vinculados",
        })
        tabela.index = tabela.index.map(formatar_competencia)
        tela.dataframe(tabela.map(lambda v: moeda(v) if pd.notna(v) else "—"), width="stretch")
        tela.caption(f"Restos considerados no fechamento: {moeda(atual['restos_considerados'])}.")
        tela.markdown(
            "**Receita:** contas 6212, 62132/33/38/39 e 6213101. Filtros por natureza da receita (NR), "
            "fonte (FR) e acompanhamento (CO), incluindo previdência, Fundeb, emendas e fontes vinculadas.\n\n"
            "**Pessoal:** contas 6221303/04/07, controles 86331/32, natureza da despesa (ND), poder/órgão (PO), "
            "fonte (FR) e acompanhamento (CO). As exclusões abrangem indenizações, inativos e pensionistas "
            "com recursos vinculados e despesas de agentes de saúde, conforme os filtros do motor.\n\n"
            "**Restos a pagar:** saldos de 6221305/06 em dezembro e cancelamentos vinculados de 6319, "
            "considerando ano da inscrição (AI), função/subfunção (FS) e demais dimensões da inscrição."
        )
        tela.caption("[MSC e demonstrativos publicados no Siconfi](https://apidatalake.tesouro.gov.br/docs/siconfi/)")


@tela.fragment
def exibir_simulacao(atual, municipio, competencia):
    receita, despesa = map(float, atual[["rcl_ajustada", "dtp"]])
    prefixo = f"simulacao_{municipio}_{competencia}_{receita}_{despesa}"
    chave_edicao = f"{prefixo}_edicao"
    chave_ajustes = f"{prefixo}_ajustes"
    edicao = tela.session_state.get(chave_edicao, 0)
    ajuste_rcl, ajuste_dtp = tela.session_state.get(chave_ajustes, (0., 0.))

    def aplicar_cenario(percentual_rcl, percentual_dtp):
        tela.session_state[chave_ajustes] = (receita * percentual_rcl / 100, despesa * percentual_dtp / 100)
        tela.session_state[chave_edicao] = edicao + 1

    tela.caption(f"Base apurada · RCL ajustada {moeda(receita)} · DTP {moeda(despesa)} · {percentual(atual['percentual'])}")
    modo = tela.radio("Unidade dos ajustes", ["Percentual", "Valor absoluto"], horizontal=True, key=f"{prefixo}_modo")
    with tela.popover("Cenários rápidos"):
        for rotulo, ajustes in (("Queda da arrecadação · RCL −5%", (-5., 0.)),
                               ("Reajuste de pessoal · DTP +5%", (0., 5.)),
                               ("Expansão · RCL e DTP +5%", (5., 5.)),
                               ("Estresse · RCL −10% e DTP +10%", (-10., 10.))):
            tela.button(rotulo, on_click=aplicar_cenario, args=ajustes, key=f"{prefixo}_{rotulo}")
    esquerda, direita = tela.columns(2)
    chave = f"{prefixo}_{modo}_{edicao}"
    if modo == "Percentual":
        valores = (100 * ajuste_rcl / receita, 100 * ajuste_dtp / despesa if despesa else 0.)
        if any(abs(valor) > 30 for valor in valores):
            tela.caption("O modo percentual limita os ajustes a ±30%.")
        inicial_rcl, inicial_dtp = [min(30., max(-30., round(valor*2)/2)) for valor in valores]
        ajuste_rcl = receita * esquerda.slider("Variação da RCL ajustada (%)", -30., 30., inicial_rcl, .5, key=chave+"_rcl") / 100
        ajuste_dtp = despesa * direita.slider("Variação da DTP (%)", -30., 30., inicial_dtp, .5, key=chave+"_dtp") / 100
    else:
        ajuste_rcl = esquerda.number_input("Ajuste da RCL (R$)", min_value=min(0., -receita + .01),
                                          value=ajuste_rcl, step=1000., key=chave+"_rcl")
        ajuste_dtp = direita.number_input("Ajuste da DTP (R$)", min_value=-despesa,
                                          value=ajuste_dtp, step=1000., key=chave+"_dtp")
    tela.session_state[chave_ajustes] = (ajuste_rcl, ajuste_dtp)
    tela.button("Restaurar valores apurados", on_click=aplicar_cenario, args=(0., 0.), key=f"{prefixo}_restaurar")
    receita_simulada, despesa_simulada = receita + ajuste_rcl, despesa + ajuste_dtp
    if receita_simulada > 0 and despesa_simulada >= 0:
        comprometimento = 100 * despesa_simulada / receita_simulada
        apurado = atual["percentual"]
        colunas = tela.columns(3)
        colunas[0].metric("RCL ajustada simulada", moeda(receita_simulada, True), moeda(receita_simulada - receita, True))
        colunas[1].metric("DTP simulada", moeda(despesa_simulada, True), moeda(despesa_simulada - despesa, True), delta_color="inverse")
        faixa, descricao = situacao_fiscal(comprometimento)
        with colunas[2].container(key=f"cartao_comprometimento_{faixa}_simulacao"):
            tela.metric("Comprometimento simulado", percentual(comprometimento),
                        f"{formatar_numero(comprometimento - apurado)} p.p.", delta_color="off", border=True)
        tela.caption(f"Situação simulada · {descricao}")
        for coluna, (nome, limite, _) in zip(tela.columns(3), LIMITES_EXECUTIVO):
            margem = receita_simulada * limite/100 - despesa_simulada
            diferenca = margem - (receita * limite/100 - despesa)
            coluna.metric(f"Margem simulada · {nome}", moeda(margem, True), moeda(diferenca, True))
            coluna.caption(f"Margem apurada {moeda(receita * limite/100 - despesa, True)} · {formatar_numero(limite - comprometimento)} p.p. até o limite · {formatar_numero(apurado - comprometimento)} p.p. ante a base")
        for chave, figura in figuras_simulacao(receita, despesa, receita_simulada, despesa_simulada, apurado, comprometimento):
            mostrar_grafico(figura, chave, chave)


def exibir_painel():
    tela.set_page_config(page_title="Painel Fiscal Municipal 3.0", layout="wide")
    estilo = Path(__file__).with_name("estilos.css")
    tela.html(estilo)
    tela.html("""<script>
    (() => {
      const app = document.querySelector(".stApp");
      if (!app || app.dataset.observandoTema) return;
      app.dataset.observandoTema = "sim";
      const atualizar = () => {
        const canais = getComputedStyle(app).backgroundColor.match(/[0-9.]+/g)?.slice(0, 3).map(Number);
        if (canais?.length === 3) {
          app.dataset.temaPainel = canais[0]*.2126 + canais[1]*.7152 + canais[2]*.0722 < 128 ? "dark" : "light";
        }
      };
      let pendente = 0;
      const observar = () => {
        if (pendente) return;
        pendente = requestAnimationFrame(() => { pendente = 0; atualizar(); });
      };
      const observador = new MutationObserver(observar);
      observador.observe(app, {attributes: true, attributeFilter: ["class", "style"]});
      observador.observe(document.documentElement, {attributes: true, attributeFilter: ["class", "style"]});
      observador.observe(document.head, {childList: true, subtree: true, attributes: true});
      atualizar();
    })();
    </script>""", unsafe_allow_javascript=True)
    titulo, expandir, recolher, acoes = tela.columns([4, 1, 1, 1], vertical_alignment="center")
    titulo.title("Painel Fiscal Municipal")
    titulo.caption("Inteligência de dados e contabilidade pública")
    expandir.button("Expandir tudo", on_click=controlar_secoes, args=(True,), type="tertiary")
    recolher.button("Recolher tudo", on_click=controlar_secoes, args=(False,), type="tertiary")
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
    versao = []
    for caminho in (ARQUIVO_SICONFI, INDICE_COLETAS):
        try:
            atributos = caminho.stat()
            versao.append((caminho, (atributos.st_mtime_ns, atributos.st_size)))
        except FileNotFoundError:
            versao.append((caminho, None))
        except OSError:
            versao.append((caminho, None))
            tela.sidebar.warning(f"O índice {caminho.name} não pôde ser lido.")
    pacote, apuracao_base, avisos = carregar_base(tuple(versao), tuple(sorted(tela.session_state.get("coletas_ocultas", ()))))
    for aviso in avisos:
        tela.sidebar.warning(aviso)
    if pacote:
        nomes.update(pacote["nomes"])
        if pacote["referencias"]:
            referencias = pd.DataFrame(pacote["referencias"])
    coletados = tela.session_state.get("consultas_siconfi", {})
    exibir_gerenciamento(pagina, pacote, nomes)
    origens = ["Base Siconfi e dados da sessão"]
    if "indicadores_importados" in tela.session_state:
        origens.append("Arquivos enviados")
    fonte = tela.sidebar.selectbox("Origem dos dados", origens) if len(origens) > 1 else origens[0]
    data_coleta = None
    if fonte != "Arquivos enviados":
        indicadores = dados_da_base(apuracao_base, coletados)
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
    apuracoes_coleta = dados_da_base(apuracao_base, coletados) if fonte == "Arquivos enviados" else indicadores
    if tela.session_state.get("coleta_web") is not None or tela.session_state.get("estados_coleta"):
        acompanhar_coleta(apuracoes_coleta)
    if tela.session_state.get("pedido_coleta") and tela.session_state.get("coleta_web") is None:
        configurar_coleta(nomes, apuracoes_coleta, ranking_oficial)
    with acoes:
        if dados["receitas_correntes"].notna().any():
            oferecer_excel("Baixar Excel", f"painel_{municipio}.xlsx", "gerar_planilha",
                           dados, municipio, nomes.get(municipio, f"Município {municipio}"), competencia,
                           principal=True)
    status_fonte = {linha["competencia"]: linha["disponivel"] for linha in cobertura if linha["municipio"] == municipio}
    falhas = tela.session_state.get("falhas_conexao_siconfi", {})
    erro_atual = fonte != "Arquivos enviados" and any(
        falhas.get((municipio, str(competencia - deslocamento)), False) for deslocamento in range(12)
    )
    situacao = diagnosticar(dados, status_fonte if fonte != "Arquivos enviados" else {}, competencia, erro_atual)
    if situacao:
        mensagem, acao = tela.columns([4, 2], vertical_alignment="center")
        mensagem.caption(situacao)
        acao.button("Baixar dados pelo Siconfi", on_click=preparar_consulta, args=(municipio, str(competencia)),
                    type="primary", disabled=tela.session_state.get("coleta_web") is not None)
    comprometimento = selecionado["percentual"]
    if selecionado[["rcl", "dtp"]].notna().any():
        with secao("Indicadores fiscais", ":material/monitoring:", essencial=True):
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
            if pd.notna(selecionado["rcl"]):
                receita.metric(":material/payments: Receita Corrente Líquida", moeda(selecionado["rcl"], True),
                               help=f"RCL: {moeda(selecionado['rcl'])}. RCL ajustada: {moeda(ajustada)}.", border=True)
                receita.caption(f"RCL ajustada: {moeda(ajustada, True)}")
            if pd.notna(selecionado["dtp"]):
                despesa.metric(":material/account_balance_wallet: Despesa Total com Pessoal", moeda(selecionado["dtp"], True),
                               help=moeda(selecionado["dtp"]), border=True)
            if pd.notna(comprometimento):
                proporcao.metric(":material/speed: Comprometimento da RCL ajustada", percentual(comprometimento),
                                 delta=mensagem_fiscal, delta_color="off", border=True)
                margem.metric(":material/balance: Margem até o limite máximo", moeda(saldo, True),
                              delta=f"{formatar_numero(distancia)} p.p.",
                              delta_color="off", help=f"{moeda(saldo)}. Valor negativo indica excesso.", border=True)
            exibir_memoria(dados, competencia)
    if dados["percentual"].notna().any():
        with secao("Monitoramento da LRF", ":material/balance:"):
            exibir_monitoramento(dados, competencia, municipio, situacao_fiscal(comprometimento)[1])
    if dados[["rcl_mensal", "pessoal_liquido", "rcl", "dtp"]].notna().any().any():
        with secao("Evolução histórica", ":material/stacked_line_chart:"):
            exibir_evolucao(dados, competencia, municipio)
    if dados[["rcl", "dtp"]].notna().any().any():
        with secao("Análise econômica", ":material/query_stats:"):
            exibir_economia(dados, competencia, municipio)
    if selecionado[["rcl", "dtp", "receitas_correntes", "pessoal_bruto", "deducoes_receita", "deducoes_pessoal"]].notna().any():
        with secao("Composição contábil", ":material/table_chart:"):
            campos = ["receitas_correntes", "deducoes_receita", "rcl_mensal", "pessoal_bruto",
                      "terceirizacao", "deducoes_pessoal", "indenizacoes", "inativos_vinculados",
                      "agentes_vinculados", "pessoal_liquido", "restos_considerados"]
            janela = dados.reindex(pd.period_range(end=competencia, periods=12, freq="M"))
            receita = janela["receitas_correntes"].sum(min_count=12)
            saldo_rcl = selecionado["rcl"]
            deducao_receita = janela["deducoes_receita"].sum(min_count=12)
            ajuste_rcl = selecionado["rcl_ajustada"] - saldo_rcl
            bruta = janela["pessoal_bruto"].sum(min_count=12)
            deducoes = janela["deducoes_pessoal"].sum(min_count=12)
            discriminadas = janela[["indenizacoes", "inativos_vinculados", "agentes_vinculados"]].sum(min_count=12)
            # Séries restauradas de Excel podem conter só o total de exclusões.
            if discriminadas.notna().all() and pd.notna(deducoes) and round(discriminadas.sum() * 100) == round(deducoes * 100):
                rotulos_exclusoes = ("Indenizações", "Inativos vinculados", "Agentes vinculados")
                valores_exclusoes = tuple(-discriminadas)
            else:
                rotulos_exclusoes, valores_exclusoes = ("Exclusões apuradas",), (-deducoes,)
            cores = CORES_CONTABEIS
            passos = (
                ("rcl_ajustada", "Formação da RCL ajustada · 12 meses",
                 ("Receitas correntes", "Deduções líquidas", "Subtotal da RCL", "Ajustes legais", "RCL ajustada"),
                 (receita, -deducao_receita, saldo_rcl, ajuste_rcl, selecionado["rcl_ajustada"]),
                 (cores["receitas_correntes"], cores["deducoes_receita"], cores["rcl_mensal"], cores["deducoes_receita"], cores["rcl_ajustada"]), (2,)),
                ("dtp", "Formação da DTP · 12 meses",
                 ("Pessoal bruto", *rotulos_exclusoes, "Subtotal da despesa líquida", "Restos a pagar", "DTP"),
                 (bruta, *valores_exclusoes, janela["pessoal_liquido"].sum(min_count=12), selecionado["restos_considerados"], selecionado["dtp"]),
                 (cores["pessoal_bruto"], *[cores["deducoes_pessoal"]]*len(rotulos_exclusoes),
                  cores["pessoal_liquido"], cores["restos_considerados"], cores["dtp"]), (1 + len(rotulos_exclusoes),)),
            )
            rotulos_componentes = {**ROTULOS, "rcl_mensal": "RCL · subtotal", "pessoal_liquido": "Despesa líquida com pessoal · subtotal"}
            cores_componentes = {rotulos_componentes[campo]: cores[campo] for campo in campos if campo in cores}
            parcelas = selecionado[[campo for campo in campos if campo in cores]].dropna().rename(index=rotulos_componentes)
            naturezas = {
                "receitas_correntes": "Receita · ponto de partida da RCL ajustada",
                "deducoes_receita": "Dedução líquida · integra o cálculo da RCL",
                "rcl_mensal": "Subtotal de receita · parcela da RCL antes dos ajustes",
                "pessoal_bruto": "Despesa · ponto de partida da DTP",
                "deducoes_pessoal": "Exclusão · reduz a despesa bruta de pessoal",
                "pessoal_liquido": "Subtotal de despesa · parcela mensal da DTP",
                "restos_considerados": "Ajuste · saldo líquido de restos a pagar incorporado à DTP",
            }
            graficos = dict(figuras_composicao(parcelas, passos, cores_componentes,
                                             {rotulos_componentes[campo]: texto for campo, texto in naturezas.items()}))
            componentes = graficos.pop("componentes", None)
            if graficos:
                for coluna, (chave, figura) in zip(tela.columns(2) if len(graficos) > 1 else [tela.container()], graficos.items()):
                    with coluna:
                        mostrar_grafico(figura, f"composicao_{chave}", f"composicao_{chave}")
            if componentes is not None:
                tela.caption("Principais parcelas da competência usadas na RCL ajustada e na DTP. RCL e despesa líquida são subtotais.")
                mostrar_grafico(componentes, "composicao_componentes", "composicao_componentes")
            if selecionado[campos].notna().any():
                with tela.expander("Ver parcelas da competência"):
                    tela.dataframe(tabela_composicao(selecionado[campos]), hide_index=True)
    tem_referencias_mensais = (referencias["municipio"].eq(municipio) & referencias["competencia"].eq(str(competencia))
                              & referencias["indicador"].isin(["rcl", "rcl_ajustada", "dtp"])).any()
    if selecionado[["rcl_mensal", "pessoal_liquido"]].notna().any() or tem_referencias_mensais:
        with secao("Valores mensais", ":material/calendar_month:"):
            mensal = dados_mensais(dados)
            for coluna, (campo, titulo, formato) in zip(tela.columns(3), [
                ("rcl_mensal", "RCL do mês", moeda), ("pessoal_liquido", "DLP do mês", moeda),
                ("relacao", "Relação mensal DLP / RCL", percentual),
            ]):
                valor = mensal.at[competencia, campo]
                if pd.isna(valor):
                    continue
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
    if pagina == "Exportação de dados" and dados["receitas_correntes"].notna().any():
        with tela.sidebar:
            exportacao = dados.reset_index().rename(columns=ROTULOS).to_csv(index=False, sep=";", decimal=",")
            tela.download_button("Baixar dados da apuração (CSV)", exportacao.encode("utf-8-sig"),
                                 file_name=f"apuracao_{municipio}.csv", mime="text/csv", on_click="ignore")
            tela.caption("Use Baixar Excel no cabeçalho para exportar a planilha com fórmulas.")
    conciliacao = secao("Conciliação e validação", ":material/fact_check:")
    with conciliacao:
        exibir_conciliacao(dados, municipio, competencia, referencias)
    with secao("Ranking Siconfi", ":material/workspace_premium:"):
        exibir_ranking(municipio, nomes, ranking_oficial)
    if pd.notna(comprometimento) and selecionado["dtp"] >= 0:
        with secao("Simulação fiscal", ":material/tune:"):
            exibir_simulacao(selecionado, municipio, competencia)
    with secao("Comparação entre municípios", ":material/compare_arrows:"):
        exibir_comparador(indicadores, municipios, nomes, competencia, municipio, ranking_oficial)

exibir_painel()
