# Pepper for Hermes

Chat privately with your own Hermes Agent from Pepper. The bridge accepts only the hosting owner's direct messages. It uses the [Pepper bot protocol](https://docs.peppermessenger.com/bots/v1/protocol.md) over Iroh. Your Hermes installation keeps its provider login, tools and conversation history.

## How it works

- The container connects outbound. It pins the Pepper node and bot identities and requires a verified SSH host key. It does not listen on a public port.
- Text and owner photos are committed to SQLite before delivery is confirmed. The bridge refreshes typing during work. A reply is threaded to the original message. Text beyond 4,000 UTF-8 bytes continues as private owner alerts.
- Send one JPEG at a time, optionally with a caption. Pepper limits photos to 393,216 bytes and 1,600 pixels per side. The runner accepts one JPEG or PNG export per answer up to 5 MiB. The bridge scales it to fit and removes metadata. Photo understanding depends on your Hermes model and vision setup.
- Reactions update local feedback without running Hermes. Group messages and guests never reach the runner.
- The remote command takes one turn on standard input, forwards only the final answer and optional image, and binds every request to a fixed local session. Treat the bridge key like access to your agent. The agent can use its configured tools. Restrict the agent's privileges accordingly.

## Install

Use a Pepper node with the `pepper/bot/1` protocol. In **Manage node → Bots**, create a dedicated bot, enable direct messages and owner alerts, select **No groups**, and leave sharing disabled. Save its worker credentials privately. Run only one consumer for a bot. To keep an existing bot, follow [Move an existing worker](#move-an-existing-worker).

On the container host, extract the matching runner and example Compose file from the image.

```sh
docker pull ghcr.io/friendlyventures/pepper-hermes:1.0.0
docker create --name hermes-setup ghcr.io/friendlyventures/pepper-hermes:1.0.0
docker cp hermes-setup:/opt/setup/. .
docker rm hermes-setup
mkdir -m 700 private state
ssh-keygen -t ed25519 -N '' -f private/id_ed25519
```

On the Hermes host, use the account that runs Hermes. Check that Python 3.11+ and `~/.local/bin/hermes` are available, with support for `chat --oneshot --query-file -` and named sessions. The bridge reads structured final results only. Text requests use `--format stream-json`. Photo requests use `--quiet --image` with the `HERMES_QUIET_TURN_REPORT_FILE` feature of Hermes Agent. Check compatibility before replacing an older worker. Transfer only `hermes_runner.py` and the **public** key to this host.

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

## Move an existing worker

1. Let pending turns finish. Stop the worker and wait for the runner to exit before copying any files. Keep the stopped originals intact.
2. Keep the same bot, node and token. Copy the complete private and state directories, including the journal and any SQLite side files. Check the settings names above, relay list, verified host key and file ownership. Leave the stored identifiers and replies unchanged.
3. On the Hermes host, preserve the exact session title in `~/.config/pepper-hermes/session` and copy the complete replay cache to `~/.local/state/pepper-hermes/runner` with owner-only access. Install the matching runner and point the restricted SSH command at its new path. Keep the same Hermes account.
4. Start only the replacement worker after the node is ready. Check its health and verify one private reply. Never run two workers against the same bot or replace an active journal with an older copy.

## Operate

- Health checks indicate an authenticated Pepper session. Verify the full path by sending a private message and a test photo. Confirm the reply appears in the same chat.
- To see feedback, run `docker compose exec worker python -m pepper_hermes feedback`. The latest 100 active reactions from the last 30 days are available.
- If the model needs a login, reauthenticate on the Hermes host. For OpenAI Codex, use `~/.local/bin/hermes auth add openai-codex --type oauth`. A turn paused before tool execution can resume after the auth file changes. When a turn may already have used tools, check its effect before asking again.
- Protect both state directories. The worker retains replay data for 26 hours and clears input when it commits a response. The runner keeps a bounded retry cache in `~/.local/state/pepper-hermes/runner` and prunes two-day-old entries on use. Hermes manages its own history separately. Use fresh state for a new bot.
- To revoke access, stop the service, remove the dedicated line in `authorized_keys` and rotate the bot token. Reconnecting an older worker without photo support can cancel pending photo events.
