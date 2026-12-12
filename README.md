# hub-client

A small client for the JupyterHub and Jupyter Server APIs, with the `hub` command.

## Install

```bash
pip install hub-client
```

Python 3.11 or newer is needed.

## Status

Early. The API client layer is in place. The `hub` command has its first group, `server`.
Other groups come later.

## Use

The command keeps a registry of hubs, called remotes. Each remote holds the URL of your server on
that hub (`.../user/NAME/`) and your token. Add a remote once, then use the `server` commands:

    hub remote new work https://hub.example.org/user/NAME/ --socks 127.0.0.1:1080 --image IMAGE
    hub server ls

The commands of the `remote` group:

- `remote new NAME URL [--socks HOST:PORT] [--image IMAGE] [--insecure-tls]`: asks for the token
  (hidden on a terminal, else one line of stdin), checks it with the hub and stores the remote.
  The first remote becomes the default.
- `remote set NAME [--url URL] [--socks HOST:PORT | --no-socks] [--image IMAGE]
  [--insecure-tls | --secure-tls] [--token] [--default]`: changes the given values. `--token` asks
  for a new token; it takes no value. `--default` makes this remote the default.
- `remote ls`: one line per remote. `remote get NAME`: the detail. Neither prints the token.
- `remote rm NAME`: removes the remote.

The token is never given as an argument, so it does not reach the shell history.

The registry is the file `remotes.json` in `HUB_CLI_CONFIG_DIR`, else in
`$XDG_CONFIG_HOME/hub-client`, else in `~/.config/hub-client`. It holds the tokens in plain text,
as `~/.netrc` and the MinIO client do. The command sets the folder to mode 700 and the file to
mode 600. It refuses a file that other users can read or write, that another user owns, that is a
symbolic link or that is not a regular file, and a folder that another user owns.

A `server` command uses `--remote NAME`, given before the group (`hub --remote work server ls`),
else the remote in `HUB_CLI_REMOTE`, else the default remote, else the only remote.

When the hub refuses a stored token before the command has started or stopped the server, the
command asks for a new one on a terminal, checks it, stores it and goes on. Without a terminal, or
when the refusal comes after a start or a stop, the command ends with exit 3 and names
`hub remote set NAME --token`.

Environment variables. A variable that matches a value of the remote wins over it:

- `HUB_CLI_URL`: the URL of a server, `.../user/NAME/`. When it is set, the registry is not read,
  `--remote` is refused, and the token comes from `HUB_CLI_TOKEN` or is asked for.
- `HUB_CLI_TOKEN`: the token.
- `HUB_CLI_SOCKS_HOST` and `HUB_CLI_SOCKS_PORT`: a SOCKS5 proxy.
- `HUB_CLI_INSECURE_TLS=1`: skips the certificate check, for local test servers only.
- `HUB_CLI_IMAGE`: the image used when `server new` or `server set` gets none. The order is the
  argument, this variable, then the image of the remote.
- `HUB_CLI_REMOTE`: the remote to use.
- `HUB_CLI_CONFIG_DIR`: the folder of the registry.
- `HUB_CLI_REQUEST_TIMEOUT`: the deadline of each request to the hub, in seconds. The default is
  60. A hub that does not answer is tried 4 times, then the command ends with exit 1.

The commands of the `server` group:

- `server ls`: prints one line with the state.
- `server get`: prints the detail.
- `server new PROFILE [IMAGE]`: starts the server and prints the hub's progress until it is
  ready.
- `server set PROFILE [IMAGE]`: when the server runs, stops it, then starts it with the new
  profile.
- `server rm`: stops the server and waits. It prints `server: stopped` also when it was
  already stopped.

Exit codes: 0 done; 1 failed; 2 wrong use or missing setting; 3 the hub refused the token.

`--mask` goes before the group, as in `hub --mask server ls`. It replaces the user name, the
hub host and path, e-mails, IP addresses, host names and long hex values with `***`, also in the
URLs that `remote ls` and `remote get` print. Without it, the output names your user, host and
pods: do not paste it in public places.

## Rule

The package uses the Python standard library only. It has no runtime dependencies.

## Development

```bash
pip install -e ".[test]"
python3 -m pytest -q
```

Unit tests only: `python3 -m pytest -m unit -q`. They include `ruff check` and
`ruff format --check`.

The same checks run in `.github/workflows/check.yml` before every release.
