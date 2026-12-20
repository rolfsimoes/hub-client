# hub-client

**Start, change and stop your JupyterHub server from the terminal.**

[![PyPI](https://img.shields.io/pypi/v/hub-client)](https://pypi.org/project/hub-client/)
[![Python](https://img.shields.io/pypi/pyversions/hub-client)](https://pypi.org/project/hub-client/)
[![License](https://img.shields.io/pypi/l/hub-client)](https://github.com/rolfsimoes/hub-client/blob/main/LICENSE)

JupyterHub gives you a computer in the cloud, behind a web page. To start it, you open the browser,
log in, pick the options and wait. hub-client does the same with one command, which also works in a
script or over SSH.

```console
$ hub server new small
0:00 0% Server requested
0:08 50% Spawning server...
0:21 100% Server ready at /user/ana/
server: ready
```

## Install

```bash
pip install hub-client
```

It needs Python 3.11 or newer, and nothing else.

## First steps

**1. Get a token.** Open `https://YOUR-HUB/hub/token` in the browser and request one. It is the
password that hub-client uses.

**2. Add your hub.** Give it a name and your address on it. The command asks for the token.

```console
$ hub remote new work https://hub.example.org/user/ana/
Hub token:
remote work: stored
```

**3. See your server.**

```console
$ hub server ls
server running small jupyter/scipy-notebook up 2h05m idle 3m
```

That is all. The hub is saved, and you do not need the token again until it expires.

## Everyday use

A server starts with a *profile* (the size of the machine) and an *image* (the software on it). Your
hub defines both names. To find them, start the server once in the browser and run `hub server ls`:
above, they are `small` and `jupyter/scipy-notebook`.

```bash
hub remote set work --image jupyter/scipy-notebook   # save the image, to not type it again

hub server new small     # start
hub server set large     # change to a larger machine: stops the server and starts it again
hub server rm            # stop
```

Do you use more than one hub? Add each one with its name, and choose:

```bash
hub remote ls
hub --remote lab server ls
```

## Going further

**Behind a firewall.** Reach the hub through a SOCKS5 proxy, such as the one `ssh -D 1080` opens:

```bash
hub remote set work --socks 127.0.0.1:1080
```

**Sharing the output.** Hide your user name and the address of the hub:

```console
$ hub --mask remote ls
remote work https://***/user/***/ (default)
```

**On a slow line.** Give more time and more tries to each request. `hub settings new` makes a file with every time and limit, and [Settings](https://github.com/rolfsimoes/hub-client/blob/main/docs/settings.md) explains them.

**From Python.** The same client works in your code:

```python
import asyncio
from getpass import getpass

from hubclient import server
from hubclient.http import HttpClient

URL = "https://hub.example.org/user/ana/"


async def main():
    model = await server.server_model(HttpClient(), URL, getpass("Hub token: "))
    print("running" if model and model["ready"] else "not running")


asyncio.run(main())
```

## Learn more

- [Command reference](https://github.com/rolfsimoes/hub-client/blob/main/docs/commands.md): every
  command, environment variable and exit code, and where the token is kept.
- [Development](https://github.com/rolfsimoes/hub-client/blob/main/docs/development.md): how to run
  the tests.
- [Issues](https://github.com/rolfsimoes/hub-client/issues): questions and problems.

hub-client is young, and commands may still change. It is free software, under the
[MIT License](https://github.com/rolfsimoes/hub-client/blob/main/LICENSE).
