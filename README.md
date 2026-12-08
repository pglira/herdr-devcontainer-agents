# herdr-devcontainer-agents

A [herdr](https://herdr.dev) plugin that shows coding agents that run inside
dev containers as normal herdr agents: in the sidebar, in `herdr agent list`,
with idle / working / blocked state and notifications.

## The problem

herdr finds an agent by the foreground process of a pane. In a pane that runs
`devcontainer exec` (or `docker exec`), that process is the exec client. The
agent runs in the container, and herdr does not see it.

## How it works

A small watcher (Python 3, standard library only) runs on the host:

1. Container processes show in the host's `/proc`. The watcher finds each one
   that holds `HERDR_HOST_PANE_ID` (or `HERDR_PANE_ID`) in its environment,
   leads the foreground process group of its terminal, and has a known agent
   name (`claude`, `codex`, `opencode`, ...).
2. It checks that the foreground of that herdr pane is a container exec client.
3. It reports the agent to herdr with `pane.report_agent`. Then `agent.explain`
   evaluates the pane screen with the herdr manifest of that agent, and the
   watcher reports the resulting state. herdr does the same for agents on the
   host, so the states are the same.
4. When the agent process stops, the watcher releases the pane.

The watcher needs no change in the container, no relay, and no access to the
herdr socket from the container.

### macOS

On macOS the containers run in a Linux VM (OrbStack, Docker Desktop), so the
host has no `/proc` with their processes. There the watcher starts one helper
container that shares the PID namespace of the VM and runs the same scan:

```sh
docker run -i --rm --pid=host --cap-add SYS_PTRACE --network=none python:3.13-slim ...
```

The watcher sends it one request per poll on stdin and reads the result from
stdout; a scan takes about a millisecond. Steps 2 to 4 run on the host as on
Linux. The helper container is named `herdr-dca-<id>`, has the label
`herdr.plugin=devcontainer-agents`, and stops with the watcher. When Docker does
not run, the watcher releases its panes and tries again every 30 seconds.

The helper container can read the processes and the environment of all
containers in the VM, including secrets passed as environment variables. It has
no network, and its only output goes to the watcher.

## Requirement: forward the pane ID

The exec command must forward the herdr pane ID into the container:

```sh
devcontainer exec --workspace-folder . \
    --remote-env "HERDR_HOST_PANE_ID=$HERDR_PANE_ID" bash
# or
docker exec -it -e "HERDR_HOST_PANE_ID=$HERDR_PANE_ID" <container> bash
```

Each process in the container shell inherits the variable, so an agent that you
start there shows in herdr.

The host user must be able to read `/proc/<pid>/environ` of the container
processes. That is the case when the container user has the same UID as the host
user (the usual dev container setup). A container that runs the agent as root
needs a host user with ptrace access to those processes.

## Install

```sh
herdr plugin install pglira/herdr-devcontainer-agents
```

The watcher starts when the herdr server starts, and when a workspace gets focus
or a pane opens. One watcher runs per herdr server. It stops when its server
stops or when you disable the plugin.

## Commands

```sh
herdr plugin action invoke pglira.devcontainer-agents.status   # held panes
herdr plugin action invoke pglira.devcontainer-agents.restart
```

The log is `watcher-<id>.log` in the plugin state directory
(`~/.local/state/herdr/plugins/pglira.devcontainer-agents/`).

## Configuration

Optional file `config.env` in the plugin config directory
(`herdr plugin config-dir pglira.devcontainer-agents`):

```sh
# Seconds between two scans.
POLL_SECS=1
# How to find container processes: auto (proc on Linux, docker elsewhere),
# proc (read the host /proc), or docker (helper container, as on macOS).
SCANNER=auto
# Image of the helper container (needs python3).
SCAN_IMAGE=python:3.13-slim
# Path of the docker CLI, if it is not in PATH or a usual place.
DOCKER=/usr/local/bin/docker
# Process names to treat as agents, as name or name:herdr-label.
# This list replaces the default list.
AGENTS="claude codex cursor-agent:cursor"
```

Restart the watcher after a change.

## Limits

- Linux and macOS. On macOS Docker must run, and the first start pulls the
  helper image.
- After an agent process (for example `pi`) exits on the host in a pane, herdr
  ignores reports of that agent in the pane until it detects an agent process on
  the host there again. So an agent that you start in a container in a pane
  where the same agent ran on the host stays hidden; use a new pane.
- herdr does not resume a container agent after a server restart.
- Pane IDs are unique only in one herdr session. If two sessions have the same
  pane ID and the exec command does not show the ID in its arguments, the
  watcher of each session can claim the agent. `devcontainer exec
  --remote-env HERDR_HOST_PANE_ID=...` shows it, so this does not occur there.

## License

MIT
