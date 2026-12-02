from logging import getLogger
from queue import SimpleQueue
from threading import Event, Thread

import pandas as pd
from kedro.io import DatasetError
from requests import RequestException
from requests.exceptions import InvalidJSONError

from .base_coleta import (
    INDICE_COLETAS, PASTA_MSC, atualizar_indice, caminho_matriz,
    converter_matriz, gravar_atomico, reprocessar_municipio, verificar_arquivo,
)
from .fluxos.fiscal.etapas import apurar_meses
from .siconfi import (
    CANCELAMENTO, ColetaCancelada, buscar_matriz, buscar_referencias, verificar_cancelamento,
)


class ColetaWeb:
    def __init__(self, cidades, meses, trava, tarefas=None, anteriores=None, pasta=PASTA_MSC, indice=INDICE_COLETAS):
        self.eventos = SimpleQueue()
        self.cancelamento = Event()
        self.trava = trava
        self.pasta = pasta
        self.indice = indice
        self.tarefas = tarefas if tarefas is not None else {codigo: list(meses) for codigo in cidades}
        self.anteriores = anteriores if anteriores is not None else pd.DataFrame()
        self.trabalho = Thread(target=self._executar, args=(cidades, meses), daemon=True)

    def _executar(self, cidades, meses):
        contexto = CANCELAMENTO.set(self.cancelamento)
        total = sum(len(periodos) for periodos in self.tarefas.values())
        concluidas = 0
        interromper = False
        try:
            for codigo, nome in cidades.items():
                if interromper:
                    break
                cobertura = []
                coletadas = False
                for mes in self.tarefas[codigo]:
                    self.eventos.put(("progresso", (
                        concluidas / max(total, 1), f"{nome} · {mes:%m/%Y} · {concluidas}/{total} concluídas",
                    )))
                    try:
                        verificar_cancelamento()
                        matriz = buscar_matriz(codigo, mes)
                        if matriz is None:
                            resultado = "indisponível na fonte"
                            cobertura.append({"municipio": codigo, "competencia": str(mes), "disponivel": False})
                        else:
                            quadro = converter_matriz(matriz, codigo, mes)
                            linha = apurar_meses(quadro).iloc[0]
                            caminho = caminho_matriz(codigo, mes, self.pasta)
                            if linha["cobertura_receita"] and linha["cobertura_pessoal"]:
                                gravar_atomico(caminho, matriz)
                                coletadas = True
                                resultado = "coletada"
                                cobertura.append({"municipio": codigo, "competencia": str(mes), "disponivel": True})
                            else:
                                if verificar_arquivo(codigo, mes, self.pasta) != "arquivo válido":
                                    gravar_atomico(caminho, matriz)
                                resultado = "erro de processamento"
                    except ColetaCancelada:
                        interromper = True
                        break
                    except InvalidJSONError:
                        resultado = "erro de processamento"
                    except RequestException as erro:
                        resultado = "erro de conexão"
                        if erro.response is not None and erro.response.status_code == 429:
                            interromper = True
                            self.eventos.put(("aviso", "O Siconfi limitou as consultas. A coleta foi pausada e as competências restantes ficaram pendentes."))
                    except (ArithmeticError, KeyError, ValueError, OSError, DatasetError, TypeError):
                        resultado = "erro de processamento"
                    concluidas += 1
                    self.eventos.put(("estado", ((codigo, str(mes)), resultado)))
                    self.eventos.put(("progresso", (
                        concluidas / max(total, 1), f"{nome} · {mes:%m/%Y} · {concluidas}/{total} concluídas",
                    )))
                    if interromper:
                        break
                self._publicar(codigo, nome, meses, cobertura, coletadas, interromper)
        except Exception:
            getLogger(__name__).exception("Falha na coleta da MSC.")
            self.eventos.put(("aviso", "A coleta foi interrompida. Os arquivos gravados permanecem na base local."))
        finally:
            if self.cancelamento.is_set():
                self.eventos.put(("aviso", "Coleta cancelada. As matrizes já gravadas foram mantidas."))
            CANCELAMENTO.reset(contexto)
            self.trava.release()
            self.eventos.put(("fim", None))

    def _publicar(self, codigo, nome, meses, cobertura, coletadas, interromper):
        if not cobertura and not coletadas and self.tarefas[codigo]:
            return
        try:
            apuracao = reprocessar_municipio(codigo, meses, self.anteriores, self.pasta)
        except (OSError, ValueError, DatasetError, TypeError):
            apuracao = pd.DataFrame()
            self.eventos.put(("aviso", f"{nome}: não foi possível reprocessar. As matrizes gravadas continuam disponíveis."))
        if not apuracao.empty:
            self.eventos.put(("resultado", (codigo, (apuracao, cobertura, []))))
        elif cobertura:
            self.eventos.put(("cobertura", cobertura))
        if not cobertura and apuracao.empty:
            return
        try:
            atualizar_indice(codigo, nome, apuracao, cobertura, destino=self.indice)
        except (OSError, ValueError):
            self.eventos.put(("aviso", f"{nome}: não foi possível atualizar o índice local."))
            return
        if coletadas and not interromper and not self.cancelamento.is_set():
            try:
                referencias = buscar_referencias(codigo, meses[-1])
                if referencias:
                    atualizar_indice(codigo, nome, apuracao, cobertura, referencias, self.indice)
                    if not apuracao.empty:
                        self.eventos.put(("resultado", (codigo, (apuracao, cobertura, referencias))))
            except (ColetaCancelada, ArithmeticError, KeyError, ValueError, OSError, TypeError):
                self.eventos.put(("aviso", f"{nome}: os demonstrativos oficiais não foram atualizados. A MSC foi mantida."))
