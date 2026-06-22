#!/usr/bin/env python3
"""
MikroTik network weathermap.

Polls one or more RouterOS devices over the REST API, auto-discovers the
topology from LLDP/MNDP neighbor data, computes live per-link utilization,
and serves an auto-refreshing HTML dashboard (OVH/Cacti weathermap style).

Usage:
    pip install -r requirements.txt
    cp routers.example.yaml routers.yaml   # edit credentials
    python3 weathermap.py                  # http://localhost:8088

Options:
    --config routers.yaml
    --host 0.0.0.0
    --port 8088
    --interval 5         seconds between router polls
"""

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
import urllib3
import yaml

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HERE = Path(__file__).resolve().parent


# --------------------------------------------------------------------------- #
# RouterOS REST client
# --------------------------------------------------------------------------- #
class RouterOS:
    def __init__(self, name, host, user, password, scheme="https", port=443,
                 verify_tls=False, default_capacity_bps=1_000_000_000):
        self.name = name
        self.host = host
        self.base = f"{scheme}://{host}:{port}/rest"
        self.auth = (user, password)
        self.verify = verify_tls
        self.default_capacity_bps = int(default_capacity_bps)
        self.identity = name          # refined after first poll
        self.online = False
        self.error = None

    def _get(self, path):
        r = requests.get(self.base + path, auth=self.auth,
                         verify=self.verify, timeout=8)
        r.raise_for_status()
        return r.json()

    def _post(self, path, payload):
        r = requests.post(self.base + path, json=payload, auth=self.auth,
                          verify=self.verify, timeout=8)
        r.raise_for_status()
        return r.json()

    def _monitor_rates(self, ethernet):
        """Actual negotiated link rate per ethernet iface via monitor (POST).

        The 'speed' field on /interface/ethernet is only valid when
        auto-negotiation is disabled, so SFP/SFP+ ports usually report it
        blank. 'monitor' returns the real negotiated rate (e.g. '10Gbps').
        """
        ids = [e.get(".id") for e in ethernet
               if isinstance(e, dict) and e.get(".id")]
        if not ids:
            return {}
        try:
            rows = self._post("/interface/ethernet/monitor",
                              {"once": "true", "numbers": ",".join(ids),
                               ".proplist": "name,rate,status"})
        except Exception:
            return {}
        rates = {}
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("name"):
                bps = speed_to_bps(row.get("rate"))
                if bps:
                    rates[row["name"]] = bps
        return rates

    def _model(self):
        """Best-effort hardware model string (e.g. 'CCR2004-1G-12S+2XS')."""
        try:
            rb = self._get("/system/routerboard")
            if isinstance(rb, dict):
                m = rb.get("model") or rb.get("board-name")
                if m:
                    return m
        except Exception:
            pass
        try:
            res = self._get("/system/resource")
            if isinstance(res, dict):
                return res.get("board-name") or ""
        except Exception:
            pass
        return ""

    def poll(self):
        """Return (interfaces, ethernet, rates, bonds, neighbors, identity, model)."""
        interfaces = self._get("/interface")
        try:
            ethernet = self._get("/interface/ethernet")
        except Exception:
            ethernet = []
        rates = self._monitor_rates(ethernet)
        try:
            bonds = self._get("/interface/bonding")
        except Exception:
            bonds = []
        try:
            neighbors = self._get("/ip/neighbor")
        except Exception:
            neighbors = []
        try:
            ident = self._get("/system/identity")
            identity = ident.get("name", self.name) if isinstance(ident, dict) else self.name
        except Exception:
            identity = self.name
        model = self._model()
        return interfaces, ethernet, rates, bonds, neighbors, identity, model


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def to_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def speed_to_bps(speed):
    """RouterOS ethernet 'speed' like '1Gbps', '100Mbps' -> bits/sec."""
    if not speed:
        return None
    s = str(speed).lower().replace("bps", "").strip()
    mult = 1
    if s.endswith("t"):
        mult, s = 1_000_000_000_000, s[:-1]
    elif s.endswith("g"):
        mult, s = 1_000_000_000, s[:-1]
    elif s.endswith("m"):
        mult, s = 1_000_000, s[:-1]
    elif s.endswith("k"):
        mult, s = 1_000, s[:-1]
    try:
        return int(float(s) * mult)
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# Poller: maintains shared graph state
# --------------------------------------------------------------------------- #
class Poller:
    def __init__(self, routers, interval=5):
        self.routers = routers
        self.interval = interval
        self.lock = threading.Lock()
        self.prev = {}            # (router, ifname) -> (rx, tx, ts)
        self.link_cache = {}      # link-key -> {"link": dict, "ts": float}
        self._bond_comment = {}   # (node_id, bond) -> comment
        self.state = {"nodes": [], "links": [], "updated": 0, "interval": interval}

    def start(self):
        t = threading.Thread(target=self._loop, daemon=True)
        t.start()

    def _loop(self):
        while True:
            try:
                self._poll_once()
            except Exception as e:                      # never kill the loop
                print("poll error:", e)
            time.sleep(self.interval)

    def _poll_once(self):
        now = time.time()
        nodes = {}        # id -> node dict
        links = []

        # Managed router nodes
        identity_map = {}     # identity(lower) -> node id
        per_router_data = {}

        for r in self.routers:
            node_id = f"r:{r.name}"
            try:
                interfaces, ethernet, rates, bonds, neighbors, identity, model = r.poll()
                r.identity, r.online, r.error = identity, True, None
            except Exception as e:
                r.online, r.error = False, str(e)
                nodes[node_id] = {"id": node_id, "label": r.name, "kind": "router",
                                  "online": False, "error": str(e)}
                continue

            nodes[node_id] = {"id": node_id, "label": r.identity or r.name,
                              "kind": "router", "online": True, "error": None,
                              "model": model}
            identity_map[(r.identity or r.name).lower()] = node_id
            identity_map[r.host.lower()] = node_id
            per_router_data[r.name] = (r, interfaces, ethernet, rates, bonds, neighbors)

        # port -> bond name (so member links can be collapsed into one bondX)
        port_to_bond = {}     # (node_id, portname) -> bond name
        bond_comment = {}     # (node_id, bond name) -> comment
        for rname, (r, interfaces, ethernet, rates, bonds, neighbors) in per_router_data.items():
            node_id = f"r:{rname}"
            for bd in bonds:
                if not isinstance(bd, dict):
                    continue
                bname = bd.get("name")
                bond_comment[(node_id, bname)] = (bd.get("comment") or "").strip()
                for s in [p.strip() for p in (bd.get("slaves") or "").split(",") if p.strip()]:
                    port_to_bond[(node_id, s)] = bname
        self._bond_comment = bond_comment

        # --- Index physical ports and their neighbors ---------------------- #
        # Topology is derived from PHYSICAL ethernet ports only. Logical
        # interfaces (bonds, bridges, VLANs/trunks) are intentionally ignored:
        # they ride over the same copper/fiber and would otherwise be counted
        # as extra links and have their "capacities" summed nonsensically.
        #
        # IMPORTANT: MNDP neighbours are flooded across an L2 domain, so a port
        # can "see" devices it is not directly cabled to. We therefore require
        # BIDIRECTIONAL agreement: port A links to port B only if A sees B's MAC
        # and B also sees A's MAC. That rejects phantom/indirect neighbours and
        # is robust to duplicate identities (e.g. two routers both "MikroTik").
        mac_to_port = {}          # own-mac(lower) -> (node_id, ifname)
        port_own_mac = {}         # (node_id, ifname) -> own-mac
        port_nbr_macs = {}        # (node_id, ifname) -> set(remote macs seen)
        nbr_by_port = {}          # (node_id, ifname) -> list(neighbor dicts)

        for rname, (r, interfaces, ethernet, rates, bonds, neighbors) in per_router_data.items():
            node_id = f"r:{rname}"
            for e in ethernet:
                if not isinstance(e, dict):
                    continue
                mac = (e.get("mac-address") or "").lower()
                name = e.get("name")
                if not mac or not name:
                    continue
                mac_to_port[mac] = (node_id, name)
                port_own_mac[(node_id, name)] = mac
            for nb in neighbors:
                if not isinstance(nb, dict):
                    continue
                rmac = (nb.get("mac-address") or "").lower()
                for part in [p.strip() for p in nb.get("interface", "").split(",") if p.strip()]:
                    pk = (node_id, part)
                    nbr_by_port.setdefault(pk, []).append(nb)
                    if rmac:
                        port_nbr_macs.setdefault(pk, set()).add(rmac)

        seen_pairs = set()    # {frozenset((node,if),(node,if))} dedup both ends

        # --- Walk each router's physical ports and match peers by MAC ------- #
        for rname, (r, interfaces, ethernet, rates, bonds, neighbors) in per_router_data.items():
            node_id = f"r:{rname}"
            itf_by_name = {i.get("name"): i for i in interfaces if isinstance(i, dict)}

            for e in ethernet:
                if not isinstance(e, dict) or e.get("disabled") == "true":
                    continue
                ifname = e.get("name", "")
                # counters live on the matching /interface row
                itf = itf_by_name.get(ifname, {})
                running = itf.get("running") == "true"
                if not running:
                    continue
                rx = to_int(itf.get("rx-byte"))
                tx = to_int(itf.get("tx-byte"))

                key = (rname, ifname)
                rx_bps = tx_bps = 0.0
                if key in self.prev:
                    prx, ptx, pts = self.prev[key]
                    dt = now - pts
                    if dt > 0:
                        rx_bps = max(0.0, (rx - prx) * 8 / dt)
                        tx_bps = max(0.0, (tx - ptx) * 8 / dt)
                self.prev[key] = (rx, tx, now)

                cap = (rates.get(ifname) or speed_to_bps(e.get("speed"))
                       or r.default_capacity_bps)
                util = max(rx_bps, tx_bps) / cap if cap else 0.0

                # prefer the interface comment as the human label
                comment = (itf.get("comment") or e.get("comment") or "").strip()
                disp = comment or ifname

                pk = (node_id, ifname)
                own_mac = port_own_mac.get(pk, "")
                # find a managed peer that mutually sees us
                peer = None
                for m in port_nbr_macs.get(pk, ()):
                    cand = mac_to_port.get(m)
                    if cand and cand[0] != node_id and \
                            own_mac in port_nbr_macs.get(cand, set()):
                        peer = cand
                        break

                if peer:
                    rnode, rif = peer
                    pair = frozenset((pk, (rnode, rif)))
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    links.append({
                        "source": node_id, "target": rnode,
                        "iface": ifname, "peer_iface": rif,
                        "rx_bps": rx_bps, "tx_bps": tx_bps,
                        "capacity": cap, "util": util,
                        "running": running, "members": 1,
                        "kind": "managed", "desc": comment,
                        "local_bond": port_to_bond.get(pk),
                        "remote_bond": port_to_bond.get((rnode, rif)),
                    })
                    continue

                # no mutual managed peer: pick an unmanaged neighbour if any,
                # else a stub. Indirect (flooded) sightings of managed devices
                # are ignored so they don't create phantom links.
                unmanaged = next((nb for nb in nbr_by_port.get(pk, [])
                                  if (nb.get("mac-address") or "").lower() not in mac_to_port),
                                 None)
                if unmanaged:
                    label = unmanaged.get("identity") or unmanaged.get("address") or \
                        unmanaged.get("mac-address") or "device"
                    target_id = f"n:{rname}:{ifname}:{label}"
                    nodes.setdefault(target_id, {
                        "id": target_id, "label": label, "kind": "neighbor",
                        "online": True, "platform": unmanaged.get("platform", "")})
                else:
                    # connected physical port with no usable neighbor -> stub,
                    # shown even at zero traffic so ports don't flicker away
                    target_id = f"s:{rname}:{ifname}"
                    nodes[target_id] = {"id": target_id, "label": disp,
                                        "kind": "stub", "online": True}

                links.append({
                    "source": node_id, "target": target_id,
                    "iface": ifname,
                    "rx_bps": rx_bps, "tx_bps": tx_bps,
                    "capacity": cap, "util": util,
                    "running": running, "members": 1,
                    "kind": "edge", "desc": comment,
                })

        # collapse bonded member links into a single bondX link
        links = self._bundle_bonds(links)
        # keep links/nodes stable across transient neighbour-refresh gaps
        links, nodes = self._apply_link_ttl(links, nodes, now)

        with self.lock:
            self.state = {"nodes": list(nodes.values()), "links": links,
                          "updated": now, "interval": self.interval}

    def _bundle_bonds(self, links):
        """Merge managed links whose ports belong to the same bond into one."""
        from collections import defaultdict
        groups = defaultdict(list)
        passthrough = []
        for l in links:
            bond = l.get("local_bond") or l.get("remote_bond")
            if l["kind"] == "managed" and bond:
                key = (frozenset((l["source"], l["target"])), bond)
                groups[key].append(l)
            else:
                passthrough.append(l)

        for (pair, bond), members in groups.items():
            if len(members) == 1:
                # lone member still in a bond: label it with the bond name
                m = members[0]
                m["iface"] = m.get("local_bond") or m["iface"]
                m["peer_iface"] = m.get("remote_bond") or m.get("peer_iface")
                passthrough.append(m)
                continue
            rx = sum(m["rx_bps"] for m in members)
            tx = sum(m["tx_bps"] for m in members)
            # bond interface speed = sum of active member link speeds (e.g.
            # 2x10G = 20G). Utilization is measured against the bond speed.
            cap = sum(m["capacity"] for m in members)
            first = members[0]
            bname = first.get("local_bond") or bond
            desc = self._bond_comment.get((first["source"], bname), "")
            passthrough.append({
                "source": first["source"], "target": first["target"],
                "iface": bname,
                "peer_iface": first.get("remote_bond") or "",
                "rx_bps": rx, "tx_bps": tx, "capacity": cap,
                "util": (max(rx, tx) / cap) if cap else 0.0,
                "running": any(m["running"] for m in members),
                "members": len(members), "kind": "managed",
                "desc": desc,
            })
        return passthrough

    def _apply_link_ttl(self, links, nodes, now):
        """Persist links (and their endpoints) for a few cycles so a single
        missed LLDP/MNDP refresh doesn't make nodes flicker apart."""
        ttl = max(20.0, self.interval * 4)
        cache = self.link_cache

        def link_key(l):
            return frozenset((f"{l['source']}|{l.get('iface','')}",
                              f"{l['target']}|{l.get('peer_iface','')}"))

        present = set()
        for l in links:
            k = link_key(l)
            present.add(k)
            cache[k] = {"link": l, "ts": now}

        node_by_id = {n["id"]: n for n in nodes.values()} if isinstance(nodes, dict) \
            else {n["id"]: n for n in nodes}
        out_links = list(links)
        for k, ent in list(cache.items()):
            if now - ent["ts"] > ttl:
                del cache[k]
                continue
            if k in present:
                continue
            # re-add a recently-seen link that vanished this cycle (stale)
            stale = dict(ent["link"])
            stale["stale"] = True
            out_links.append(stale)
            # ensure its endpoints exist so the graph stays connected
            for end in (stale["source"], stale["target"]):
                if end not in node_by_id:
                    nodes[end] = {"id": end, "label": end.split(":")[-1],
                                  "kind": "stub", "online": True}
                    node_by_id[end] = nodes[end]
        return out_links, nodes

    def snapshot(self):
        with self.lock:
            return json.dumps(self.state)


