# Klokast static site

This is a [Klokast](https://github.com/klokast/klokast-box) connector. It
installs `<box>-site`, one VM that serves a static website from a public Git
repository through a Cloudflare Tunnel. After a push to the branch,
`kk app static-site publish` puts it on the site.

The box opens no port to the Internet: the tunnel is outbound only. The VM has
no login, SSH server or package manager.

## Install

You need a box with the connectivity `edge-tunnel-ingress` in the Klokast
Instance, and a domain on Cloudflare ([zone setup][zone]).

### With an agent

Ask the agent on your AI runner for a website, and give it the domain and the
name of a new GitHub repository. The agent handles everything: it writes the
site, pushes it, installs this connector and publishes each new version.

**You must run these commands yourself, on your laptop.** They use your own
GitHub and Cloudflare logins, and the agent does not have these logins:

1. Create the repository. The VM reads it without a login, so it is public:

   ```sh
   gh repo create OWNER/NAME --public
   ```
2. Let the agent push to this repository, and to no other. `BOX-air` is the
   runner of the agent:

   ```sh
   kk connector repo grant OWNER/NAME --runner BOX-air
   ```
3. When the agent tells you that the VM is installed, put the site on the
   internet:

   ```sh
   kk connector public static-site www.example.com --redirect-apex
   ```

   This is step 2 of the next section.

### Without an agent

You need a public Git repository that has the site in the directory `www`.

1. Add the connector:

   ```sh
   kk connector add static-site \
     --repository https://github.com/klokast/klokast-static \
     --commit COMMIT --key KEY --box BOX \
     --set repository=https://github.com/OWNER/NAME
   ```

   `COMMIT` is the full commit ID of a release. `KEY` is the public key of the
   maintainer. A development deployment can omit the key.
   This repository has a small test page in `www/`. To test the connector
   before you have a site, use `--set repository=https://github.com/klokast/klokast-static`.
   Later, `kk connector update static-site --commit COMMIT --set repository=URL`
   changes it to your site.
2. Publish it at your hostname. `kk` makes the tunnel, the DNS record and the
   HTTPS settings in Cloudflare, and gives the token of the tunnel to the VM:

   ```sh
   kk connector public static-site www.example.com --redirect-apex
   ```

   The command opens the Cloudflare page where you make the short-lived API
   token that it needs. This is the only page that you use there. If the
   hostname has an old address, for example of a parking page, the command
   replaces it. It shows each change and asks before it makes them. See
   [publish an application][publish]. Leave out `--redirect-apex` when
   `example.com` must not redirect to `www.example.com`.

The operation `tunnel-token` of the VM succeeds only when the tunnel is
connected to Cloudflare. If it does not connect in 90 seconds, the VM returns
to the previous token and shows the error of `cloudflared`. For a tunnel that
you made in the dashboard, `kk app static-site tunnel-token` reads its token
without echo.

The VM keeps the token on its data disk, so an update of the VM needs no new
token.

[zone]: https://github.com/klokast/klokast-box/blob/main/doc/cloudflare.md#zone-setup
[publish]: https://github.com/klokast/klokast-box/blob/main/doc/cloudflare.md#publish-an-application

## Use

- `kk app static-site publish` publishes the newest commit of the branch, and
  shows the result.
- `kk app static-site status` shows the last result of the publisher, the
  commit in service and the state of the tunnel.

For a second website, install the connector again with a label, for example
`static-site-shop`
([more than one installation](https://github.com/klokast/klokast-box/blob/main/doc/connectors.md#more-than-one-installation)).
Use that name in place of `static-site` in each command.

The VM asks the Git host only for `publish`, and at its start when the
repository, the branch or the directory changed. A visit makes no request to
the Git host.

| Parameter | Default | Meaning |
| --- | --- | --- |
| `repository` | none | The HTTPS URL of the repository, without a user name. |
| `branch` | `main` | The branch to publish. |
| `source-dir` | `www` | The directory to publish. The other files are not on the site. |

The publisher refuses a commit as a whole, and the last good site stays in
service, when the directory has:

- a symbolic link or a submodule;
- a name with a character other than `A-Z a-z 0-9 . _ -`, or a name that starts
  with `.`; only the directory `.well-known` at the root is accepted;
- an empty file, or a file larger than 2 MiB;
- more than 160 MiB in total;
- an `.html` or `.htm` file without `<!doctype html>` or `<html>` in its first
  16 KiB.

A directory without its last slash redirects to the URL with the slash. The
server does not list directories.

## Design

| Program | Account | Reaches |
| --- | --- | --- |
| `darkhttpd` | `darkhttpd` | Only `127.0.0.1:8080` |
| `publisher` | `nobody` | The Git host, TCP 443 |
| `cloudflared` | `cloudflared` | The Cloudflare edge, UDP 7844; its certificates, TCP 443; `darkhttpd` |
| `operation` | `cloudflared` | The state of `cloudflared`, and the queue of the publisher |

- The nftables filter of the VM (`vm/static-site.nft`) enforces these flows. A
  route that somebody adds in the Cloudflare account can thus not reach the
  home network. It can reach the web server, and public addresses on TCP 443.
- `cloudflared` runs with `--post-quantum`: only a post-quantum key exchange,
  over QUIC. There is no fallback to TCP.
- Alpine has `cloudflared` only in `edge/testing`, without security support. An
  update of the connector installs the newest package.
- The site is also on the data disk, so it is in service after a power cut
  before the Git host answers.

## Tests

```sh
python3 -m unittest discover -s tests
```

The test of the web server runs when `DARKHTTPD` names the program of the
Alpine package `darkhttpd`.
