# os-control-mcp

MCP local para sessões persistentes de terminal. O processo mantém Bash,
CMD, PowerShell, pwsh ou WSL ativos e separa envio de entrada da leitura
incremental da saída.

> **Atenção:** este servidor controla processos com as permissões do usuário
> que o executa. Use-o localmente, não rode como administrador/root por padrão
> e nunca exponha o processo diretamente à internet.

## Transporte

O servidor usa MCP JSONL por `stdio`. Não abre uma porta de rede por padrão.

## Shells

- `bash`, `sh`, `zsh` em sistemas POSIX;
- `cmd`, `powershell` e `pwsh` no Windows;
- `wsl-bash` no Windows, usando a distribuição definida em
  `OS_CONTROL_WSL_DISTRO` ou `kali-linux` por padrão.

## Fluxo interativo

1. `os_create_session` cria uma sessão persistente.
2. `os_send_input` escreve imediatamente no PTY/ConPTY.
3. `os_read_output` usa `since_seq` para buscar apenas saída nova.
4. `os_session_status` acompanha PID, shell, diretório e encerramento.

Comandos potencialmente destrutivos exigem confirmação explícita. O servidor
é destinado a uso local e deve continuar protegido por autenticação e escopo
quando for colocado atrás de um túnel remoto.

## Instalação

```bash
git clone https://github.com/SEU_USUARIO/os-control-mcp.git
cd os-control-mcp
python -m pip install -r requirements.txt
```

No Windows, `pywinpty` habilita ConPTY para CMD e PowerShell. No Kali/Linux,
o backend usa o PTY nativo. O arquivo `.mcp.json` pode ser usado por clientes
MCP que aceitem servidores locais por `stdio`.

## Plugin para GPT/Codex

O repositório contém o manifesto `.codex-plugin/plugin.json` e o servidor MCP.
Isso permite distribuir o pacote para clientes compatíveis com plugins MCP.

Para usar no ChatGPT com um servidor local, cada usuário deve executar sua
própria instância e configurar uma conexão privada. Um repositório GitHub, por
si só, não dá ao ChatGPT acesso ao computador do usuário.
