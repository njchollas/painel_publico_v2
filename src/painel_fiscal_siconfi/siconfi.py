import csv
from contextvars import ContextVar
from decimal import Decimal
from io import StringIO
from time import monotonic, sleep
from threading import Lock

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import InvalidHeader
from urllib3.util import Retry


ENDERECO = "https://apidatalake.tesouro.gov.br/ords/cdwhprd/siconfi/tt/"
INTERVALO_CONSULTAS = 1.0
_proxima_consulta = 0.0
_controle_consultas = Lock()
CANCELAMENTO = ContextVar("cancelamento_siconfi", default=None)
PILOTO = {"4312476": "Morro Reuter (RS)", "4314423": "Picada Café (RS)"}
CONSULTAS = (
    ("msc_orcamentaria", 6, "period_change", ("6212", "6213", "6221303", "6221304", "6221307", "6319")),
    ("msc_controle", 8, "period_change", ("86331", "86332")),
    ("msc_orcamentaria", 6, "ending_balance", ("6221305", "6221306")),
)
CONTAS_RREO = {
    "RREO3ReceitaCorrenteLiquida": "rcl",
    "RREO3ReceitaCorrenteLiquidaAjustadaParaCalculoDosLimitesDaDespesaComPessoal": "rcl_ajustada",
}
CONTAS_RGF = {
    "DespesaComPessoalBruta": "pessoal_bruto",
    "DespesaComPessoalDecorrenteDeTerceirizacaoPorSubstituicaoBruta": "terceirizacao",
    "DespesaComPessoalNaoComputada": "deducoes_pessoal",
    "DespesaComPessoalNaoComputadaIndenizacaoDemissaoVoluntaria": "indenizacoes",
    "DespesaComPessoalNaoComputadaInativosEPensionistasComRecursosVinculados": "inativos_vinculados",
    "AgentesComunitariosDeSaudeEDeCombateAsEndemiasComRecursosVinculados": "agentes_vinculados",
    "DespesaComPessoalLiquida": "pessoal_liquido",
}


class ColetaCancelada(Exception):
    """Sinaliza o encerramento solicitado pelo usuário."""


def verificar_cancelamento():
    evento = CANCELAMENTO.get()
    if evento is not None and evento.is_set():
        raise ColetaCancelada


def solicitar_pagina(sessao, rota, parametros):
    verificar_cancelamento()
    with _controle_consultas:
        return _solicitar_pagina(sessao, rota, parametros)


def _solicitar_pagina(sessao, rota, parametros):
    global _proxima_consulta
    for tentativa in range(5):
        verificar_cancelamento()
        espera = _proxima_consulta - monotonic()
        if espera > 0:
            evento = CANCELAMENTO.get()
            if evento is None:
                sleep(espera)
            else:
                evento.wait(espera)
                verificar_cancelamento()
        _proxima_consulta = monotonic() + INTERVALO_CONSULTAS
        resposta = sessao.get(ENDERECO + rota, params=parametros, timeout=(10, 45))
        if resposta.status_code != 429:
            resposta.raise_for_status()
            return resposta.json()
        if tentativa == 4:
            resposta.raise_for_status()
        try:
            espera_servidor = Retry().get_retry_after(resposta.raw)
        except InvalidHeader:
            espera_servidor = None
        espera = max(30 * (2 ** tentativa), espera_servidor or 0)
        _proxima_consulta = monotonic() + espera
        print(f"Siconfi limitou as consultas em {rota} (HTTP 429). Nova tentativa em {espera:.0f} s.", flush=True)


def consultar(rota, parametros=None):
    repeticoes = Retry(total=2, backoff_factor=1, status_forcelist=[500, 502, 503, 504],
                       respect_retry_after_header=False)
    with requests.Session() as sessao:
        sessao.mount("https://", HTTPAdapter(max_retries=repeticoes))
        inicio = 0
        while True:
            pagina = solicitar_pagina(sessao, rota, {**(parametros or {}), "offset": inicio, "limit": 5000})
            itens = pagina["items"]
            yield from itens
            if not pagina["hasMore"]:
                return
            if not itens:
                raise ValueError(f"Paginação incompleta em {rota}, posição {inicio}.")
            inicio += len(itens)


def listar_municipios_rs():
    return {
        str(item["cod_ibge"]): f"{item['ente']} (RS)"
        for item in consultar("entes")
        if item["uf"] == "RS" and item["esfera"] == "M"
    }


