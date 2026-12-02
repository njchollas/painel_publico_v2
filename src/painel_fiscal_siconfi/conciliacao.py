import pandas as pd


INDICADORES_MENSAIS = (
    "pessoal_bruto", "terceirizacao", "deducoes_pessoal", "indenizacoes",
    "inativos_vinculados", "agentes_vinculados", "pessoal_liquido",
)


def comparar_publicados(dados, municipio, competencia, referencias):
    referencias = referencias.loc[
        referencias["municipio"].eq(municipio)
        & referencias["competencia"].eq(str(competencia))
    ].copy()
    apurados = dados.loc[competencia].copy()
    janela = dados.reindex(pd.period_range(end=competencia, periods=12, freq="M"))
    for indicador in INDICADORES_MENSAIS:
        apurados[indicador] = janela[indicador].sum(min_count=12) if pd.notna(apurados["dtp"]) else float("nan")
    referencias["apurado"] = referencias["indicador"].map(apurados).astype(float).round(2)
    referencias["diferenca"] = (referencias["apurado"] - referencias["valor"]).round(2)
    referencias["situacao"] = "Divergente"
    referencias.loc[referencias["diferenca"].eq(0), "situacao"] = "Conciliado"
    referencias.loc[referencias["diferenca"].isna(), "situacao"] = "Apuração indisponível"
    return referencias


def comparacoes_disponiveis(dados, municipio, referencias):
    publicados = referencias.loc[referencias["municipio"].eq(municipio), "competencia"].unique()
    comparacoes = {}
    for periodo in sorted(publicados, reverse=True):
        competencia = pd.Period(periodo, freq="M")
        if competencia not in dados.index:
            continue
        apuracao = comparar_publicados(dados, municipio, competencia, referencias)
        if apuracao["apurado"].notna().any():
            comparacoes[periodo] = apuracao
    return comparacoes