# --------------------------------------------------------------------------- #
# HTTP server
# --------------------------------------------------------------------------- #
def make_handler(poller):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.startswith("/api/state"):
                self._send(200, poller.snapshot(), "application/json")
            elif self.path in ("/", "/index.html"):
                html = (HERE / "index.html").read_text()
                self._send(200, html, "text/html; charset=utf-8")
            else:
                self._send(404, "not found", "text/plain")

    return Handler


def mock_state():
    import math
    import random
    t = time.time()
    routers = ["gateway", "switch-core", "ap-livingroom", "ap-office"]
    models = {"gateway": "CCR2004-1G-12S+2XS", "switch-core": "CRS520-4XS-16XQ",
              "ap-livingroom": "hAP ax3", "ap-office": "hAP ax2"}
    nodes = [{"id": f"r:{n}", "label": n, "kind": "router", "online": True,
              "error": None, "model": models.get(n, "")} for n in routers]
    nodes += [
        {"id": "n:isp", "label": "ISP uplink", "kind": "neighbor", "online": True},
        {"id": "s:nas", "label": "nas", "kind": "stub", "online": True},
        {"id": "s:tv", "label": "living-tv", "kind": "stub", "online": True},
    ]
    def link(a, b, iface, cap, base, swing, members=1):
        u = max(0.0, min(1.0, base + swing * (0.5 + 0.5 * math.sin(t / 4 + hash(iface) % 7))))
        peak = u * cap
        return {"source": a, "target": b, "iface": iface,
                "rx_bps": peak * random.uniform(.5, 1), "tx_bps": peak * random.uniform(.3, 1),
                "capacity": cap, "util": u, "running": True, "members": members,
                "kind": "managed" if b.startswith("r:") else "edge"}
    links = [
        link("r:gateway", "n:isp", "ether1-wan", 1_000_000_000, .55, .35),
        # bonded 2x SFP+ = 20 Gbps trunk
        link("r:gateway", "r:switch-core", "sfp-plus1, sfp-plus2", 20_000_000_000, .2, .25, members=2),
        link("r:switch-core", "r:ap-livingroom", "ether3", 1_000_000_000, .35, .4),
        link("r:switch-core", "r:ap-office", "ether4", 1_000_000_000, .15, .2),
        link("r:switch-core", "s:nas", "ether7", 1_000_000_000, .5, .45),
        link("r:ap-livingroom", "s:tv", "wlan1", 600_000_000, .3, .5),
        # idle-but-connected port: zero traffic, still shown
        link("r:ap-office", "s:desk-pc", "ether5", 1_000_000_000, .0, .0),
    ]
    nodes.append({"id": "s:desk-pc", "label": "ether5", "kind": "stub", "online": True})
    return json.dumps({"nodes": nodes, "links": links,
                       "updated": t, "interval": 2})


