import assert from "node:assert/strict";
import { test } from "node:test";
import { GraphModel, type Snapshot } from "./graphModel.ts";

const snap = (): Snapshot => ({
  seq: 1,
  processes: [
    { key: "1:1.0", ppid: 0, name: "launchd" },
    { key: "100:5.0", ppid: 1, name: "bash", user: "dan" },
    { key: "200:6.0", ppid: 100, name: "nc", user: "dan" }, // nc server
    { key: "300:7.0", ppid: 100, name: "nc", user: "dan" }, // nc client
    { key: "400:8.0", ppid: 1, name: "chrome", user: "dan" },
  ],
  connections: [
    { owner: "200:6.0", laddr: "127.0.0.1:5000", raddr: "", status: "LISTEN" },
    { owner: "200:6.0", laddr: "127.0.0.1:5000", raddr: "127.0.0.1:61000", status: "ESTABLISHED" },
    { owner: "300:7.0", laddr: "127.0.0.1:61000", raddr: "127.0.0.1:5000", status: "ESTABLISHED" },
    ...Array.from({ length: 40 }, (_, i) => ({
      owner: "400:8.0",
      laddr: `10.0.0.5:${50000 + i}`,
      raddr: "142.250.1.1:443",
      status: "ESTABLISHED",
    })),
  ],
});

test("parent edges come from ppid", () => {
  const g = new GraphModel();
  g.loadSnapshot(snap());
  assert.deepEqual([...g.parentEdges.get("100:5.0")!].sort(), ["200:6.0", "300:7.0"]);
});

test("two local processes on one connection get a single edge with the port (test 12)", () => {
  const g = new GraphModel();
  g.loadSnapshot(snap());
  assert.deepEqual(g.netEdges.get("200:6.0")!.get("300:7.0"), { port: 61000, count: 1 });
  assert.ok(g.netEdges.get("300:7.0")!.has("200:6.0"));
});

test("40 connections to one remote server are one edge with a count", () => {
  const g = new GraphModel();
  g.loadSnapshot(snap());
  assert.equal(g.remoteNodes.get("142.250.1.1"), "ip:142.250.1.1");
  assert.deepEqual(g.netEdges.get("400:8.0")!.get("ip:142.250.1.1"), { port: 443, count: 40 });
});

test("a delta that skips a sample is refused so the UI asks for RESYNC", () => {
  const g = new GraphModel();
  g.loadSnapshot(snap());
  const ok = g.applyDelta({ seq: 3, base_seq: 2, added: [], removed: [], changed: {}, conns_added: [], conns_removed: [] });
  assert.equal(ok, false);
  assert.equal(g.seq, 1);
});

test("a new child appears under its parent and a removed process disappears (test 11)", () => {
  const g = new GraphModel();
  g.loadSnapshot(snap());
  assert.ok(
    g.applyDelta({
      seq: 2,
      base_seq: 1,
      added: [{ key: "500:9.0", ppid: 100, name: "sleep" }],
      removed: ["400:8.0"],
      changed: { "100:5.0": { status: "sleeping" } },
      conns_added: [],
      conns_removed: [],
    }),
  );
  assert.ok(g.parentEdges.get("100:5.0")!.has("500:9.0"));
  assert.equal(g.nodes.has("400:8.0"), false);
  assert.equal(g.nodes.get("100:5.0")!.status, "sleeping");
  assert.equal(g.remoteNodes.size, 0); // chrome's connections went with it
});

test("focus keeps the nodes within two steps over both kinds of edges", () => {
  const g = new GraphModel();
  g.loadSnapshot(snap());
  assert.deepEqual([...g.focusSet("200:6.0")].sort(), ["1:1.0", "100:5.0", "200:6.0", "300:7.0"].sort());
  assert.deepEqual([...g.focusSet("200:6.0", 1)].sort(), ["100:5.0", "200:6.0", "300:7.0"]);
});

test("search finds by name, pid, user and port", () => {
  const g = new GraphModel();
  g.loadSnapshot(snap());
  assert.deepEqual(g.search("chrome").map((p) => p.key), ["400:8.0"]);
  assert.deepEqual(g.search("200").map((p) => p.key), ["200:6.0"]);
  assert.equal(g.search("dan").length, 4);
  assert.deepEqual(g.search("5000").map((p) => p.key).sort(), ["200:6.0", "300:7.0"]);
});
