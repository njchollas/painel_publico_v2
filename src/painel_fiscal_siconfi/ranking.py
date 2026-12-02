import json
import re
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pandas as pd
import requests


PORTAL = "https://ranking-municipios.tesouro.gov.br/"
ARQUIVO_OFICIAL = PORTAL + "static/data/down_loads/municipios_bspn.zip"
CADASTRO_IBGE = "https://servicodados.ibge.gov.br/api/v1/localidades/estados/43/municipios"
ARQUIVO_LOCAL = Path(__file__).resolve().parents[2] / "ranking_siconfi_rs.json"
COLUNAS = ["exercicio", "Ente", "sigla", "DI", "DII", "DIII", "DIV",
           "per_acertos", "nota_ranking", "class_ranking"]


def normalizar_ibge(valor):
    encontrado = re.fullmatch(r"([0-9]{7})(?:[.,]0+)?", str(valor).strip())
    return encontrado[1] if encontrado else None


def montar_base_ranking(conteudo, municipios):
    cadastro = {normalizar_ibge(linha["id"]): linha["nome"] for linha in municipios}
    if len(cadastro) != len(municipios) or any(not codigo or not codigo.startswith("43") for codigo in cadastro):
        raise ValueError("O cadastro do IBGE contém códigos inválidos ou repetidos.")
    if len(cadastro) != 497:
        raise ValueError(f"O IBGE retornou {len(cadastro)} municípios do RS. Esperavam-se 497 no cadastro de referência.")

    with ZipFile(BytesIO(conteudo)) as arquivo:
        with arquivo.open("municipios_bspn_base.csv") as origem:
            quadro = pd.read_csv(origem, sep=";", dtype=str, encoding="utf-8-sig", usecols=COLUNAS)
    if quadro.empty or not quadro["exercicio"].str.fullmatch(r"20[0-9]{2}").fillna(False).all():
        raise ValueError("O ZIP oficial não contém exercícios válidos.")
    quadro["codigo"] = quadro["Ente"].map(normalizar_ibge)
    if quadro["codigo"].isna().any():
        raise ValueError("O ranking contém chaves IBGE inválidas.")
    if quadro.duplicated(["exercicio", "codigo"]).any():
        raise ValueError("O ranking contém códigos IBGE duplicados no mesmo exercício.")
    exercicio = int(quadro["exercicio"].max())
    nacional = quadro[quadro["exercicio"].eq(str(exercicio))]
    if len(nacional) < 5500:
        raise ValueError("O arquivo não contém a base nacional completa da edição mais recente.")
    gaulchos = quadro[quadro["sigla"].eq("RS") | quadro["codigo"].str.startswith("43")].copy()
    codigos_inconsistentes = sorted(set(gaulchos.loc[
        ~gaulchos["sigla"].eq("RS") | ~gaulchos["codigo"].isin(cadastro), "codigo"
    ]))
    gaulchos = gaulchos[gaulchos["sigla"].eq("RS") & gaulchos["codigo"].isin(cadastro)]
    if gaulchos.empty:
        raise ValueError("O ranking não contém municípios do Rio Grande do Sul.")
    letras = gaulchos["nota_ranking"].str.strip().str.upper().str.removesuffix("ICF")
    if not letras.dropna().isin(list("ABCDE")).all():
        raise ValueError("Foram encontradas classificações ICF em formato desconhecido.")
    gaulchos["classe"] = letras.map(lambda letra: f"{letra}icf" if pd.notna(letra) else None)
    for coluna in ("per_acertos", "class_ranking", "DI", "DII", "DIII", "DIV"):
        gaulchos[coluna] = pd.to_numeric(gaulchos[coluna].str.replace(",", ".", regex=False))
    if not gaulchos["per_acertos"].dropna().between(0, 1).all():
        raise ValueError("O percentual oficial está fora da escala esperada (0 a 1).")
    gaulchos["posicao_rs"] = gaulchos.groupby("exercicio")["class_ranking"].rank(method="min")
    gaulchos["exercicio"] = gaulchos["exercicio"].astype(int)

    ultimo = gaulchos[gaulchos["exercicio"].eq(exercicio)]
    ausentes = sorted(set(cadastro) - set(ultimo["codigo"]))
    if len(ultimo) < len(cadastro) * 0.95:
        raise ValueError("O arquivo oficial tem cobertura estadual insuficiente; a base local foi preservada.")
    registros = gaulchos[["codigo", "exercicio", "classe", "per_acertos", "class_ranking",
                          "posicao_rs", "DI", "DII", "DIII", "DIV"]].rename(columns={
        "per_acertos": "proporcao", "class_ranking": "posicao_nacional",
        "DI": "d1", "DII": "d2", "DIII": "d3", "DIV": "d4",
    })
    return {
        "edicao": exercicio + 1, "exercicio": exercicio, "fonte": ARQUIVO_OFICIAL, "fonte_cadastro": CADASTRO_IBGE,
        "atualizado_em": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cadastro": dict(sorted(cadastro.items())),
        "auditoria": {
            "municipios_nacionais": len(nacional), "cadastrados": len(cadastro),
            "classificados": int(ultimo["classe"].notna().sum()),
            "sem_classificacao": int(ultimo["classe"].isna().sum()),
            "sem_correspondencia": ausentes, "codigos_inconsistentes": codigos_inconsistentes,
        },
        "registros": json.loads(registros.to_json(orient="records", double_precision=15)),
    }


def atualizar_ranking(destino=ARQUIVO_LOCAL):
    with requests.Session() as sessao:
        cadastro = sessao.get(CADASTRO_IBGE, timeout=(10, 40))
        cadastro.raise_for_status()
        ranking = sessao.get(ARQUIVO_OFICIAL, timeout=(10, 60))
        ranking.raise_for_status()
    pacote = montar_base_ranking(ranking.content, cadastro.json())
    if destino.is_file():
        try:
            anterior = ler_base_ranking(destino)
        except (OSError, ValueError, KeyError):
            anterior = None
        if anterior and pacote["exercicio"] < anterior["exercicio"]:
            raise ValueError("A publicação recebida é mais antiga que a base local.")
    temporario = destino.with_suffix(".temporario")
    temporario.write_text(json.dumps(pacote, ensure_ascii=False, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    temporario.replace(destino)
    return pacote


def consultar_classificacao(base, codigo):
    if not base:
        return None, "Base oficial indisponível"
    codigo = normalizar_ibge(codigo)
    if codigo not in base["cadastro"]:
        return None, "Falha de relacionamento com o cadastro do IBGE"
    item = base["atual"].get(codigo)
    if item is None:
        return None, "Sem correspondência no arquivo oficial"
    if not item["classe"]:
        return item, "Sem classificação oficial"
    return item, None


def ler_base_ranking(destino=ARQUIVO_LOCAL):
    base = json.loads(destino.read_text(encoding="utf-8"))
    base["atual"] = {linha["codigo"]: linha for linha in base["registros"] if linha["exercicio"] == base["exercicio"]}
    return base