class MockPoller:
    interval = 2
    def start(self):
        pass
    def snapshot(self):
        return mock_state()


def load_config(path):
    cfg = yaml.safe_load(Path(path).read_text())
    defaults = cfg.get("defaults", {}) or {}
    routers = []
    for r in cfg.get("routers", []):
        merged = {**defaults, **r}
        routers.append(RouterOS(
            name=merged["name"], host=merged["host"],
            user=merged["user"], password=merged["password"],
            scheme=merged.get("scheme", "https"),
            port=int(merged.get("port", 443)),
            verify_tls=bool(merged.get("verify_tls", False)),
            default_capacity_bps=merged.get("default_capacity_bps", 1_000_000_000),
        ))
    return routers


def dump_routers(routers):
    """Print raw per-router info + resolved links for debugging topology."""
    print(f"== Probing {len(routers)} router(s) ==\n")
    # global MAC index so we can show which ports match
    mac_index = {}        # mac -> (display, node_id, ifname)
    nbr_macs = {}         # (node_id, ifname) -> set(remote macs)
    collected = []
    for r in routers:
        try:
            interfaces, ethernet, rates, bonds, neighbors, identity, model = r.poll()
        except Exception as e:
            print(f"[{r.name}] {r.host}  -> ERROR: {e}\n")
            continue
        node_id = f"r:{r.name}"
        collected.append((r, interfaces, ethernet, rates, bonds, neighbors, identity, model))
        for e in ethernet:
            if isinstance(e, dict) and e.get("mac-address"):
                mac_index[e["mac-address"].lower()] = (identity or r.name, node_id, e.get("name"))
        for nb in neighbors:
            if isinstance(nb, dict):
                rmac = (nb.get("mac-address") or "").lower()
                for part in [p.strip() for p in nb.get("interface", "").split(",") if p.strip()]:
                    if rmac:
                        nbr_macs.setdefault((node_id, part), set()).add(rmac)

    for r, interfaces, ethernet, rates, bonds, neighbors, identity, model in collected:
        node_id = f"r:{r.name}"
        bnames = ", ".join(b.get("name", "") + "=[" + (b.get("slaves") or "") + "]"
                           for b in bonds if isinstance(b, dict))
        print(f"#### {identity}  ({r.host})  model={model or '?'}"
              + (f"  bonds: {bnames}" if bnames else ""))
        itf_by_name = {i.get("name"): i for i in interfaces if isinstance(i, dict)}

        print("  Ethernet ports:")
        print(f"    {'name':<16} {'running':<8} {'rate':<10} {'mac':<18} neighbor")
        for e in ethernet:
            if not isinstance(e, dict):
                continue
            name = e.get("name", "")
            itf = itf_by_name.get(name, {})
            running = "yes" if itf.get("running") == "true" else "no"
            rate = rates.get(name)
            rate_s = (f"{rate/1e9:g}G" if rate else (e.get("speed") or "-"))
            mac = (e.get("mac-address") or "").lower()
            pk = (node_id, name)
            seen = nbr_macs.get(pk, set())
            # mutual managed peer?
            peer_s = "(no neighbor)" if not seen else "-> ? (indirect/unmanaged)"
            for m in seen:
                cand = mac_index.get(m)
                if cand and cand[1] != node_id and mac in nbr_macs.get((cand[1], cand[2]), set()):
                    peer_s = f"-> {cand[0]}/{cand[2]} (mutual)"
                    break
            else:
                # no mutual managed; classify what we did see
                ums = [m for m in seen if m not in mac_index]
                if ums:
                    peer_s = f"-> {ums[0]} (unmanaged)"
                elif seen:
                    peer_s = "-> (flooded managed, no mutual) → stub"
            extra = f"  [{len(seen)} nbrs]" if len(seen) > 1 else ""
            print(f"    {name:<16} {running:<8} {rate_s:<10} {mac:<18} {peer_s}{extra}")
        print()

    # show the links the poller would actually build
    poller = Poller(routers)
    poller._poll_once()
    state = json.loads(poller.snapshot())
    print("== Resolved links ==")
    for l in state["links"]:
        peer = f" ↔ {l['peer_iface']}" if l.get("peer_iface") else ""
        print(f"  [{l['kind']:<7}] {l['source']}:{l['iface']}{peer} -- {l['target']}"
              f"  cap={l['capacity']/1e9:g}G")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(HERE / "routers.yaml"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8088)
    ap.add_argument("--interval", type=int, default=5)
    ap.add_argument("--mock", action="store_true",
                    help="serve simulated data (no routers needed)")
    ap.add_argument("--dump", action="store_true",
                    help="probe routers once, print interfaces/neighbors/links, exit")
    args = ap.parse_args()

    if args.dump:
        routers = load_config(args.config)
        if not routers:
            raise SystemExit("No routers configured in " + args.config)
        dump_routers(routers)
        return

    if args.mock:
        poller = MockPoller()
        httpd = ThreadingHTTPServer((args.host, args.port), make_handler(poller))
        print(f"Weathermap (MOCK) on http://{args.host}:{args.port}")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        return

    routers = load_config(args.config)
    if not routers:
        raise SystemExit("No routers configured in " + args.config)

    poller = Poller(routers, interval=args.interval)
    poller.start()

    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(poller))
    print(f"Weathermap on http://{args.host}:{args.port}  "
          f"({len(routers)} routers, {args.interval}s interval)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
