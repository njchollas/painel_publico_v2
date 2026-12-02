import argparse
import re
from datetime import date
from decimal import Decimal
from numbers import Real
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook

from src.painel_fiscal_siconfi.base_coleta import CAMPOS_MENSAIS, atualizar_indice
from src.painel_fiscal_siconfi.fluxos.fiscal.etapas import acumular_indicadores


def restaurar(caminho):
    livro = load_workbook(caminho, read_only=True, data_only=True)
    try:
        cabecalho = livro["Painel"]["A2"].value or ""
        ente = re.fullmatch(r"(.+) · IBGE ([0-9]{7}) · Poder Executivo", cabecalho)
        esperados = ("Competência", "Receitas correntes", "Deduções da receita", "Ajustes para pessoal", "Pessoal bruto",
                     "Exclusões de pessoal", "Inscrição líquida de dezembro", "Cancelamentos vinculados",
                     "Cobertura receita", "Cobertura pessoal")
        linhas = livro["Base mensal"].iter_rows(min_row=3, max_col=10, values_only=True)
        if not ente or next(linhas, None) != esperados:
            raise ValueError("O arquivo não corresponde a uma exportação individual do Painel Fiscal.")
        nome, codigo = ente.groups()
        meses = {}
        for linha in linhas:
            data, *montantes, receita, pessoal = linha
            if data is None and all(valor is None for valor in linha):
                continue
            if not isinstance(data, date) or data.day != 1 or receita not in (0, 1) or pessoal not in (0, 1):
                raise ValueError("A base contém datas ou sinalizadores de cobertura inválidos.")
            mes = pd.Period(data, freq="M")
            if mes in meses:
                raise ValueError(f"A base contém duas linhas de {mes}.")
            if any(valor is not None and (not isinstance(valor, Real) or isinstance(valor, bool))
                   for valor in montantes):
                raise ValueError(f"A base contém valores não numéricos em {mes}.")
            if receita and any(valor is None for valor in montantes[:3]):
                raise ValueError(f"Faltam valores de receita em {mes}.")
            if pessoal and any(montantes[indice] is None for indice in (3, 4, 6)):
                raise ValueError(f"Faltam valores de pessoal em {mes}.")
            centavos = [int((Decimal(str(valor)) * 100).to_integral_value()) if valor is not None else float("nan")
                        for valor in montantes]
            total, deducoes, ajustes, bruta, exclusoes, inscricao, cancelamentos = centavos
            meses[mes] = {
                **dict.fromkeys(CAMPOS_MENSAIS, float("nan")),
                "municipio": codigo, "competencia": mes, "cobertura_receita": bool(receita),
                "cobertura_pessoal": bool(pessoal), "receitas_correntes": total, "deducoes_receita": deducoes,
                "rcl_mensal": total - deducoes, "rcl_ajustada_mensal": total - deducoes - ajustes,
                "pessoal_bruto": bruta, "deducoes_pessoal": exclusoes, "pessoal_liquido": bruta - exclusoes,
                "restos_dezembro": inscricao, "cancelamentos_restos": cancelamentos,
            }
    finally:
        livro.close()
    if not meses:
        raise ValueError("A planilha não contém apurações mensais.")
    apuracao = acumular_indicadores(pd.DataFrame(meses.values()))
    # A planilha exportada contém parcelas apuradas, sem os lançamentos da MSC nem comprovantes de entrega.
    atualizar_indice(codigo, nome, apuracao, [])
    print(f"{nome} ({codigo}): {len(meses)} competências restauradas, de {min(meses)} a {max(meses)}.")


if __name__ == "__main__":
    argumentos = argparse.ArgumentParser(description="Restaura parcelas mensais de um Excel individual do painel.")
    argumentos.add_argument("arquivo", type=Path)
    restaurar(argumentos.parse_args().arquivo)
