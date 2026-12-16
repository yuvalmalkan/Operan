# Operan

Monitoring, investigating and controlling processes on the computers of an organization's network.
A central server per organization, Operan Core on every computer (an agent with administrator rights on a
monitored one), and Operan Desktop as the UI.

This branch (`v1-implementation`) is the first version of the code, written from the software document.

## Layout

| Path | What it holds |
|---|---|
| `operan/shared/protocol.py` | `Message`, the per-type body models, `FramedConnection`, `AsyncFramedConnection` |
| `operan/shared/procs.py` | `ProcessKey`, `ProcInfo`, `ConnInfo`, `Snapshot`, `Delta` |
| `operan/shared/errors.py` | the protocol's error codes and exceptions |
| `operan/server/db.py` | `Database`, `UserStore`, `OrgStore`, `MachineStore`, `SessionStore` |
| `operan/server/auth.py` | `AuthService` |
| `operan/server/certs.py` | `CertificateManager` |
| `operan/server/mailer.py` | `Mailer` |
| `operan/server/routing.py` | `ConnectionRegistry`, `SubscriptionManager`, `ControlRouter` |
| `operan/server/server.py` | `ClientHandler`, `OperanServer` |
| `operan/core/agent.py` | `ProcessSampler`, `StreamPublisher`, `ControlExecutor`, `LocalHistory` |
| `operan/core/app.py` | `ConfigStore`, `ServerLink`, `UiBridge`, `CoreApp` |
| `app/src/graphModel.ts` | `GraphModel` (the UI's graph: parent edges, network edges, focus, search) |
| `docs/` | Hebrew explanations for the defense, test record, notes for the document |

Not in this version: the Electron window and the React screens (`CoreProcess`, `BridgeClient`, `GraphView`,
`useOperanStore` and the screen components), and packaging.

## Run

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m operan.server.server --data server-data --public-host <this-computer's-address>
```

Without `OPERAN_GMAIL` and `OPERAN_GMAIL_APP_PASSWORD` in the environment (loaded from a 0600 `.env`), the
server runs the mailer in dev mode and prints verification codes to its log.

## Tests

```bash
.venv/bin/python -m pytest -q      # shared, server, core and an end-to-end run on localhost
cd app && npm test                 # GraphModel (node --test)
```
