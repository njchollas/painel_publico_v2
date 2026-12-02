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

No menu lateral, em **Visualização**, escolha **Comparar municípios**. Selecione de duas a dez cidades e o mês de referência. A tabela apresenta RCL, RCL ajustada, DTP e percentual na mesma competência, marcando dados indisponíveis. O gráfico compara a série mensal ou o percentual acumulado dos municípios selecionados.

## Publicar no Streamlit Community Cloud

1. Coloque o conteúdo desta pasta na raiz de um repositório separado no GitHub. Inclua `dados_siconfi.json`, `requirements.txt`, `pyproject.toml` e `src/`.
2. No [Streamlit Community Cloud](https://share.streamlit.io/), conecte o repositório e indique `painel.py` como arquivo principal. Selecione Python 3.12.
3. Para atualizar o site, rode a coleta fora do Streamlit e publique a versão nova de `dados_siconfi.json` no repositório. Os visitantes consultam o arquivo já preparado.

[API do Siconfi](https://apidatalake.tesouro.gov.br/docs/siconfi/) · [Guia de publicação do Streamlit](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/deploy)
