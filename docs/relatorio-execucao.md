# Relatório de execução e revisão de código

Data: 10/12/2026. Ambiente: Windows 11, Python 3.12.10, Google Chrome 158.

## 1. Resumo

| Portal | Página coletada | HTML estático | Selenium forçado |
|---|---|---|---|
| UFPI | `https://ufpi.br/ultimas-noticias-ufpi` | 5 | 5 |
| UESPI | `https://uespi.br/uespi/` | 10 | 10 |
| IFPI | `https://www.ifpi.edu.br/noticias` | 10 | 10 |
| **Total** | | **25** | **25** |

Os três portais entregam as notícias no HTML estático, então o Selenium não é acionado numa execução normal. Ele foi exercitado com a opção `--forcar-selenium` e, nos testes, com uma página sem notícias.

## 2. Log da execução normal

```text
07:46:36 INFO robots.txt https://ufpi.br/robots.txt respondeu 200
07:46:36 INFO robots.txt: https://ufpi.br/ultimas-noticias-ufpi permitido para o User-Agent 'MonitorAcademicoIESPiaui/1.0 (atividade academica)'
07:46:38 INFO UFPI: 5 registros no HTML estático
07:46:53 INFO robots.txt https://uespi.br/robots.txt respondeu 200
07:46:53 INFO robots.txt: https://uespi.br/uespi/ permitido para o User-Agent 'MonitorAcademicoIESPiaui/1.0 (atividade academica)'
07:46:54 INFO UESPI: 10 registros no HTML estático
07:46:55 INFO robots.txt https://www.ifpi.edu.br/robots.txt respondeu 200
07:46:55 INFO robots.txt: https://www.ifpi.edu.br/noticias permitido para o User-Agent 'MonitorAcademicoIESPiaui/1.0 (atividade academica)'
07:46:57 INFO IFPI: 10 registros no HTML estático
07:46:57 INFO Total: 25 registros salvos em ies_piaui_dados.json e ies_piaui_dados.csv
```

## 3. Log com `--forcar-selenium`

```text
07:45:54 INFO robots.txt https://ufpi.br/robots.txt respondeu 200
07:45:54 INFO robots.txt: https://ufpi.br/ultimas-noticias-ufpi permitido para o User-Agent 'MonitorAcademicoIESPiaui/1.0 (atividade academica)'
07:45:58 INFO UFPI: 5 registros via Selenium
07:46:16 INFO robots.txt https://uespi.br/robots.txt respondeu 200
07:46:16 INFO robots.txt: https://uespi.br/uespi/ permitido para o User-Agent 'MonitorAcademicoIESPiaui/1.0 (atividade academica)'
07:46:22 INFO UESPI: 10 registros via Selenium
07:46:24 INFO robots.txt https://www.ifpi.edu.br/robots.txt respondeu 200
07:46:24 INFO robots.txt: https://www.ifpi.edu.br/noticias permitido para o User-Agent 'MonitorAcademicoIESPiaui/1.0 (atividade academica)'
07:46:31 INFO IFPI: 10 registros via Selenium
07:46:34 INFO Total: 25 registros salvos em ies_piaui_dados.json e ies_piaui_dados.csv
```

## 4. Testes

`pytest`: **39 testes aprovados**, também em um ambiente virtual novo criado a partir do `requirements.txt`. Os testes ficam em `tests/test_coletor.py` e não acessam a internet nem abrem o Chrome. Casos obrigatórios:

| Caso | Funções de teste |
|---|---|
| CT-01 | `test_extrai_publicacoes_de_cada_portal`, `test_execucao_completa_gera_os_dois_arquivos` |
| CT-02 | `test_robots_bloqueia_rota_e_registra_em_log`, `test_rota_bloqueada_nao_e_requisitada`, `test_redirect_para_rota_bloqueada_nao_aciona_selenium` |
| CT-03 | `test_falha_em_um_portal_nao_interrompe_os_outros` |
| CT-04 | `test_pagina_sem_resultados_aciona_selenium`, `test_selenium_encerra_o_navegador_quando_da_erro`, `test_driver_usa_headless_novo` |
| CT-05 | `test_exporta_json_utf8_indentado`, `test_exporta_csv_com_cabecalho_e_virgula` |

## 5. Auditoria de conformidade

| Item | Situação |
|---|---|
| robots.txt | Consultado uma vez por domínio, antes da coleta, com resultado em log. Rotas bloqueadas não são coletadas, inclusive as alcançadas por redirecionamento. |
| Timeouts | 15 s no robots.txt, nas páginas, no carregamento do Selenium e no `WebDriverWait`. |
| Rate limiting | Mínimo de 2 s entre requisições ao mesmo domínio, ou o `Crawl-delay` se for maior. Nenhum dos três portais o declara hoje. |
| Esperas no Selenium | Somente `WebDriverWait`. O único `time.sleep` do código é o do rate limiting. |
| Encerramento do navegador | `driver.quit()` em `finally`. |
| Certificados | Verificação SSL ligada. |
| Qualidade dos dados | 25 URLs absolutas e únicas, sem acentos corrompidos; JSON e CSV com o mesmo conteúdo. |

## 6. Problemas encontrados e soluções

| Problema | Solução |
|---|---|
| `RobotFileParser.read()` não aceita timeout | O arquivo é baixado com HTTPX e entregue a `RobotFileParser.parse()` |
| O robots.txt da UESPI tem dois blocos `User-agent: *`, e o Python 3.12.10 só considera o primeiro | `unir_blocos_curinga()` junta os blocos antes do parsing |
| O servidor da UFPI envia o certificado intermediário errado (GlobalSign RSA OV SSL CA 2018 em vez de RNP ICPEdu GR46 OV TLS CA 2025) | Validação pelo sistema operacional com `truststore` |
| O IPv6 de `uespi.br` não respondia na rede testada | Sem alteração: o Python passa para o IPv4 após 15 s |

## 7. Revisão de código

**Pontos positivos**

- Responsabilidades separadas: configuração dos portais, modelo, robots.txt, coleta, parsing e exportação.
- O parsing não acessa a rede, e as dependências externas (cliente HTTP, relógio, navegador) podem ser substituídas nos testes.
- Type hints nas funções e validação com Pydantic v2.

**Limitações**

- Coleta somente a primeira página de cada lista.
- O campo `data` é texto, no formato de cada portal, e não permite ordenar por data.
- A UFPI e o IFPI não mostram resumo na lista; as páginas internas não são visitadas.
- A UESPI publica notícias e editais na mesma lista; o coletor não separa por categoria.
- O Selenium é acionado quando o HTML não traz registros, não quando a requisição falha (timeout ou erro HTTP).
- Se todos os portais falharem, os arquivos são regravados vazios.
- A correção do certificado da UFPI foi testada apenas no Windows.
