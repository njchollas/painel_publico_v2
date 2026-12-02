# painel_publico_v2
Painel público usando API SICONFI para buscar dados de todas as cidades do RS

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

Para coletar outras cidades do RS, use `--municipios` e os códigos IBGE. Para coletar o estado inteiro, use `--todos-rs`. O coletor salva após cada lote de cinco municípios. Se houver interrupção, retome com `--todos-rs --a-partir-de CODIGO`, informando o primeiro código do lote interrompido e a mesma janela.

```powershell
.\.venv\Scripts\python coletar_siconfi.py --fim 2026-07 --meses 13 --municipios 4312476 4314423
.\.venv\Scripts\python coletar_siconfi.py --fim 2026-06 --meses 12 --todos-rs
```

Cada município coletado passa a usar a janela solicitada. Os demais mantêm os dados anteriores. Para avançar um mês mantendo os resultados anteriores, inclua as competências antigas na nova janela. Para ter 12 meses de indicadores acumulados, solicite 23 meses de MSC. Não inicie duas coletas simultâneas para o mesmo arquivo.

## Comparar municípios

No menu lateral, em **Visualização**, escolha **Comparar municípios**. Selecione de duas a dez cidades e o mês de referência. A tabela apresenta RCL, RCL ajustada, DTP e percentual na mesma competência, marcando dados indisponíveis. O gráfico compara a série mensal ou o percentual acumulado dos municípios selecionados.
