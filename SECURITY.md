# Security

## Supported versions

Only the latest state of the `master` branch gets fixes.

## Reporting a problem

Do not open a public issue. Use [Report a vulnerability](https://github.com/moghvh/REblox/security/advisories/new) on the repository's Security tab. Say what happens, how to reproduce it, and which commit you used. Leave out captures and account names.

This is a project of one person, so there is no promised response time.

## What counts

- Recovered scripts or specs that reach files, processes or the network while `check` or `decompile --check` runs them.
- A damaged or hostile snapshot, bytecode file or project folder that runs code or writes outside its output folder.
- An agent getting past the limits of the MCP server: its workspace folder, or the keys the user allowed.
- Names or account ids left in output that REblox says is cleaned of them.

Problems in Roblox itself go to Roblox, not here.
