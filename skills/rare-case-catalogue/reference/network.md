# Network rare cases

Throttling tools used below: macOS Network Link Conditioner (Xcode additional tools), Linux `tc qdisc ... netem`, Chrome DevTools network throttling, Android emulator network settings, and an intercepting proxy such as mitmproxy or Charles.

### Band switch on a moving device
- Trigger: a dual-band access point with one SSID steers a moving device between 2.4 GHz and 5 GHz.
- Symptom: requests stall or fail for a second or more; the device may get a new DHCP lease and address; streams and websockets drop.
- Reproduce: on a dual-band router with one SSID, start a long upload and walk from next to the router to the edge of 5 GHz range, or force the band in the router settings mid-request.
- Expected: the request is retried safely or reported as failed with a retry option; no partial record is saved; a websocket reconnects and resumes from the last acknowledged message.

### Access-point roaming
- Trigger: the device moves between two access points of the same network.
- Symptom: a short gap with lost packets; long-lived connections reset; sometimes a new address.
- Reproduce: two access points with the same SSID on separate channels; start a sync and switch off the nearer one, or walk between them.
- Expected: same as a band switch; the app shows a reconnecting state rather than an error page.

### Wi-Fi to cellular handover
- Trigger: Wi-Fi drops and the OS moves traffic to cellular, or back.
- Symptom: open TCP connections die because the source address changed; requests in flight hang until timeout.
- Reproduce: on a phone, start an upload over Wi-Fi and turn Wi-Fi off; repeat in reverse.
- Expected: the client notices the network change event, cancels and retries in-flight idempotent requests, and asks before retrying a non-idempotent one.

### Address change mid-request
- Trigger: the client's IP address changes while a request is open (DHCP renewal, VPN up or down, interface switch).
- Symptom: the response never arrives; the server may still finish the work.
- Reproduce: on Linux, start a slow request and change the interface address with `ip addr`; or connect a VPN mid-request.
- Expected: timeout, then a status check or idempotent retry; the user is never charged or saved twice.

### Half-open socket
- Trigger: the peer vanishes without sending a reset (power loss, NAT table expiry, a firewall dropping packets).
- Symptom: the client believes the connection is open; writes succeed locally and reads block forever.
- Reproduce: open a connection, then drop its packets with `iptables -A INPUT -s <host> -j DROP` on Linux or a `pfctl` block rule on macOS.
- Expected: read timeouts and keepalives or heartbeats detect it within a stated time; the connection is closed and reopened.

### Edge-of-range flapping
- Trigger: signal at the edge of range, so the link goes up and down every few seconds.
- Symptom: retry storms, repeated reconnect banners, duplicate submissions from overlapping retries.
- Reproduce: script `tc qdisc change dev <if> root netem loss 100%` on and off every few seconds, or hold the device at the edge of range.
- Expected: retries back off with jitter; one request in flight per operation; the UI settles instead of flickering.

### High latency, jitter and loss
- Trigger: a congested or satellite link.
- Symptom: timeouts set for office Wi-Fi fire; requests arrive out of order; duplicates from client retries.
- Reproduce: `tc qdisc add dev <if> root netem delay 600ms 200ms loss 5%`, or Network Link Conditioner's "Very Bad Network" profile.
- Expected: timeouts fit the profile's slowest supported network; out-of-order responses do not overwrite newer state.

### Captive portal
- Trigger: hotel or airport Wi-Fi that answers every request with a login page.
- Symptom: JSON parsing fails on HTML; TLS fails on a redirected host; the app thinks it is online.
- Reproduce: run a local proxy that returns an HTML login page with status 200 or a 302 for every request.
- Expected: the client checks content type and status, reports "network needs sign-in", and does not cache the portal page as data.

### DNS change
- Trigger: the service moves to a new address, or the resolver changes when the network changes.
- Symptom: a long-running process keeps using the cached old address and fails until restart.
- Reproduce: point the host name at one server in `/etc/hosts`, start the client, then change the entry to another server and stop the first.
- Expected: the client honours the record's TTL or re-resolves after a connection failure.

### TLS re-handshake
- Trigger: the server rotates its certificate, a TLS-terminating proxy restarts, or session resumption is refused.
- Symptom: pinned clients fail; pooled connections error once on reuse.
- Reproduce: restart or swap the certificate on a local TLS proxy while the client holds pooled connections.
- Expected: one failed pooled connection is discarded and a fresh handshake succeeds; certificate pinning, if used, has a planned rotation path.

### Timeout after the server processed the request
- Trigger: the server commits the work, then the response is lost or arrives after the client timeout.
- Symptom: the client shows failure; a retry repeats the work (two orders, two emails, two charges).
- Reproduce: add a delay longer than the client timeout after the commit, using a debugger breakpoint or a proxy that holds the response.
- Expected: the client retries with the same idempotency key, or asks the server for the result before retrying.

### Retries without idempotency
- Trigger: any automatic retry (client library, load balancer, queue redelivery) on a POST or other non-idempotent call.
- Symptom: duplicate records or side effects with no user action.
- Reproduce: make the proxy drop the first response so the client library retries, then count server-side effects.
- Expected: non-idempotent calls carry an idempotency key that the server stores and checks, or they are not retried automatically.
