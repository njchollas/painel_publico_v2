import argparse
from datetime import datetime, timezone
import json
from math import isfinite
from pathlib import Path

import pandas as pd
from requests import RequestException

from src.painel_fiscal_siconfi.fluxos.fiscal.fluxo import calcular_indicadores
from src.painel_fiscal_siconfi import siconfi
from src.painel_fiscal_siconfi.base_web import unir_apuracoes, unir_cobertura
from src.painel_fiscal_siconfi.siconfi import PILOTO, buscar_matrizes, buscar_referencias, listar_municipios_rs


DESTINO = Path(__file__).with_name("dados_siconfi.json")


def atualizar_pacote(nomes, competencias):
    arquivos, cobertura = buscar_matrizes(nomes, competencias)
    if not arquivos:
        print("Nenhuma matriz disponível neste lote.")
        apuracao = []
    else:
        quadro = calcular_indicadores(arquivos)
        quadro["competencia"] = quadro["competencia"].astype(str)
        apuracao = json.loads(quadro.to_json(orient="records"))
    referencias = [
        linha for codigo in nomes for mes in competencias if mes.month % 2 == 0
        for linha in buscar_referencias(codigo, mes)
    ]
    anteriores = json.loads(DESTINO.read_text(encoding="utf-8")) if DESTINO.is_file() else {}
    pacote = dict(
        coletado_em=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        nomes={**anteriores.get("nomes", {}), **nomes},
    )
    pacote["cobertura"] = unir_cobertura(anteriores.get("cobertura", []), cobertura)
    publicados = {(linha["municipio"], linha["competencia"], linha["indicador"]): linha
                  for linha in [*anteriores.get("referencias", []), *referencias]}
    pacote["referencias"] = list(publicados.values())
    consolidado = unir_apuracoes(pd.DataFrame(anteriores.get("indicadores", [])), pd.DataFrame(apuracao))
    pacote["indicadores"] = json.loads(consolidado.to_json(orient="records"))
    temporario = DESTINO.with_suffix(".temporario")
    temporario.write_text(json.dumps(pacote, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporario.replace(DESTINO)
    print(f"{len(arquivos)} de {len(cobertura)} matrizes disponíveis; {len(referencias)} referências publicadas.", flush=True)


def executar():
    argumentos = argparse.ArgumentParser(description="Atualiza os dados do painel com a API do Siconfi.")
    argumentos.add_argument("--fim", default="2026-06", help="Última competência no formato AAAA-MM.")
    argumentos.add_argument("--meses", type=int, default=12, choices=range(1, 61), metavar="1–60")
    selecao = argumentos.add_mutually_exclusive_group()
    selecao.add_argument("--municipios", nargs="+", metavar="IBGE", help="Códigos IBGE de municípios do RS.")
    selecao.add_argument("--todos-rs", action="store_true", help="Coleta todos os municípios do cadastro estadual.")
    argumentos.add_argument("--a-partir-de", metavar="IBGE", help="Retoma a coleta a partir deste código, inclusive.")
    argumentos.add_argument("--retomar", action="store_true", help="Pula municípios já consultados em toda a janela informada.")
    argumentos.add_argument("--intervalo", type=float, default=1.0, help="Segundos entre consultas (mínimo 1).")
    opcoes = argumentos.parse_args()
    if not isfinite(opcoes.intervalo) or opcoes.intervalo < 1:
        argumentos.error("--intervalo deve ser um número finito de pelo menos 1 segundo.")
    siconfi.INTERVALO_CONSULTAS = opcoes.intervalo
    cadastro = listar_municipios_rs()
    codigos = sorted(cadastro) if opcoes.todos_rs else opcoes.municipios or list(PILOTO)
    invalidos = sorted(set(codigos) - cadastro.keys())
    if invalidos:
        argumentos.error(f"Códigos fora do cadastro municipal do RS: {', '.join(invalidos)}.")
    if opcoes.a_partir_de:
        if not opcoes.todos_rs or opcoes.a_partir_de not in cadastro:
            argumentos.error("--a-partir-de exige --todos-rs e um código válido do RS.")
        codigos = [codigo for codigo in codigos if codigo >= opcoes.a_partir_de]
    codigos = list(dict.fromkeys(codigos))
    fim = pd.Period(opcoes.fim, freq="M")
    competencias = pd.period_range(end=fim, periods=opcoes.meses, freq="M")
    if opcoes.retomar and DESTINO.is_file():
        pacote = json.loads(DESTINO.read_text(encoding="utf-8"))
        consultadas = {(linha["municipio"], linha["competencia"]) for linha in pacote["cobertura"]}
        restantes = [codigo for codigo in codigos if any((codigo, str(mes)) not in consultadas for mes in competencias)]
        print(f"{len(codigos) - len(restantes)} municípios já consultados para a janela; {len(restantes)} pendentes.", flush=True)
        codigos = restantes
    for codigo in codigos:
        print(f"Coletando {cadastro[codigo]} ({codigo}) de {competencias[0]} a {fim}.", flush=True)
        try:
            atualizar_pacote({codigo: cadastro[codigo]}, competencias)
        except RequestException as erro:
            resposta = erro.response
            situacao = f"HTTP {resposta.status_code}" if resposta is not None else type(erro).__name__
            raise SystemExit(
                f"Coleta interrompida em {codigo}: {situacao}. Os municípios anteriores foram salvos. "
                "Use --retomar com a mesma janela para continuar."
            ) from None


if __name__ == "__main__":
    executar()
