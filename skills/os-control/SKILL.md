---
name: os-control
description: Usar sessões persistentes de Bash, CMD, PowerShell e WSL com leitura incremental e entrada imediata.
---

# OS Control MCP

Use `os_list_sessions` antes de operar uma sessão existente. Confirme o
`session_id`, o shell e o diretório antes de enviar entrada.

Use `os_send_input` para digitar no terminal e `os_read_output` com o último
`next_seq` para buscar apenas a saída nova. Não trate o retorno de
`os_send_input` como prova de que o comando terminou; avalie a saída com
`os_read_output` e o estado com `os_session_status`.

Peça confirmação explícita antes de comandos destrutivos, alteração de rede,
instalação de software, encerramento de processos ou encerramento de sessões.
Nunca envie chaves, senhas ou tokens para o terminal.
