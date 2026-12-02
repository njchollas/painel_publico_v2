from io import BytesIO

import pandas as pd
from openpyxl import Workbook
from openpyxl.chart import LineChart, Reference
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter as letra
from openpyxl.workbook.properties import CalcProperties


FORMATO_MOEDA = '#,##0.00;[Red](#,##0.00);"-"'
COLUNAS = (
    ("receitas_correntes", "Receitas correntes"),
    ("deducoes_receita", "Deduções da receita"),
    ("ajustes_receita", "Ajustes para pessoal"),
    ("pessoal_bruto", "Pessoal bruto"),
    ("deducoes_pessoal", "Exclusões de pessoal"),
    ("restos_dezembro", "Inscrição líquida de dezembro"),
    ("cancelamentos_restos", "Cancelamentos vinculados"),
)


def destacar_cabecalho(aba, linha, colunas):
    for celula in aba[linha][:colunas]:
        celula.fill = PatternFill("solid", fgColor="164F50")
        celula.font = Font(name="Calibri", bold=True, color="FFFFFF")
        celula.alignment = Alignment(vertical="center", wrap_text=True)
    aba.row_dimensions[linha].height = 32


def gerar_planilha(dados, municipio, nome, competencia):
    livro = Workbook()
    livro.calculation = CalcProperties(calcMode="auto", fullCalcOnLoad=True)
    resumo = livro.active
    resumo.title = "Painel"
    base = livro.create_sheet("Base mensal")
    montar_municipio(resumo, base, dados, municipio, nome, competencia)
    return salvar_planilha(livro)


def montar_municipio(resumo, base, dados, municipio, nome, competencia):
    resumo.append(["Painel fiscal municipal"])
    resumo.append([f"{nome} · IBGE {municipio} · Poder Executivo"])
    resumo.append(["Mês de referência", competencia.to_timestamp().date()])
    resumo["B3"].number_format = "mm/yyyy"
    resumo["B3"].fill = PatternFill("solid", fgColor="FFF1C7")
    resumo.append(["Altere B3 com o primeiro dia do mês. Os indicadores usam 12 competências consecutivas."])
    resumo.append(["Edite ou acrescente parcelas mensais na outra aba. Para novos CSVs brutos, gere o Excel pelo painel."])
    resumo.append(["Indicador", "Resultado"])
    indicadores = (
        ("Receita Corrente Líquida", '=IF(COUNT(B18:B29)=12,SUM(B18:B29),"")'),
        ("RCL ajustada para pessoal", '=IF(COUNT(C18:C29)=12,SUM(C18:C29),"")'),
        ("Pessoal líquido", '=IF(COUNT(D18:D29)=12,SUM(D18:D29),"")'),
        ("Inscrição de restos em dezembro", '=IF(AND(COUNTIF(\'Base mensal\'!A:A,B12)=1,COUNTIFS(\'Base mensal\'!A:A,B12,\'Base mensal\'!G:G,"<>")=1),SUMIF(\'Base mensal\'!A:A,B12,\'Base mensal\'!G:G),"")'),
        ("Cancelamentos após a inscrição", '=IF(ISNUMBER(B10),SUMIFS(\'Base mensal\'!H:H,\'Base mensal\'!A:A,">"&B12,\'Base mensal\'!A:A,"<="&A29),"")'),
        ("Dezembro considerado", '=DATE(YEAR(A29)-IF(MONTH(A29)=12,0,1),12,1)'),
        ("Restos a pagar considerados", '=IF(COUNT(B10:B11)=2,MAX(0,B10-B11),"")'),
        ("Despesa Total com Pessoal", '=IF(COUNT(B9,B13)=2,B9+B13,"")'),
        ("DTP sobre a RCL ajustada", '=IF(AND(ISNUMBER(B14),ISNUMBER(B8),B8>0),B14/B8,"")'),
    )
    for rotulo, expressao in indicadores:
        resumo.append([rotulo, expressao])
    for linha in range(7, 16):
        resumo.cell(linha, 2).number_format = FORMATO_MOEDA
    resumo["B12"].number_format = "mm/yyyy"
    resumo["B15"].number_format = "0.00%"
    resumo.append([])
    resumo.append(["Competência", "RCL mensal", "RCL ajustada mensal", "Pessoal líquido mensal"])
    for linha in range(18, 30):
        resumo.cell(linha, 1, f"=EDATE(DATE(YEAR($B$3),MONTH($B$3),1),{linha - 29})").number_format = "mm/yyyy"
        data = f"A{linha}"
        contagem = f"COUNTIF('Base mensal'!A:A,{data})"
        for coluna, campos, cobertura in [(2, "BC", "I"), (3, "BCD", "I"), (4, "EF", "J")]:
            valores = [f"SUMIF('Base mensal'!A:A,{data},'Base mensal'!{campo}:{campo})" for campo in campos]
            valido = f'COUNTIFS(\'Base mensal\'!A:A,{data},\'Base mensal\'!{cobertura}:{cobertura},1)=1'
            resumo.cell(linha, coluna, f'=IF(AND({contagem}=1,{valido}),{"-".join(valores)},"")').number_format = FORMATO_MOEDA
    resumo.merge_cells("A1:D1")
    resumo.merge_cells("A2:D2")
    resumo.merge_cells("A4:D4")
    resumo.merge_cells("A5:D5")
    for linha in [4, 5]:
        resumo.cell(linha, 1).alignment = Alignment(wrap_text=True)
        resumo.row_dimensions[linha].height = 28
    for coluna, largura in zip("ABCD", [40, 20, 24, 24]):
        resumo.column_dimensions[coluna].width = largura
    for linha in (1, 6, 17):
        destacar_cabecalho(resumo, linha, 4)
    grafico = LineChart()
    grafico.title = "Evolução da receita e da despesa líquida"
    grafico.y_axis.title = "Valor em reais"
    grafico.add_data(Reference(resumo, min_col=2, max_col=4, min_row=17, max_row=29), titles_from_data=True)
    grafico.set_categories(Reference(resumo, min_col=1, min_row=18, max_row=29))
    grafico.x_axis.numFmt = "mm/yy"
    grafico.width = 24
    resumo.add_chart(grafico, "A32")

    base.append(["Edite uma linha por competência. Informe datas como o primeiro dia do mês."])
    base.append(["Cobertura 1 indica dados disponíveis. Informe zero para parcelas inexistentes e preserve o vazio quando faltar informação."])
    base.append(["Competência", *(rotulo for _, rotulo in COLUNAS), "Cobertura receita", "Cobertura pessoal"])
    dados = dados.loc[dados["receitas_correntes"].notna()].copy()
    dados["ajustes_receita"] = (dados["rcl_mensal"] - dados["rcl_ajustada_mensal"]).round(2)
    for mes, parcelas in dados.iterrows():
        valores = [None if pd.isna(parcelas[campo]) else float(parcelas[campo]) for campo, _ in COLUNAS]
        base.append([mes.to_timestamp().date(), *valores, int(parcelas["cobertura_receita"]), int(parcelas["cobertura_pessoal"])])
    for linha in base.iter_rows(min_row=4):
        linha[0].number_format = "mm/yyyy"
        for celula in linha[1:8]:
            celula.number_format = FORMATO_MOEDA
        for celula in linha:
            celula.font = Font(name="Calibri", color="174EA6")
    for coluna in range(1, 11):
        base.column_dimensions[letra(coluna)].width = 20
    base.freeze_panes = "B4"
    destacar_cabecalho(base, 3, 10)
    if base.title != "Base mensal":
        for linha in resumo.iter_rows():
            for celula in linha:
                if celula.data_type == "f":
                    celula.value = celula.value.replace("'Base mensal'!", f"'{base.title}'!")


