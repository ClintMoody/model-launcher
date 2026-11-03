// Reachability matrix for services_client.js. Run: node tests/test_services_client.js
const SC = require("../services_client.js");
const TS = "100.64.0.1";
let fails = [], n = 0;
function eq(name, got, want) { n++; if (JSON.stringify(got) !== JSON.stringify(want)) fails.push(`${name}: got ${JSON.stringify(got)} want ${JSON.stringify(want)}`); }

const wildcard = { port: 3000, binds: ["*", "[::]"] };
const tsOnly   = { port: 9008, binds: [TS] };
const loopOnly = { port: 8766, binds: ["127.0.0.1"] };
const v6Loop   = { port: 8181, binds: ["[::1]"] };
const noPort   = { port: null, binds: [] };

// --- from the box (localhost)
eq("box: wildcard reachable", SC.reach(wildcard, "localhost", TS), { reachable: true, host: "localhost", via: "wildcard" });
eq("box: tailscale-bound reachable via literal IP", SC.reach(tsOnly, "localhost", TS).reachable, true);
eq("box: tailscale-bound uses literal IP", SC.reach(tsOnly, "localhost", TS).host, TS);
eq("box: loopback reachable", SC.reach(loopOnly, "localhost", TS), { reachable: true, host: "localhost", via: "loopback" });
eq("box: v6 loopback reachable", SC.reach(v6Loop, "localhost", TS), { reachable: true, host: "localhost", via: "loopback" });
eq("box: loopback matched as class, not string", SC.reach(loopOnly, "127.0.0.1", TS).reachable, true);

// --- from a phone on Tailscale, by IP
eq("phone: wildcard via current host", SC.reach(wildcard, TS, TS), { reachable: true, host: TS, via: "wildcard" });
eq("phone: tailscale-bound exact", SC.reach(tsOnly, TS, TS), { reachable: true, host: TS, via: "exact" });
eq("phone: loopback NOT reachable", SC.reach(loopOnly, TS, TS), { reachable: false, reason: "local-only", label: "Local only" });

// --- from a MagicDNS hostname
eq("magicdns: wildcard", SC.reach(wildcard, "my-node.ts.net", TS).reachable, true);
eq("magicdns: tailscale-bound falls back to literal IP", SC.reach(tsOnly, "my-node.ts.net", TS).host, TS);
eq("magicdns: loopback not reachable", SC.reach(loopOnly, "my-node.ts.net", TS).reason, "local-only");

// --- no-port service never offers a link
eq("no port", SC.reach(noPort, "localhost", TS), { reachable: false, reason: "no-port", label: "No port" });

// --- URL composition
eq("url from box", SC.url(wildcard, "localhost", TS), "http://localhost:3000/");
eq("url from phone", SC.url(wildcard, TS, TS), `http://${TS}:3000/`);
eq("url tailscale-bound from box", SC.url(tsOnly, "localhost", TS), `http://${TS}:9008/`);
eq("url loopback from box", SC.url(loopOnly, "localhost", TS), "http://localhost:8766/");
eq("url loopback from phone is null", SC.url(loopOnly, TS, TS), null);
eq("url with path", SC.url({ port: 5001, binds: ["*"], path: "/ui" }, "localhost", TS), "http://localhost:5001/ui");
eq("url https", SC.url({ port: 443, binds: ["*"], tls: true }, "localhost", TS), "https://localhost:443/");
eq("url ipv6 host bracketed", SC.url({ port: 3000, binds: ["*"] }, "::1", TS), "http://[::1]:3000/");

// --- visibility
eq("web visible", SC.visible({ kind: "web" }, false), true);
eq("api visible", SC.visible({ kind: "api" }, false), true);
eq("internal hidden by default", SC.visible({ kind: "internal" }, false), false);
eq("internal shown on toggle", SC.visible({ kind: "internal" }, true), true);
eq("non-http hidden by default", SC.visible({ kind: "non-http" }, false), false);

// --- pinned extras with an explicit URL (off-box services) work from anywhere
const pinned = { port: null, binds: ["*"], url: "https://web.geolibre.app", kind: "web" };
eq("pinned reachable from box", SC.reach(pinned, "localhost", TS).reachable, true);
eq("pinned reachable from phone", SC.reach(pinned, TS, TS).reachable, true);
eq("pinned url verbatim", SC.url(pinned, "localhost", TS), "https://web.geolibre.app");
eq("pinned url ignores bind rules", SC.url({ port: null, binds: [], url: "https://x.test/a" }, TS, TS), "https://x.test/a");

if (fails.length) { console.log(`FAIL ${fails.length}`); fails.forEach(f => console.log("  - " + f)); process.exit(1); }
console.log("PASS services_client: " + n + " checks");