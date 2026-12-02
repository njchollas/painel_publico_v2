from kedro.io import DataCatalog, MemoryDataset
from kedro.pipeline import Pipeline, node
from kedro.runner import SequentialRunner

from .etapas import importar_matrizes, apurar_meses, acumular_indicadores


def criar_fluxo():
    return Pipeline([
        node(importar_matrizes, "arquivos_msc", "lancamentos", name="importar_matrizes"),
        node(apurar_meses, "lancamentos", "apuracao_mensal", name="apurar_meses"),
        node(acumular_indicadores, "apuracao_mensal", "indicadores", name="acumular_indicadores"),
    ])


def calcular_indicadores(arquivos):
    catalogo = DataCatalog({"arquivos_msc": MemoryDataset(arquivos)})
    SequentialRunner().run(criar_fluxo(), catalogo)
    return catalogo.load("indicadores")
