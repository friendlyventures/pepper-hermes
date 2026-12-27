# Pepper for Hermes

Pepper is a self-hosted messenger. This worker lets you message your own Hermes Agent from Pepper. It connects a Pepper bot to an existing Hermes installation; the [Pepper node and clients](https://github.com/friendlyventures/pepper-source) are separate. The worker accepts only the bot owner's direct messages, then runs one Hermes turn through a restricted SSH command. Hermes keeps its provider login, tools and conversation history on the Hermes host.

```text
Owner DM → Pepper node → Iroh worker → restricted SSH runner → Hermes
          bot protocol    this repo       this repo       your agent
```

You need a Pepper node that supports the [bot protocol](https://docs.peppermessenger.com/bots/v1/protocol.md), a dedicated owner-only bot, Docker Compose on the worker host, and a Hermes Agent installation reachable over SSH. The image runs on Linux AMD64 and ARM64. You can [build and test this repository](#build-and-test) without a Pepper account or Hermes host; live delivery needs both.

## How it works

- The container connects outbound. It pins the Pepper node and bot identities and requires a verified SSH host key. It does not listen on a public port.
- Text and owner photos are committed to SQLite before delivery is confirmed. The bridge refreshes typing during work. A reply is threaded to the original message. Text beyond 4,000 UTF-8 bytes continues as private owner alerts.
- Send one photo at a time, optionally with a caption. Hermes receives a JPEG copy. Photo understanding depends on your model and vision setup.
- Hermes can reply with one JPEG or static PNG up to 5 MiB. The bridge removes metadata and fits the image within 384 KiB and 1,600 pixels per side. Opaque images use JPEG. Transparent images keep their alpha channel as PNG when the node advertises `photoPng`. On older nodes, the reply explains why the image couldn’t be sent.
- Reactions update local feedback without running Hermes. Group messages and guests never reach the runner.
- The remote command takes one turn on standard input, forwards only the final answer and optional image, and binds every request to a fixed local session. Treat the bridge key like access to your agent. The agent can use its configured tools. Restrict the agent's privileges accordingly.

## Install

Use a Pepper node with the `pepper/bot/1` protocol. In **Manage node → Bots**, create a dedicated bot, enable direct messages and owner alerts, select **No groups**, and leave sharing disabled. Save its worker credentials privately. Run only one consumer for a bot.

On the container host, extract the matching runner and example Compose file from the image.

```sh
docker pull ghcr.io/friendlyventures/pepper-hermes:1.1.0
docker create --name hermes-setup ghcr.io/friendlyventures/pepper-hermes:1.1.0
docker cp hermes-setup:/opt/setup/. .
docker rm hermes-setup
mkdir -m 700 private state
ssh-keygen -t ed25519 -N '' -f private/id_ed25519
```

On the Hermes host, use the account that runs Hermes. Check that Python 3.11+ and `~/.local/bin/hermes` are available, with support for `chat --oneshot --query-file -` and named sessions. The bridge reads structured final results only. Text requests use `--format stream-json`. Photo requests use `--quiet --image` with the `HERMES_QUIET_TURN_REPORT_FILE` feature of Hermes Agent. Check runner compatibility before starting the service. Transfer only `hermes_runner.py` and the **public** key to this host.

```sh
install -d -m 700 ~/.config/pepper-hermes ~/.local/share/pepper-hermes ~/.ssh
install -m 600 hermes_runner.py ~/.local/share/pepper-hermes/
printf '%s\n' Pepper-Private > ~/.config/pepper-hermes/session
chmod 600 ~/.config/pepper-hermes/session
```

To continue an existing dedicated session, put its exact title in the session file instead. Append this line to `~/.ssh/authorized_keys` with the actual absolute path, the trusted source address as seen by the SSH server, and the contents of `id_ed25519.pub`. Use a new key exclusively for this runner.

```text
from="BRIDGE_IP",restrict,command="/usr/bin/python3 -I /home/USER/.local/share/pepper-hermes/hermes_runner.py" ssh-ed25519 PUBLIC_KEY
```

On the container host, create `private/known_hosts` using the SSH host public key verified directly on the Hermes host. Use the same host name as `HERMES_HOST`, or `[HOST]:PORT` for a nonstandard port. Create `private/worker.env` with these three values, one per line, without quotes.

```text
PEPPER_NODE_ID=your-node-id
PEPPER_BOT_ID=your-bot-id
PEPPER_BOT_TOKEN=your-private-token
```

If the node lists custom relays, add `PEPPER_RELAY_URLS` to that file with the exact comma-separated HTTPS URLs. Omitting this setting uses the public relays. The worker rejects unknown keys.

Set `HERMES_HOST`, `HERMES_USER` (default ubuntu) and `HERMES_PORT` (default 22) in your Compose environment. Mount the two directories on persistent storage. Restrict access before starting.

```sh
chmod 600 private/worker.env private/id_ed25519 private/known_hosts
sudo chown -R 10001:10001 private state
docker compose up -d
docker compose ps
```

For Yeet, put the connection settings directly in a private copy of `compose.yaml`. Stage it with `yeet stage pepper-hermes ./compose.yaml`, provision the two directories in the service data directory with the same ownership, then run `yeet stage pepper-hermes commit`. Keep secrets outside the Compose file and image.

## Trust boundary and limits

The worker connects outward to Pepper and SSH; it exposes no public listener. It pins the Pepper node and bot identities, verifies the SSH host key, and confines the SSH key to the runner command. The Pepper node decides which message is from the hosting owner. A stolen bot token or runner key can reach the agent, whose configured tools may act on your behalf. Give that Hermes account only the access it needs, and protect `private/`, `state/` and the runner's local cache.

This is a single-owner, single-bot bridge. Run one worker per bot. It does not forward group messages or guest DMs. Photo understanding requires a vision-capable Hermes setup; transparent replies require a Pepper node advertising `photoPng`. See [How it works](#how-it-works) for size and retry behavior.

## Build and test

From a clean checkout, use Docker with Compose and BuildKit. These are the same offline bridge and runner suites used in CI; they use synthetic input and require no credentials.

```sh
env HERMES_HOST=example.invalid docker compose config --quiet
docker build -t pepper-hermes:check .
for suite in tests runner; do
  docker run --rm --network none --read-only \
    --tmpfs /tmp:mode=1777,exec,nosuid,nodev,size=48m \
    -v "$PWD/$suite:/suite:ro" --entrypoint python pepper-hermes:check \
    -m unittest discover -s /suite -v
done
```

To run your own build, point the `image` field in a private copy of [compose.yaml](compose.yaml) at `pepper-hermes:check` and follow [Install](#install). The runner copied to the Hermes host must come from the same build.

See [CONTRIBUTING.md](CONTRIBUTING.md) for change and review guidance. Report vulnerabilities through [SECURITY.md](SECURITY.md), not a public issue. Licensed under [Apache 2.0](LICENSE); attribution is in [NOTICE](NOTICE).

## Backup and restore

Let pending turns finish, stop the worker and wait for the runner to exit. Back up the following together on encrypted storage.

- The complete `private/` and `state/` directories, including SQLite side files, the SSH key and the verified host key.
- The session title in `~/.config/pepper-hermes/session` and the entire replay cache in `~/.local/state/pepper-hermes/runner` on the Hermes host.

Restore these files with their original ownership and permissions for the same bot, node and Hermes account. Check the SSH host pin and the restricted runner command before starting one worker. Verify a private reply. Never overwrite acknowledged work with an older journal.

## Operate

- Health checks indicate an authenticated Pepper session. Verify the full path by sending a private message and a test photo. Confirm the reply appears in the same chat.
- Upgrade the node before the bridge. If a node loses `photoPng` while a PNG reply is awaiting confirmation, the bridge waits for support to return and retries the exact saved bytes. Restore node support to resume delivery. Keep the existing journal and runner cache.
- To see feedback, run `docker compose exec worker python -m pepper_hermes feedback`. The latest 100 active reactions from the last 30 days are available.
- If the model needs a login, reauthenticate on the Hermes host. For OpenAI Codex, use `~/.local/bin/hermes auth add openai-codex --type oauth`. A turn paused before tool execution can resume after the auth file changes. When a turn may already have used tools, check its effect before asking again.
- Protect both state directories. The worker retains replay data for 26 hours and clears input when it commits a response. The runner keeps a bounded retry cache in `~/.local/state/pepper-hermes/runner` and prunes two-day-old entries on use. Hermes manages its own history separately. Use fresh state for a new bot.
- To revoke access, stop the service, remove the dedicated line in `authorized_keys` and rotate the bot token. Reconnecting an older worker without photo support can cancel pending photo events.