def converter_lancamento(item, tipo, prefixos):
    conta = item["conta_contabil"]
    if not conta.startswith(prefixos):
        return None
    funcao = item.get("funcao")
    subfuncao = item.get("subfuncao")
    complementos = {
        "PO": item.get("poder_orgao"), "FR": item.get("fonte_recursos"),
        "CO": item.get("complemento_fonte"), "NR": item.get("natureza_receita"),
        "ND": item.get("natureza_despesa"), "AI": item.get("ano_inscricao"),
        "FS": f"{str(funcao).zfill(2)}{str(subfuncao).zfill(3)}" if funcao is not None and subfuncao is not None else None,
    }
    pares = [campo for sigla, valor in complementos.items() if valor is not None for campo in (valor, sigla)]
    if len(pares) > 12:
        raise ValueError(f"A conta {conta} possui mais informações complementares que o leiaute da MSC admite.")
    return [conta, *pares, *([""] * (12 - len(pares))), format(Decimal(str(item["valor"])), ".2f"),
            tipo, item["natureza_conta"]]


def buscar_matriz(municipio, competencia):
    parametros = dict(id_ente=municipio, an_referencia=competencia.year,
                      me_referencia=competencia.month, co_tipo_matriz="MSCC")
    saida = StringIO()
    escritor = csv.writer(saida, delimiter=";")
    escritor.writerow([f"{municipio}EX", str(competencia)])
    complementos = [campo for i in range(1, 7) for campo in
                    (f"InformacaoComplementar{i}", f"TipoInformacaoComplementar{i}")]
    escritor.writerow(["ContaContabil", *complementos, "Valor", "TipoValor", "NaturezaValor"])
    quantidade = 0
    faltas = []
    for rota, classe, tipo, prefixos in CONSULTAS:
        if tipo == "ending_balance" and competencia.month != 12:
            continue
        recebeu_dados = False
        for item in consultar(rota, {**parametros, "classe_conta": classe, "id_tv": tipo}):
            recebeu_dados = True
            linha = converter_lancamento(item, tipo, prefixos)
            if linha is not None:
                escritor.writerow(linha)
                quantidade += 1
        if not recebeu_dados and rota == "msc_orcamentaria":
            faltas.append(tipo)
    return saida.getvalue().encode("utf-8") if quantidade and not faltas else None


def buscar_matrizes(municipios, competencias):
    arquivos, cobertura = [], []
    for municipio in municipios:
        for mes in competencias:
            conteudo = buscar_matriz(municipio, mes)
            cobertura.append({"municipio": municipio, "competencia": str(mes), "disponivel": conteudo is not None})
            if conteudo:
                arquivos.append((f"Siconfi {municipio} {mes}", conteudo))
    return arquivos, cobertura


def buscar_referencias(municipio, mes):
    referencias = {}
    consultas = []
    if mes.month % 2 == 0:
        consultas.append(("rreo", "RREO", 3, mes.month // 2, {}))
    if mes.month % 6 == 0:
        consultas.append(("rgf", "RGF", 1, mes.month // 6, {"in_periodicidade": "S", "co_poder": "E"}))
    if mes.month % 4 == 0:
        consultas.append(("rgf", "RGF", 1, mes.month // 4, {"in_periodicidade": "Q", "co_poder": "E"}))
    for rota, sigla, anexo, periodo, extras in consultas:
        if rota == "rgf":
            modelos = (f"{sigla} Simplificado",) if extras["in_periodicidade"] == "S" else (sigla,)
        else:
            modelos = (sigla, f"{sigla} Simplificado")
        for modelo in modelos:
            parametros = dict(id_ente=municipio, an_exercicio=mes.year, nr_periodo=periodo,
                              co_tipo_demonstrativo=modelo, no_anexo=f"{sigla}-Anexo {anexo:02}", **extras)
            for item in consultar(rota, parametros):
                if item.get("rotulo") != "Padrão" or item.get("valor") is None:
                    continue
                conta, coluna = item["cod_conta"], item["coluna"]
                campo = None
                if rota == "rreo" and coluna.startswith("TOTAL"):
                    campo = CONTAS_RREO.get(conta)
                elif rota == "rgf":
                    if coluna.startswith("TOTAL"):
                        campo = CONTAS_RGF.get(conta)
                    elif conta == "DespesaComPessoalLiquida" and coluna.startswith("INSCRITAS"):
                        campo = "restos_considerados"
                    elif conta == "DespesaComPessoalTotal":
                        campo = "dtp" if coluna.lower() == "valor" else "percentual" if "%" in coluna else None
                if campo:
                    periodicidade = extras.get("in_periodicidade", "B")
                    referencia = dict(municipio=municipio, competencia=str(mes), indicador=campo,
                                      valor=item["valor"], origem=f"Siconfi · {modelo} Anexo {anexo} · {periodo}/{mes.year} ({periodicidade})")
                    anterior = referencias.setdefault(campo, referencia)
                    if anterior["valor"] != referencia["valor"]:
                        raise ValueError(f"Referências publicadas conflitantes para {municipio}, {mes}, {campo}.")
    return list(referencias.values())
