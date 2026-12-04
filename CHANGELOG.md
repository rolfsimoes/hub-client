# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - 2026-12-04

### Added

- Initial package: the API client copied from hub-terminal (`transport`, `http`, `auth`,
  `contents`), with direct and SOCKS5 connections and TLS.
- The `hub` command, with no subcommands yet.
- Workflow `mirror.yml`: copies each `v*` tag on `main` to the public mirror as one commit,
  without the agent files and the fork-flow workflows.
- Workflow `release.yml` publishes only a tag whose commit is on `main`.

[Unreleased]: https://github.com/rolfsimoes/hub-client/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/rolfsimoes/hub-client/releases/tag/v0.1.0
