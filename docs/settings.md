# Settings

hub-client has options for the times it waits, the number of tries and some limits. On a slow line, or with a hub that takes long to start a server, you may want other values than the defaults. You set them in a TOML file of your own, with no change in the code.

An option never holds a token. The tokens are in the saved remotes, as the [command reference](commands.md#the-token) says. A settings file that has a token, a password or a secret is refused.

## Make the file

```bash
hub settings new
```

It prints the path of the file. The file has every option as a comment, with what it does. To change an option, take away the `# ` at the start of its line and write the new value. The options that you do not write keep their defaults. The command never changes a file that exists: it says so and ends with exit code 1. It does the same when a file is in the place of the folder.

## See the values in use

```console
$ hub settings ls
requests.connect_timeout = 15.0  (default)
requests.answer_timeout = 180  (/home/<you>/.config/hub-client/config.toml)
...
```

It prints one line for each option, with its value and where the value comes from: the path of the file, or `default`. It does not show the environment variables.

## Where the file is

The file is `config.toml`, in the same folder as the saved remotes. It is the first of these folders that is set:

1. `HUB_CLI_CONFIG_DIR`
2. `$XDG_CONFIG_HOME/hub-client`
3. `~/.config/hub-client`

With no file, every option has its default. A `config.toml` in the current folder is not read, so a folder that you download changes nothing.

## Which value wins

From the strongest to the weakest:

1. An environment variable of the command, or an argument in a Python program.
2. The file.
3. The default.

| Variable | Options that it sets |
|---|---|
| `HUB_CLI_REQUEST_TIMEOUT` | `requests.answer_timeout` |
| `HUB_CLI_RETRY_INTERVAL` | `requests.pause`, `server.start_interval` and `server.poll` |
| `HUB_CLI_RETRY_LIMIT` | `server.start_limit` and `server.stop_limit` |

`HUB_CLI_REQUEST_TIMEOUT` sets the time of each request to the hub. The limit on silence of the connection changes only when the variable is longer than the option.

## The options

The times are in seconds and may have a decimal part. The other options are whole numbers.

| Option | Default | Unit | What it does |
|---|---|---|---|
| `requests.connect_timeout` | 15.0 | seconds, above 0 | How long to wait for the connection to the hub, the server or the proxy. |
| `requests.answer_timeout` | 60.0 | seconds, above 0 | How long to wait for an answer. For a request to the hub, it is the time of the whole request, with the connection. For a transfer of a file, it is the time without any data: a transfer that still moves is not cut. |
| `requests.close_timeout` | 1.0 | seconds, above 0 | How long to wait for a connection to close after its answer. |
| `requests.slowest_upload` | 16384 | bytes per second, above 0 | The speed of the slowest line. The answer to a request that sends data gets more time: the size of the data divided by this number. A slower line needs a lower number. |
| `requests.tries` | 4 | tries, above 0 | How many times to ask a hub that does not answer, with the first time. |
| `requests.pause` | 2.0 | seconds, 0 or more | The wait between two of these tries. |
| `connection.keepalive_idle` | 60 | seconds, above 0 | The time without data before the system checks that an open connection still works. Linux takes 32767 at most. |
| `connection.keepalive_interval` | 15 | seconds, above 0 | The time between two of these checks. Linux takes 32767 at most. |
| `connection.keepalive_count` | 4 | checks, above 0 | How many checks without an answer end the connection. Linux takes 127 at most. |
| `server.start_interval` | 15.0 | seconds, above 0 | The wait before a start is sent again, when the hub answers it with an error 500. |
| `server.start_limit` | 150.0 | seconds, above 0 | The time in all to send a start again after an error 500. |
| `server.poll` | 2.0 | seconds, above 0 | The time between two looks at a server that is stopping. |
| `server.stop_limit` | 300.0 | seconds, above 0 | How long to wait for a server to stop. |
| `server.progress_limit` | 600.0 | seconds, above 0 | How long to wait for a server to be ready after its start. |

`server.progress_limit` acts in the command; in a Python program, `server.progress()` has no limit of its own for the whole start.

A keepalive number that the system refuses is not used: a warning in the log names the option and its value, and the connection goes on.

## An example for a slow line

This file gives more time to each request, more tries, and more time for a server to start. The other options keep their defaults.

```toml
[requests]
connect_timeout = 60
answer_timeout = 180
slowest_upload = 4096
tries = 8

[server]
progress_limit = 1800
```

## A wrong file

Nothing of a wrong file is used. A command that uses an option ends with exit code 2 before any request, with one line that names the file, the option and what it expects:

```text
hub: /home/<you>/.config/hub-client/config.toml: requests.tries = 0 is not valid: expected a whole number above 0
```

The faults are: a file that cannot be read, is not a regular file or is not TOML, a section or an option that does not exist (the line gives the nearest name), a value of a wrong type or out of its range, and a key with `token`, `password` or `secret` in its name. The value of such a key is never shown.

The commands that use no option, such as `hub remote ls` and `hub --help`, still work.

## In a Python program

The library reads the same file, at the first use of an option and not at the import. To use another file, call `configure`. It reads the file at once, so a mistake shows there. It holds for the next requests of the program.

```python
import pathlib

from hubclient.settings import settings

pathlib.Path("project.toml").write_text("[requests]\ntries = 8\n", encoding="utf-8")
settings.configure("project.toml")
print(settings.get("requests.tries"), settings.source("requests.tries"))
settings.configure()  # the file of the user again
```

```text
8 project.toml
```

A wrong file raises `SettingsError`, which is a `ValueError`. A file that does not exist raises `FileNotFoundError` when you give it to `configure`. After an error the settings stay as they were.

An argument wins over the file, such as `ConnectionTransport(timeout=30)`, `HttpClient(idle_limit=120)` or `server.server_model(..., timeout=120)`. With no argument, or with `None`, the option is used.
