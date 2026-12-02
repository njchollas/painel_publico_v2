from queue import SimpleQueue
from threading import Event, Thread

from kedro.io import DatasetError
from requests import RequestException

from .fluxos.fiscal.fluxo import calcular_indicadores
from .siconfi import (
    CANCELAMENTO, ColetaCancelada, buscar_matriz, buscar_referencias, verificar_cancelamento,
)


class ColetaWeb:
    def __init__(self, cidades, meses, trava):
        self.eventos = SimpleQueue()
        self.cancelamento = Event()
        self.trava = trava
        self.trabalho = Thread(target=self._executar, args=(cidades, meses), daemon=True)

    def _executar(self, cidades, meses):
        contexto = CANCELAMENTO.set(self.cancelamento)
        etapas = len(meses) + 1
        total = len(cidades) * etapas
        try:
            for ordem, (cidade, nome) in enumerate(cidades.items()):
                arquivos, cobertura = [], []
                inicio = ordem * etapas
                try:
                    for posicao, mes in enumerate(meses):
                        verificar_cancelamento()
                        self.eventos.put(("progresso", (
                            (inicio + posicao) / total, f"{nome} · {mes:%m/%Y}",
                        )))
                        matriz = buscar_matriz(cidade, mes)
                        cobertura.append({"municipio": cidade, "competencia": str(mes), "disponivel": matriz is not None})
                        if matriz:
                            arquivos.append((f"Siconfi {cidade} {mes}", matriz))
                    verificar_cancelamento()
                    if not arquivos:
                        self.eventos.put(("cobertura", cobertura))
                        self.eventos.put(("aviso", f"Sem matrizes disponíveis para {nome} na janela selecionada."))
                        continue
                    self.eventos.put(("progresso", ((inicio + len(meses)) / total, f"{nome} · Apurando indicadores")))
                    apuracao = calcular_indicadores(arquivos)
                    verificar_cancelamento()
                    self.eventos.put(("resultado", (cidade, (apuracao, cobertura, []))))
                    self.eventos.put(("sucesso", f"{nome} · {len(arquivos)} de {len(meses)} competências carregadas."))
                    referencias = buscar_referencias(cidade, meses[-1])
                    verificar_cancelamento()
                    self.eventos.put(("resultado", (cidade, (apuracao, cobertura, referencias))))
                except RequestException as erro:
                    if not arquivos or len(cobertura) < len(meses):
                        self.eventos.put(("conexao", (cidade, str(mes))))
                    if erro.response is not None and erro.response.status_code == 429:
                        self.eventos.put(("aviso", f"O Siconfi limitou as consultas em {nome}. Tente as cidades pendentes mais tarde."))
                        break
                    self.eventos.put(("aviso", f"Falha de comunicação com o Siconfi durante a consulta de {nome}."))
                except (DatasetError, ValueError):
                    self.eventos.put(("aviso", f"Não foi possível processar os dados de {nome}."))
            verificar_cancelamento()
        except ColetaCancelada:
            self.eventos.put(("aviso", "Coleta cancelada. Os resultados já apurados foram mantidos na sessão."))
        except Exception:
            self.eventos.put(("aviso", "A coleta foi interrompida durante o processamento. As apurações concluídas foram mantidas."))
        finally:
            CANCELAMENTO.reset(contexto)
            self.trava.release()
            self.eventos.put(("fim", None))
