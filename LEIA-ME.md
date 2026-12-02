# Painel Fiscal Municipal 2.0

Piloto de apuração fiscal por meio da API pública do Siconfi. O projeto é independente da versão anterior. Os municípios iniciais são Morro Reuter e Picada Café.

## Rodar localmente

Em um terminal PowerShell aberto nesta pasta, use um ambiente virtual próprio:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e .
.\.venv\Scripts\python -m streamlit run painel.py
```

O Streamlit lê `dados_siconfi.json`, com a apuração mensal, a cobertura da coleta e as referências publicadas. A interface conserva a alternativa de enviar CSVs, a conciliação e o download do Excel com fórmulas.

## Atualizar pela API

Em **Gerenciamento → Atualização pelo Siconfi**, escolha até quatro municípios, o mês final e o número de competências e clique em **Baixar e apurar**. A coleta roda em segundo plano. Use **Cancelar coleta** para interromper as próximas consultas. Uma requisição em curso pode precisar terminar antes de a tarefa parar. Os municípios já apurados continuam na sessão.

Em **Gerenciamento → Base de dados**, selecione os municípios da sessão e clique em **Excluir dados selecionados**. Isso remove apenas os resultados baixados nesta sessão. Se o município também estiver na base compartilhada, o painel volta a exibir essa versão. Para guardar uma cópia local, use as exportações CSV e Excel.

Para atualizar a base compartilhada que fica no repositório, use o coletor de linha de comando:

```powershell
.\.venv\Scripts\python coletar_siconfi.py --fim 2026-06 --meses 12
```

O coletor consulta o cadastro de entes, baixa os dados orçamentários e de controle da MSC, normaliza as dimensões e executa o fluxo fiscal do Kedro. Também consulta o RREO Anexo 3 e o RGF Anexo 1 do Executivo nos encerramentos aplicáveis dentro de toda a janela. Distingue modelos regulares e simplificados. A cobertura registra competências cuja MSC não foi encontrada. Uma falha HTTP interrompe a coleta e preserva os lotes concluídos.

Para coletar outras cidades do RS, use `--municipios` e os códigos IBGE. Para coletar o estado inteiro, use `--todos-rs`. O coletor salva após cada município. Se houver interrupção, repita o comando com a mesma janela e acrescente `--retomar`. Isso pula municípios já consultados em todos os meses da janela, inclusive quando alguma competência foi registrada como indisponível. Rodar sem `--retomar` permite atualizar essas competências. A opção `--a-partir-de CODIGO` também permite limitar a retomada a um trecho do cadastro estadual.

As consultas são sequenciais, com intervalo mínimo de um segundo. Se o Siconfi devolver HTTP 429, o coletor aguarda o prazo indicado pela API ou aplica esperas crescentes a partir de 30 segundos. Se o limite persistir, use `--intervalo 2` ou um valor maior ao retomar.

```powershell
.\.venv\Scripts\python coletar_siconfi.py --fim 2026-07 --meses 13 --municipios 4312476 4314423
.\.venv\Scripts\python coletar_siconfi.py --fim 2026-06 --meses 12 --todos-rs
```

Cada município coletado passa a usar a janela solicitada. Os demais mantêm os dados anteriores. Para avançar um mês mantendo os resultados anteriores, inclua as competências antigas na nova janela. Para ter 12 meses de indicadores acumulados, solicite 23 meses de MSC. Não inicie duas coletas simultâneas para o mesmo arquivo.

## Comparar municípios

Em **Análise fiscal → Comparação entre municípios**, selecione de duas a quatro cidades, o mês comum e o indicador. As barras ordenam as cidades pelo valor no mês escolhido. As linhas mostram a evolução com as mesmas cores, e a linha tracejada indica a competência selecionada. Passe sobre uma barra ou um ponto para ver o valor exato. Abra **Ver valores da competência** para consultar a tabela completa.

Em **Análise fiscal → Ranking Siconfi**, consulte os destaques gaúchos da premiação de 2026, com dados de 2025, e siga o link do Tesouro para consultar a classificação municipal completa. Em **Evolução histórica**, alterne entre parcelas mensais, acumulado de 12 meses, comprometimento mensal e monitoramento da LRF. Os gráficos interativos oferecem filtro de período e exportação de imagem.

Na visão individual e no comparador, abra a lista de municípios e digite o nome para buscar. A lista exibe os municípios em ordem alfabética.

Quando a base começa em julho de 2025, o primeiro acumulado de 12 meses só pode sair em junho de 2026. Nos meses anteriores, a aba **Indicadores** mostra as parcelas mensais disponíveis e, quando existem, os valores oficiais em um quadro separado. Para apurar também os meses de janeiro a maio de 2026, colete uma janela que comece em fevereiro de 2025 ou antes. Exemplo para as duas cidades iniciais:

```powershell
python coletar_siconfi.py --fim 2026-07 --meses 18 --municipios 4312476 4314423 --intervalo 2
```

## Exportar Excel com fórmulas

Na visão individual, use **Baixar Excel com fórmulas**. No comparador, use **Baixar comparação em Excel com fórmulas**. O arquivo comparativo inclui um mês de referência compartilhado, um painel e uma base mensal editável por cidade. As fórmulas recalculam RCL, RCL ajustada, DTP e percentual após alterações na base ou no mês. Para atualizar com lançamentos brutos, importe a MSC ou atualize a coleta no aplicativo e baixe uma nova planilha.

## Publicar no Streamlit Community Cloud

1. Coloque o conteúdo desta pasta na raiz de um repositório separado no GitHub. Inclua `dados_siconfi.json`, `requirements.txt`, `pyproject.toml`, `estilos.css`, `.streamlit/` e `src/`. Publique as alterações de `painel.py` e de todos os módulos de `src/` no mesmo commit para manter a compatibilidade entre eles.
2. No [Streamlit Community Cloud](https://share.streamlit.io/), conecte o repositório e indique `painel.py` como arquivo principal. Selecione Python 3.12.
3. Para atualizar o site, rode a coleta fora do Streamlit e publique a versão nova de `dados_siconfi.json` no repositório. Os visitantes consultam o arquivo já preparado.

[API do Siconfi](https://apidatalake.tesouro.gov.br/docs/siconfi/) · [Guia de publicação do Streamlit](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/deploy)
