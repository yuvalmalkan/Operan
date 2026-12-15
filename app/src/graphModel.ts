// The graph model of the UI: process nodes, parent edges, network edges and remote addresses.
// Plain TypeScript with no framework, so it can be tested on its own (node --test).

export interface ProcInfo {
  key: string; // "pid:create_time"
  ppid: number;
  name: string;
  exe?: string;
  user?: string;
  status?: string;
  cpu_percent?: number;
  memory_rss?: number;
  num_threads?: number;
  is_service?: boolean;
  access_limited?: boolean;
}

export interface ConnInfo {
  owner: string; // process key
  laddr: string; // "ip:port"
  raddr: string; // "" when there is no remote side (LISTEN)
  status: string;
}

export interface Snapshot {
  seq: number;
  processes: ProcInfo[];
  connections: ConnInfo[];
}

export interface Delta {
  seq: number;
  base_seq: number;
  added: ProcInfo[];
  removed: string[];
  changed: Record<string, Partial<ProcInfo>>;
  conns_added: ConnInfo[];
  conns_removed: ConnInfo[];
}

export interface NetEdge {
  port: number;
  count: number;
}

const pidOf = (key: string): number => Number(key.split(":")[0]);
const portOf = (addr: string): number => Number(addr.slice(addr.lastIndexOf(":") + 1));
const ipOf = (addr: string): string => addr.slice(0, addr.lastIndexOf(":"));
const connId = (c: ConnInfo): string => `${c.owner}|${c.laddr}|${c.raddr}|${c.status}`;

export class GraphModel {
  nodes = new Map<string, ProcInfo>();
  parentEdges = new Map<string, Set<string>>(); // parent key -> child keys
  netEdges = new Map<string, Map<string, NetEdge>>(); // node -> neighbour -> port and connection count
  remoteNodes = new Map<string, string>(); // remote IP -> its node id ("ip:1.2.3.4")
  seq = -1;
  private conns = new Map<string, ConnInfo>();

  /** Build the graph from scratch: a node per process, an edge by ppid, and the network edges. */
  loadSnapshot(snap: Snapshot): void {
    this.nodes.clear();
    this.conns.clear();
    for (const p of snap.processes) this.nodes.set(p.key, p);
    for (const c of snap.connections) this.conns.set(connId(c), c);
    this.rebuildParents();
    this.buildNetEdges([...this.conns.values()]);
    this.seq = snap.seq;
  }

  /** Apply one delta. Returns false when it does not continue the current state (the UI asks for RESYNC). */
  applyDelta(d: Delta): boolean {
    if (d.base_seq !== this.seq) return false;
    for (const key of d.removed) this.nodes.delete(key);
    for (const p of d.added) this.nodes.set(p.key, p);
    for (const [key, fields] of Object.entries(d.changed)) {
      const old = this.nodes.get(key);
      if (old) this.nodes.set(key, { ...old, ...fields });
    }
    for (const c of d.conns_removed) this.conns.delete(connId(c));
    for (const c of d.conns_added) this.conns.set(connId(c), c);
    this.rebuildParents();
    this.buildNetEdges([...this.conns.values()]);
    this.seq = d.seq;
    return true;
  }

  private rebuildParents(): void {
    this.parentEdges.clear();
    const byPid = new Map<number, string>();
    for (const key of this.nodes.keys()) byPid.set(pidOf(key), key);
    for (const p of this.nodes.values()) {
      const parent = byPid.get(p.ppid);
      if (parent === undefined || parent === p.key) continue;
      if (!this.parentEdges.has(parent)) this.parentEdges.set(parent, new Set());
      this.parentEdges.get(parent)!.add(p.key);
    }
  }

  /**
   * The hash-table algorithm: first a map from every local address (IP and port, LISTEN included)
   * to the process that holds it; then, for each ESTABLISHED connection, the remote address is
   * looked up in that map. Found: an edge between two local processes. Not found: an edge to the
   * node of the remote IP, so 40 connections to one server are one edge with a count. O(N).
   */
  buildNetEdges(conns: ConnInfo[]): void {
    this.netEdges.clear();
    this.remoteNodes.clear();
    const local = new Map<string, string>();
    for (const c of conns) if (c.laddr) local.set(c.laddr, c.owner);
    for (const c of conns) {
      if (c.status !== "ESTABLISHED" || !c.raddr || !this.nodes.has(c.owner)) continue;
      const peer = local.get(c.raddr);
      let other: string;
      if (peer !== undefined) {
        if (peer === c.owner) continue;
        // Both ends of a local connection are listed; draw each pair once.
        if (peer < c.owner) continue;
        other = peer;
      } else {
        const ip = ipOf(c.raddr);
        other = this.remoteNodes.get(ip) ?? `ip:${ip}`;
        this.remoteNodes.set(ip, other);
      }
      this.link(c.owner, other, portOf(c.raddr));
      this.link(other, c.owner, portOf(c.raddr));
    }
  }

  private link(a: string, b: string, port: number): void {
    if (!this.netEdges.has(a)) this.netEdges.set(a, new Map());
    const edges = this.netEdges.get(a)!;
    const e = edges.get(b);
    if (e) e.count += 1;
    else edges.set(b, { port, count: 1 });
  }

  private neighbours(key: string): string[] {
    const out = new Set<string>(this.parentEdges.get(key) ?? []);
    const parent = this.nodes.get(key);
    if (parent) for (const [p, kids] of this.parentEdges) if (kids.has(key)) out.add(p);
    for (const other of this.netEdges.get(key)?.keys() ?? []) out.add(other);
    return [...out];
  }

  /** Focus mode: BFS over both kinds of edges up to ``depth`` (2 by default). O(V+E) of the part scanned. */
  focusSet(key: string, depth = 2): Set<string> {
    const seen = new Set<string>([key]);
    let frontier = [key];
    for (let d = 0; d < depth && frontier.length; d++) {
      const next: string[] = [];
      for (const node of frontier) {
        for (const n of this.neighbours(node)) {
          if (!seen.has(n)) {
            seen.add(n);
            next.push(n);
          }
        }
      }
      frontier = next;
    }
    return seen;
  }

  /** Processes whose name, PID, user or one of whose ports match the query. */
  search(query: string): ProcInfo[] {
    const q = query.trim().toLowerCase();
    if (!q) return [];
    const ports = new Map<string, Set<string>>();
    for (const c of this.conns.values()) {
      for (const addr of [c.laddr, c.raddr]) {
        if (!addr) continue;
        if (!ports.has(c.owner)) ports.set(c.owner, new Set());
        ports.get(c.owner)!.add(String(portOf(addr)));
      }
    }
    return [...this.nodes.values()].filter(
      (p) =>
        p.name.toLowerCase().includes(q) ||
        String(pidOf(p.key)) === q ||
        (p.user ?? "").toLowerCase().includes(q) ||
        (ports.get(p.key)?.has(q) ?? false),
    );
  }
}