def gerar_planilha_comparativa(bases, nomes, competencia):
    livro = Workbook()
    livro.calculation = CalcProperties(calcMode="auto", fullCalcOnLoad=True)
    comparacao = livro.active
    comparacao.title = "Comparação"
    comparacao.append(["Comparação municipal · Poder Executivo"])
    comparacao.append(["Mês de referência", competencia.to_timestamp().date()])
    comparacao["B2"].number_format = "mm/yyyy"
    comparacao["B2"].fill = PatternFill("solid", fgColor="FFF1C7")
    comparacao.append(["Altere B2 para recalcular as cidades. Consulte as abas de cada município para editar a base."])
    comparacao.merge_cells("A1:E1")
    comparacao.merge_cells("A3:E3")
    comparacao.append(["Município", "RCL", "RCL ajustada", "DTP", "DTP sobre a RCL ajustada"])
    for municipio, dados in bases.items():
        nome = nomes.get(municipio, f"Município {municipio}")
        resumo = livro.create_sheet(f"Painel {municipio}")
        base = livro.create_sheet(f"Base {municipio}")
        montar_municipio(resumo, base, dados, municipio, nome, competencia)
        resumo["B3"] = "='Comparação'!B2"
        referencias = [f"'{resumo.title}'!B{linha}" for linha in (7, 8, 14, 15)]
        comparacao.append([nome, *(f'=IF(ISNUMBER({ref}),{ref},"")' for ref in referencias)])
        for celula in comparacao[comparacao.max_row][1:]:
            celula.number_format = "0.00%" if celula.column == 5 else FORMATO_MOEDA
    for coluna, largura in zip("ABCDE", [36, 20, 20, 20, 24]):
        comparacao.column_dimensions[coluna].width = largura
    destacar_cabecalho(comparacao, 1, 5)
    destacar_cabecalho(comparacao, 4, 5)
    return salvar_planilha(livro)


def salvar_planilha(livro):
    saida = BytesIO()
    livro.save(saida)
    return saida.getvalue()
