from zipfile import BadZipFile

from requests import RequestException

from src.painel_fiscal_siconfi.ranking import ARQUIVO_LOCAL, atualizar_ranking


if __name__ == "__main__":
    try:
        base = atualizar_ranking()
    except RequestException as erro:
        raise SystemExit(f"Falha ao consultar o Tesouro ou o IBGE. A base local foi preservada. {erro}") from None
    except (BadZipFile, ValueError, KeyError) as erro:
        raise SystemExit(f"A base recebida não passou na validação. A cópia anterior foi preservada. {erro}") from None
    print(f'Edição {base["edicao"]} · exercício {base["exercicio"]}')
    print(base["auditoria"])
    print(ARQUIVO_LOCAL)
