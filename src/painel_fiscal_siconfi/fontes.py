from pathlib import Path
from os import walk as percorrer

from kedro.io import AbstractDataset


def ler_pasta(pasta):
    caminhos = []
    for diretorio, subpastas, arquivos in percorrer(pasta):
        subpastas[:] = [nome for nome in subpastas if not nome.startswith(".") and nome != "__pycache__"]
        if "instancia.csv" in arquivos:
            caminhos.append(Path(diretorio) / "instancia.csv")
    return tuple(
        (str(arquivo.relative_to(pasta)), arquivo.read_bytes())
        for arquivo in sorted(caminhos)
    )


class ArquivosMunicipais(AbstractDataset):
    def __init__(self, pasta):
        self.pasta = Path(pasta)

    def _load(self):
        return ler_pasta(self.pasta)

    def _save(self, dados):
        raise NotImplementedError("A fonte MSC é somente para leitura.")

    def _describe(self):
        return {"pasta": str(self.pasta)}
