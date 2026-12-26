# Klokast static site

This is a [Klokast](https://github.com/klokast/klokast-box) connector. It
installs `<box>-site`, one VM that serves a static website from a public Git
repository through a Cloudflare Tunnel. After a push to the branch,
`kk app static-site publish` puts it on the site.

The box opens no port to the Internet: the tunnel is outbound only. The VM has
no login, SSH server or package manager.

## Install

You need a box with the connectivity `edge-tunnel-ingress` in the Klokast
Instance, a domain on Cloudflare ([zone setup][zone]), and a public Git
repository that has the site in the directory `www`.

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
2. In Cloudflare, make one tunnel for this site. Add one published application
   route: your hostname, an empty path, the type HTTP and the URL
   `http://127.0.0.1:8080`. Keep exactly one proxied CNAME of the hostname, to
   the tunnel.
3. Cloudflare shows an install command. Copy only its token, the value that
   starts with `eyJ`. Do not run that command. Send the token to the VM; `kk`
   reads it without echo:

   ```sh
   kk app static-site tunnel-token
   ```

   The operation succeeds only when the tunnel is connected to Cloudflare. If
   it does not connect in 90 seconds, the VM returns to the previous token and
   shows the error of `cloudflared`.

The VM keeps the token on its data disk, so an update of the VM needs no new
token.

[zone]: https://github.com/klokast/klokast-box/blob/main/doc/cloudflare.md#zone-setup

## Use

- `kk app static-site publish` publishes the newest commit of the branch, and
  shows the result.
- `kk app static-site status` shows the last result of the publisher, the
  commit in service and the state of the tunnel.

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
