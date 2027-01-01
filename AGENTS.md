# Working on Mail Sender MCP

Read `README.md`, `INSTALLATION.md` and the nearest module before editing. For a release, also read `docs/RELEASING.md`.

## This repository is public

- Never commit, or write in a commit message, issue or pull request: real mail, addresses, hostnames, IP addresses, installation paths, account names, credentials or certificates.
- Use synthetic data and `example.invalid` addresses in tests, examples and screenshots.
- Keep the product portable. Values of a particular installation belong in its settings, not in code or documentation.

## Behavior to preserve

- Draft mode is the default. Sending, forwarding and the web console are off until the operator enables them.
- An agent can neither approve its own mail nor change the settings. Approval stays separate from the MCP access and is bound to the content that was shown.
- The same `request_id` never creates a second draft or sends a second mail. Report an unclear outcome as unclear and do not retry it blindly.
- Passwords and private keys never appear in pages, logs or tool responses. The only exception is a newly created direct or status token, shown once.
- The status token opens `GET /status/v1` only. The report holds a state, a fixed sentence and counts, never an address, a subject or a name.
- Invalid settings must not replace working ones.
- Inbox access for forwarding is read-only.
- Existing installations keep their behavior after an update unless the operator changes a setting.

## Tests

Use Python 3.13 in a virtual environment:

```sh
python -m pip install --require-hashes -r app/requirements.txt
python -m pip install pytest
python -m pytest -q
```

For changes to the image or startup, also build it and run `scripts/smoke-container.sh <image> <platform>`. A new module in `app/` must be allowed in `.dockerignore`. Packages and the base image are pinned. Change a pin only as described in `docs/RELEASING.md`. Report what you ran and what you could not check.

## Approval

Each of these needs the maintainer's explicit approval: sending a real mail, access to a real mailbox, a change to a running installation, running the release workflow with `publish=true`, and publishing a release.
