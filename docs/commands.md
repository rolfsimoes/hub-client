# Command reference

```text
hub [--mask] [--remote NAME] GROUP VERB
```

The groups are `remote`, the hubs you saved, `server`, your server on one of them, and `settings`, the times, tries and limits. `--mask` and `--remote` go before the group.

## remote

| Command | What it does |
|---|---|
| `remote ls` | One line per remote |
| `remote get NAME` | One remote in detail |
| `remote new NAME URL` | Asks for the token, checks it with the hub and saves the remote |
| `remote set NAME` | Changes the given values |
| `remote rm NAME` | Removes the remote |

`URL` is the address of your server on the hub, `https://.../user/NAME/`. The first remote becomes
the default.

Options of `remote new` and `remote set`:

| Option | Meaning |
|---|---|
| `--socks HOST:PORT` | Reach the hub through this SOCKS5 proxy |
| `--image IMAGE` | The image of `server new` and `server set` |
| `--insecure-tls` | Do not check the certificate, for local test servers only |

Options of `remote set` only:

| Option | Meaning |
|---|---|
| `--url URL` | A new address |
| `--token` | Ask for a new token. It takes no value |
| `--default` | Make this remote the default |
| `--no-socks` | No proxy |
| `--secure-tls` | Check the certificate again |

## server

| Command | What it does |
|---|---|
| `server ls` | One line: state, profile, image, time running and time idle |
| `server get` | The detail |
| `server new PROFILE [IMAGE]` | Starts the server and shows the progress until it is ready |
| `server set PROFILE [IMAGE]` | Stops the server if it runs, then starts it with the new profile |
| `server rm` | Stops the server and waits. It is fine if it was already stopped |

The image is the argument, else `HUB_CLI_IMAGE`, else the image of the remote.

The remote is the one in `--remote`, else in `HUB_CLI_REMOTE`, else the default, else the only one.

## settings

| Command | What it does |
|---|---|
| `settings ls` | One line per option: its value, and the file that sets it or `default` |
| `settings new` | Makes the settings file, with every option as a comment, and prints its path. A file that exists is not changed, and the exit code is 1 |

These commands need no remote and no token. The options and the file are in [Settings](settings.md).

## The token

The token is never an argument, so it does not reach the shell history, and no command prints it. On
a terminal the command asks for it and hides what you type. In a script, it reads one line of the
standard input.

The remotes are in `remotes.json`, in the first of these folders that is set:

1. `HUB_CLI_CONFIG_DIR`
2. `$XDG_CONFIG_HOME/hub-client`
3. `~/.config/hub-client`

**The file holds the tokens in plain text**, as `~/.netrc` does. Only your user can read it: the
folder has mode 700 and the file has mode 600. The command refuses a file that other users can read
or write, that another user owns, that is a symbolic link or that is not a regular file. It also
refuses a folder that another user owns.

When the hub refuses a saved token, the command asks for a new one, checks it, saves it and goes on.
Without a terminal, or after the start or the stop was sent, it ends with exit code 3. Then run:

```bash
hub remote set NAME --token
```

When the token is valid but the hub refuses the request, the command says so, shows the message of the hub and ends with exit code 1. It does not ask for a new token, and the saved remotes stay as they are.

## Hiding private values

`--mask` replaces your user name, the host and the path of the hub, e-mails, IP addresses, host names and long hex values with `***`, and your home folder with `~`. Without it, the output names your user and your hub: do not paste it in public places.

## Environment variables

A variable wins over the value saved in the remote and over the [settings file](settings.md).

| Variable | Meaning |
|---|---|
| `HUB_CLI_URL` | The address of a server. The saved remotes are not read, and `--remote` is refused |
| `HUB_CLI_TOKEN` | The token |
| `HUB_CLI_REMOTE` | The remote to use |
| `HUB_CLI_IMAGE` | The image of `server new` and `server set` |
| `HUB_CLI_SOCKS_HOST`, `HUB_CLI_SOCKS_PORT` | A SOCKS5 proxy. They go together |
| `HUB_CLI_INSECURE_TLS=1` | Do not check the certificate, for local test servers only |
| `HUB_CLI_CONFIG_DIR` | The folder of the saved remotes and of the settings file |
| `HUB_CLI_REQUEST_TIMEOUT` | The limit of each request to the hub, in seconds. It wins over the file: the option `requests.answer_timeout` |
| `HUB_CLI_RETRY_INTERVAL` | The wait before a new try or a new look, in seconds. It wins over the file: the options `requests.pause`, `server.start_interval` and `server.poll` |
| `HUB_CLI_RETRY_LIMIT` | The limit of a start that fails with an error 500 and of a stop, in seconds. It wins over the file: the options `server.start_limit` and `server.stop_limit` |

A hub that does not answer is tried again, as many times as the option `requests.tries` says. Then the command ends with exit code 1. The defaults of all these options are in [Settings](settings.md).

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Done |
| 1 | Failed |
| 2 | Wrong use, a setting is missing, or the settings file is wrong |
| 3 | The hub refused the token |
