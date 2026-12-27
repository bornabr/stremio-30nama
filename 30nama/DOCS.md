# Configuration

The app has two entry points. Home Assistant authenticates the setup page through ingress. Stremio connects to a separate HTTPS port using the private install link. Do not port-forward either service to the public internet.

## Home Wi-Fi with DuckDNS

1. Reserve a local IP address for the Home Assistant machine in your router.
2. Register a dedicated hostname with [DuckDNS](https://www.duckdns.org/). Install the [official DuckDNS app](https://github.com/home-assistant/apps/blob/master/duckdns/DOCS.md) and set its hostname and token in Home Assistant. Configure it to accept the Let's Encrypt terms and obtain a certificate. Set its IPv4 option to the reserved local address. Keep the token in Home Assistant.
3. From each viewing device, confirm the hostname resolves to the reserved private address. Some routers block DNS responses that point to private addresses. In that case add a local DNS record for the hostname on the router or local DNS service.
4. In **30nama for Stremio**, set `hostname` to the DuckDNS name without `https://`. Use the certificate filenames generated under `/ssl`. The defaults are `fullchain.pem` and `privkey.pem`. For an existing DuckDNS app, preserve its current configuration and verify that the certificate covers your chosen name.
5. If changing port mapping, set the host-side network port and `https_port` to the same value. The default is 18443. Open the app's setup page, sign in, and copy the install URL.

The app reads the renewed certificate from `/ssl` automatically. A hostname and certificate from another DNS provider also work if the name resolves privately and matches the certificate.

## Troubleshooting

- **Missing install link** — Check the app log. Verify that the hostname is set and both TLS files exist in `/ssl`.
- **No files listed** — Open the app and check sign-in. Verify your Gold subscription and that 30nama has files for that title or episode. The add-on only returns exact IMDb matches. Give 30nama time to recover if it rate limits requests.
- **A file won't play** — Try the same file using 30nama's instructions. Check network location, codec and container compatibility. Different releases remain available for you to choose manually.
- **Disconnected account** — Approve a new QR code in the setup page. Signing out clears the local session.
- **Shared install link** — Use **Replace link** in setup and reinstall the add-on on any device you use. Keep the URL and your account session private.
