// Parity test: services_client.js (browser) and discovery.url_for (desktop app) must
// compose identical URLs for the same services. Divergence means the two surfaces open
// different links. Run: node tests/test_parity.js
const SC = require("../services_client.js");
const { execFileSync } = require("child_process");
const TS = "100.64.0.1";

const services = [
  { port: 3000, binds: ["0.0.0.0", "[::]"] },
  { port: 9008, binds: [TS] },
  { port: 8766, binds: ["127.0.0.1"] },
  { port: 8181, binds: ["[::1]"] },
  { port: 47618, binds: ["[fd7a:115c:a1e0::f93b:5f28]"] },
  { port: 8090, binds: ["0.0.0.0"], path: "/ui/map.html" },
  { port: 8091, binds: ["*"], path: "/docs" },
  { port: 443, binds: ["*"], tls: true },
  { port: null, binds: [], url: "https://web.geolibre.app" },
  { port: null, binds: [] },
];
const hosts = ["localhost", "127.0.0.1", TS, "my-node.ts.net", "::1"];

const js = services.map(s => hosts.map(h => SC.url(s, h, TS)));
const py = JSON.parse(execFileSync("python3", [__dirname + "/parity_bridge.py"], {
  input: JSON.stringify({ services, hosts, ts: TS }),
}).toString());

let fails = 0;
for (let i = 0; i < services.length; i++)
  for (let j = 0; j < hosts.length; j++)
    if (JSON.stringify(js[i][j]) !== JSON.stringify(py[i][j])) {
      console.log(`MISMATCH port=${services[i].port} host=${hosts[j]}: js=${js[i][j]} py=${py[i][j]}`);
      fails++;
    }
if (fails) { console.log(`FAIL ${fails} mismatches`); process.exit(1); }
console.log(`PASS parity: ${services.length * hosts.length} combinations identical`);