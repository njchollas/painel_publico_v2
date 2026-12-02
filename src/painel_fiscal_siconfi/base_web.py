import pandas as pd

from .ranking import consultar_classificacao


CHAVE_APURACAO = ["municipio", "competencia"]
MESES = "jan fev mar abr mai jun jul ago set out nov dez".split()


def formatar_competencia(valor):
    mes = pd.Period(valor, freq="M")
    return f"{MESES[mes.month - 1]}/{mes.year % 100:02}"


def nome_com_classificacao(codigo, nomes, ranking):
    item, motivo = consultar_classificacao(ranking, codigo)
    return f"{nomes.get(codigo, f'Município {codigo}')} · {motivo if motivo else item['classe'][0]}"


def unir_apuracoes(anterior, recente):
    if anterior.empty:
        return recente.copy()
    if recente.empty:
        return anterior.copy()
    dados = pd.concat([anterior, recente], ignore_index=True)
    campos = ["receitas_correntes", "rcl", "dtp"]
    qualidade = dados[campos].notna().sum(axis=1)
    return (dados.assign(completude=qualidade).sort_values("completude", kind="stable")
            .drop_duplicates(CHAVE_APURACAO, keep="last").drop(columns="completude")
            .sort_values(CHAVE_APURACAO).reset_index(drop=True))


def unir_cobertura(anterior, recente):
    meses = {}
    for linha in [*anterior, *recente]:
        chave = linha["municipio"], linha["competencia"]
        if chave not in meses or linha["disponivel"]:
            meses[chave] = linha
    return list(meses.values())


def janela_ja_disponivel(indicadores, codigo, meses):
    if indicadores.empty:
        return False
    cidade = indicadores[indicadores["municipio"].eq(codigo)].set_index("competencia").reindex(meses)
    if not cidade["receitas_correntes"].notna().all():
        return False
    return len(meses) < 12 or bool(cidade.iloc[-1][["rcl", "dtp"]].notna().all())


def diagnosticar(dados, cobertura, competencia, erro_conexao=False):
    linha = dados.loc[competencia]
    if linha[["rcl", "dtp"]].notna().all():
        return None
    janela = pd.period_range(end=competencia, periods=12, freq="M")
    presentes = int(dados.reindex(janela)["receitas_correntes"].notna().sum())
    ausentes_fonte = [mes for mes in janela if cobertura.get(str(mes)) is False]
    if erro_conexao:
        return "A última consulta desta competência falhou na conexão com o Siconfi. Tente novamente."
    if pd.isna(linha["receitas_correntes"]) and competencia in ausentes_fonte:
        return f"O Siconfi não retornou a MSC de {formatar_competencia(competencia)} na última consulta."
    if presentes == 0:
        return "Não há dados locais para esta janela. A disponibilidade no Siconfi ainda não foi verificada."
    if ausentes_fonte:
        return f"Dados incompletos: {presentes}/12 competências disponíveis. O Siconfi não retornou {len(ausentes_fonte)} na janela."
    if presentes < 12:
        return f"Dados incompletos: {presentes}/12 competências disponíveis na base. Consulte o Siconfi para completar a janela."
    return "A janela contém 12 competências, mas faltam lançamentos ou a posição de restos a pagar exigida para a apuração."
