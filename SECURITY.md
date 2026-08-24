# Security policy

## Local-first design

This project starts an interactive shell with the permissions of the user who
runs it. It does not provide a public network listener by default. Do not
expose it to the internet without adding authentication, authorization,
per-user isolation, audit logging and an explicit command policy.

## Safe use

- Do not run the server as administrator or root unless the use case requires it.
- Review every command before allowing a write or destructive action.
- Never commit API keys, tunnel keys, passwords or personal machine paths.
- Treat a remote MCP connection to this server as equivalent to remote shell access.
