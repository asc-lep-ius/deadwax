# Tailscale fixtures

What `tailscale` 1.104 prints on a node serving `request --serve`, recorded on
2026-11-21 and trimmed to the fields `deadwax doctor` reads, with
the tailnet name, addresses and capability replaced (#145). `127.0.0.1:8790` is
the request server; the tests point it at their own port.

- `serve-plain.json` — `tailscale serve status --json`: 8443 to the request
  server, 8444 to something else, no Funnel.
- `serve-funnel.json` — the same with Funnel on for 8443.
- `serve-none.json` — nothing served.
- `serve-foreground.json` — written by hand, not recorded: a raw TCP forward on
  443, and a foreground `tailscale funnel` session on 8443, which serve status
  nests under `Foreground`.
- `status-plain.json` — `tailscale status --json`: no exit node; the node
  offers itself as one, which is not using one.
- `status-exit-node.json` — a peer in use as the exit node.
- `prefs-plain.json` — `tailscale debug prefs`: no exit node chosen.
- `prefs-exit-node.json` — an exit node chosen but not yet connected, so the
  status alone shows nothing.
- `prefs-text.json` — not JSON, as a tailscale whose `debug prefs` changed
  shape would print; the name is only what the fake runner looks for.
