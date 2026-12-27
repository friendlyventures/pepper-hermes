# Contributing to Pepper for Hermes

Issues and pull requests are welcome. Describe the Pepper message or Hermes turn you expect, what happened, and how to reproduce it without private messages, tokens or host details. For a protocol change, link the relevant [Pepper bot protocol](https://docs.peppermessenger.com/bots/v1/protocol.md) behavior and explain how an older node behaves.

Start from a clean checkout and run the [build and test commands](README.md#build-and-test). Add a focused regression test when changing delivery, identity checks, replay handling or runner output. Keep new configuration explicit and document its default. A live end-to-end test needs your own bot and Hermes host; never put their credentials or conversation data in a PR.

Open a PR with the behavior change, the checks you ran and any remaining limits. The bot token, SSH key, provider login and journal are private operational state. For a security issue, follow [SECURITY.md](SECURITY.md) before opening a public issue. Contributions are under the repository's [Apache 2.0 license](LICENSE).
