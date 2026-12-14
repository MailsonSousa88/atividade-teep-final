# Monitor Acadêmico IES Piauí

Web scraper em Python que coleta, valida e consolida publicações públicas dos portais da **UFPI**, **UESPI** e **IFPI**.

## Requisitos

- Python 3.12
- Google Chrome (usado pelo Selenium; o driver é baixado automaticamente)
- Acesso à internet
- Windows (único sistema testado; ver [Problemas conhecidos](#problemas-conhecidos))

## Instalação

No PowerShell, dentro da pasta do projeto:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Se a ativação for bloqueada, rode antes: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.

## Execução

```powershell
python coletor_ies_piaui.py
```

Para demonstrar o fallback com Selenium, mesmo que o HTML estático funcione:

```powershell
python coletor_ies_piaui.py --forcar-selenium
```

A coleta gera, na pasta atual (substituindo os arquivos anteriores):

| Arquivo | Formato |
|---|---|
| `ies_piaui_dados.json` | UTF-8, `indent=2` |
| `ies_piaui_dados.csv` | UTF-8 com BOM (abre certo no Excel), cabeçalho, separado por vírgula |

Cada registro tem `instituicao`, `titulo`, `url`, `resumo` e `data`. Resumo e data ficam vazios quando o portal não os mostra na lista. São coletados até 10 registros por portal.

## Testes

```powershell
pytest -v
```

Os testes não acessam a internet nem abrem o Chrome.

## Como funciona

```mermaid
flowchart TD
    A[Consultar robots.txt] --> P{Permitido?}
    P -- Não --> X[Registrar no log e pular o portal]
    P -- Sim --> B[HTTPX + BeautifulSoup]
    B --> C{Há notícias no HTML?}
    C -- Não --> E[Selenium headless]
    C -- Sim --> D[Validar com Pydantic]
    E --> D
    D --> F[Exportar JSON e CSV]
```

Um erro em um portal é registrado no log e não interrompe os outros.

## Problemas conhecidos

- **Certificado da UFPI:** o servidor envia o certificado intermediário errado. A biblioteca `truststore` faz a validação pelo sistema operacional, o que resolve no Windows. Em Linux a coleta da UFPI pode falhar.
- **Lentidão na UESPI:** na rede em que foi testado, o endereço IPv6 do site não respondia, e cada nova conexão esperava 15 segundos antes de usar o IPv4.
- **Seletores:** se um portal mudar o HTML, ajuste a lista `PORTAIS` em `coletor_ies_piaui.py`.

## Documentação

O resultado da execução e a revisão de código estão em [docs/relatorio-execucao.md](docs/relatorio-execucao.md).
