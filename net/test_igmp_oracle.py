#!/usr/bin/env python3
"""test_igmp_oracle.py - IGMP snooping corner cases, the firmware against Linux.
    net/test_igmp_oracle.py --hw IP S M O R X [-k SCENARIO ...]
    net/test_igmp_oracle.py --self [-k SCENARIO ...]   Linux twice (the harness)
Where test_igmp_gaps.py follows the features RFC 4541 asks for, this one
throws the awkward cases at a real switch (object-model firmware over POST
/cli, omswitch.py) and at a snooping Linux bridge (linux_bridge.py) on veths,
and compares who hears what, step by step, every host.

Hosts: S sends, M is a member, O1 and O2 sit behind a hub on NIC O (two
members on one port), R is the querier (a general query every QI s), X is
a spare host (a second querier, a member). Each scenario starts with snooping
switched off and on, and uses its own groups (a real switch keeps learned
groups across `igmp off`).

A switch that sends no data to router ports (#904; gap G1) differs on R in
nearly every step: R's counts are compared apart, in one line. KNOWN lists
the other steps expected to differ; a known step that matches is an XPASS.
Needs root (re-runs itself with sudo).
"""
import argparse, os, subprocess, sys, threading, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../lib"))
import paths  # noqa: F401
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "hardware"))
sys.path.insert(0, HERE)

QI = 2
VETH = {"S": "ioS", "M": "ioM", "O": "ioO", "R": "ioR", "X": "ioX"}
HUB = ("ioA", "ioB")
KNOWN = {}


def sh(*cmd):
	subprocess.run(cmd, check=True, capture_output=True)


def hub_up(port):
	hub_down()
	sh("ip", "link", "add", "hubIO", "type", "bridge", "stp_state", "0", "mcast_snooping", "0", "forward_delay", "0")
	for h in HUB:
		sh("ip", "link", "add", h, "type", "veth", "peer", "name", h + "-b")
		for n in (h, h + "-b"):
			sh("sysctl", "-q", "-w", f"net.ipv6.conf.{n}.disable_ipv6=1")
			sh("ethtool", "-K", n, "tx", "off")
		sh("ip", "link", "set", h + "-b", "master", "hubIO")
	sh("ip", "link", "set", port, "master", "hubIO")
	for n in ("hubIO", port) + HUB + tuple(h + "-b" for h in HUB):
		sh("ip", "link", "set", n, "up")


def hub_down():
	for n in ("hubIO",) + HUB:
		subprocess.run(["ip", "link", "del", n], capture_output=True)


class Bench:
	"""The hosts on one switch, and the step recorder."""
	def __init__(self, sw, hosts, log, wait_link):
		import mc_oracle as mc
		from scapy.all import conf
		conf.verb = 0
		conf.ifaces.reload()
		self.mc, self.sw, self.log, self.wait_link = mc, sw, log, wait_link
		self.nic = {"S": hosts["S"], "M": hosts["M"], "O1": HUB[0], "O2": HUB[1], "R": hosts["R"], "X": hosts["X"]}
		self.port = dict(hosts)		# role: the NIC on the switch's port
		self.role = {n: r for r, n in self.nic.items()}
		self.host = {r: mc.Host(self.nic[r]) for r in ("M", "O1", "O2", "R", "X")}
		self.res = {}
		self.queriers = {}
		self.down = set()		# NICs with their link down: not listened on

	def stop(self):
		for r in list(self.queriers):
			self.querier(r, False)
		for r, h in self.host.items():
			if self.nic[r] not in self.down:
				h.stop()

	def rec(self, step, h, *groups):
		self.res[step] = {self.role[n]: c for n, c in h.items()}
		for i, g in enumerate(groups):
			self.res[step]["entry" if i == 0 else f"entry{i}"] = self.sw.group_members(g)
		self.log("%-26s %s" % (step, self.res[step]))

	def st(self, step, group, src="S", *entries):
		nics = [n for n in self.nic.values() if n not in self.down]
		self.rec(step, self.mc.stream(nics, self.nic[src], group), *entries)

	def frame(self, role, pkt):
		from scapy.all import sendp
		sendp(pkt, iface=self.nic[role], verbose=0)

	def igmp(self, role, dst, payload):
		from scapy.all import Ether, IP, get_if_hwaddr
		from scapy.layers.inet import IPOption_Router_Alert
		self.frame(role, Ether(src=get_if_hwaddr(self.nic[role]), dst=self.mc.mcmac(dst)) /
			   IP(src="10.99.0.%d" % (10 + list(self.nic).index(role)), dst=dst, ttl=1,
			      options=[IPOption_Router_Alert()]) / payload)

	def v1(self, role, g):
		from scapy.contrib.igmp import IGMP
		self.igmp(role, g, IGMP(type=0x12, gaddr=g))

	def v3(self, role, *records):	# (rtype, group, [sources])
		from scapy.contrib.igmpv3 import IGMPv3, IGMPv3mr, IGMPv3gr
		self.igmp(role, "224.0.0.22", IGMPv3(type=0x22) / IGMPv3mr(records=[
			IGMPv3gr(rtype=t, maddr=g, srcaddrs=list(s)) for t, g, s in records]))

	def querier(self, role, on=True):
		"""role sends a general query every QI s while on."""
		from scapy.all import Ether, IP, get_if_hwaddr, sendp
		from scapy.contrib.igmp import IGMP
		from scapy.layers.inet import IPOption_Router_Alert
		if not on:
			self.queriers.pop(role).set()
			return
		stop = self.queriers[role] = threading.Event()
		nic = self.nic[role]
		q = Ether(src=get_if_hwaddr(nic), dst="01:00:5e:00:00:01") / \
			IP(src="10.99.0.%d" % (200 + list(self.nic).index(role)), dst="224.0.0.1", ttl=1,
			   options=[IPOption_Router_Alert()]) / IGMP(type=0x11, mrcode=10, gaddr="0.0.0.0")

		def run():
			while not stop.is_set():
				sendp(q, iface=nic, verbose=0)
				stop.wait(QI)
		threading.Thread(target=run, daemon=True).start()

	def unicast(self):
		"""S and M swap unicast frames: does M hear S's, flooded or not (the L2 table works)?"""
		from scapy.all import Ether, IP, UDP, get_if_hwaddr, sendp
		s, m = self.nic["S"], self.nic["M"]
		sendp(Ether(src=get_if_hwaddr(m), dst=get_if_hwaddr(s)) / IP(src="10.99.0.3", dst="10.99.0.1") /
		      UDP(sport=5003, dport=5003), iface=m, verbose=0)
		time.sleep(0.3)
		h = self.mc.heard([s, m, self.nic["X"]], s, lambda: sendp(
			Ether(src=get_if_hwaddr(s), dst=get_if_hwaddr(m)) / IP(src="10.99.0.1", dst="10.99.0.3") /
			UDP(sport=5003, dport=5003), iface=s, count=5, inter=0.02, verbose=0),
			lambda p: p.haslayer(UDP) and p[UDP].sport == 5003)
		return {"M": h[m], "X-flooded": h[self.nic["X"]]}

	def gsq(self, g):
		self.mc.gsq(list(self.nic.values()), self.nic["R"], g)
		time.sleep(1.5)

	def link(self, role, up):
		"""role's switch port down or up; a host on that NIC stops listening meanwhile."""
		nic, h = self.port[role], self.host.get(role)
		if not up and h and self.nic[role] == nic:
			h.stop()
			self.down.add(nic)
		sh("ip", "link", "set", nic, "up" if up else "down")
		if not up:
			time.sleep(1)
			return
		self.wait_link(nic)
		if nic in self.down:
			self.down.discard(nic)
			groups, self.host[role] = h.groups, self.mc.Host(nic)
			self.host[role].groups = groups

	def fresh(self):
		"""Snooping off and on, R the querier."""
		self.sw.cmd("igmp off")
		self.sw.cmd("igmp on")
		time.sleep(0.5)
		self.querier("R")
		time.sleep(1.5)

	def done(self, *groups):
		"""Every host leaves what it joined (a real switch keeps groups)."""
		for h in self.host.values():
			for g in list(h.groups):
				h.leave(g)
			h.groups.clear()
		for r in list(self.queriers):
			self.querier(r, False)
		time.sleep(0.5)
		self.sw.cmd("igmp off")


# ---- the scenarios: each takes a Bench, records steps "name.step"

def sc_groups(b):
	"""Two groups on two ports, a third nobody joined; a member as the source."""
	A, B, C = "239.11.0.1", "239.11.0.2", "239.11.0.3"
	b.fresh()
	b.host["M"].join(A)
	b.host["O1"].join(B)
	time.sleep(0.5)
	b.st("groups.a", A, "S", A)
	b.st("groups.b", B, "S", B)
	b.st("groups.c-unjoined", C, "S", C)
	b.st("groups.a-from-o1", A, "O1")
	b.st("groups.b-from-m", B, "M")
	b.done()


def sc_alias(b):
	"""Groups that share a MAC (32 IPs a MAC): a member of one gets none of the others."""
	G, G2, G3 = "239.12.1.1", "239.140.1.1", "238.12.1.1"	# 01:00:5e:0c:01:01 all three
	b.fresh()
	b.host["M"].join(G)
	time.sleep(0.5)
	b.st("alias.joined", G, "S", G)
	b.st("alias.same-mac-239.140", G2, "S", G2)
	b.st("alias.same-mac-238", G3, "S", G3)
	b.host["O1"].join(G2)
	time.sleep(0.5)
	b.st("alias.both-g", G, "S", G, G2)
	b.st("alias.both-g2", G2, "S", G, G2)
	b.host["M"].leave(G)
	b.gsq(G)
	b.st("alias.m-left-g2", G2, "S", G, G2)
	b.done()


def sc_reserved(b):
	"""Reports for link-local groups are ignored (mDNS keeps flooding); SSDP is a group like any."""
	MDNS, SSDP, ALL = "224.0.0.251", "239.255.255.250", "224.0.0.1"
	b.fresh()
	b.host["M"].join(MDNS)
	time.sleep(0.5)
	b.st("reserved.mdns-after-join", MDNS, "S", MDNS)
	b.host["M"].join(ALL)
	time.sleep(0.5)
	b.st("reserved.all-hosts-after-join", ALL, "S")
	b.st("reserved.ssdp-unjoined", SSDP, "S", SSDP)
	b.host["O1"].join(SSDP)
	time.sleep(0.5)
	b.st("reserved.ssdp-joined", SSDP, "S", SSDP)
	b.st("reserved.local-control-224.0.1.1", "224.0.1.1", "S")
	b.done()


def sc_versions(b):
	"""IGMPv1 reports; v3 reports with several records and with sources."""
	A, B, C, D, E = ("239.13.0.%d" % i for i in range(1, 6))
	b.fresh()
	b.v1("M", A)
	time.sleep(0.5)
	b.st("versions.v1-join", A, "S", A)
	b.v3("M", (2, B, []), (2, C, []))		# IS_EX{} twice: two joins in one report
	time.sleep(0.5)
	b.st("versions.v3-two-records-1st", B, "S", B)
	b.st("versions.v3-two-records-2nd", C, "S", C)
	b.v3("O1", (1, D, ["10.0.0.1"]))		# IS_IN{S}: a source-specific join
	time.sleep(0.5)
	b.st("versions.v3-is-in-source", D, "S", D)
	b.v3("O1", (5, E, ["10.0.0.1"]))		# ALLOW{S}
	time.sleep(0.5)
	b.st("versions.v3-allow", E, "S", E)
	b.v3("O1", (6, E, ["10.0.0.1"]))		# BLOCK{S}: still a member of the other sources
	time.sleep(0.5)
	b.st("versions.v3-block", E, "S", E)
	b.v3("M", (3, B, []), (4, C, []))		# TO_IN{} (a leave), TO_EX{} (a join) in one report
	b.gsq(B)
	b.st("versions.v3-to-in-left", B, "S", B)
	b.st("versions.v3-to-ex-kept", C, "S", C)
	b.v3("M", (3, A, []), (3, C, []), (3, D, []), (3, E, []))
	b.v3("O1", (3, D, []), (3, E, []))
	b.done()


def sc_garbage(b):
	"""Reports that must not count: a bad checksum, a report for a non-multicast group,
	a leave from a port that isn't a member, a leave for a group nobody joined."""
	from scapy.contrib.igmp import IGMP
	G, H = "239.14.0.1", "239.14.0.2"
	b.fresh()
	b.igmp("M", "10.1.2.3", IGMP(type=0x16, gaddr="10.1.2.3"))	# not a multicast group (Linux learns it)
	b.igmp("M", G, IGMP(type=0x16, gaddr=G, chksum=0x1234))
	time.sleep(0.5)
	b.st("garbage.bad-checksum", G, "S", G)
	b.igmp("M", "224.0.0.2", IGMP(type=0x17, gaddr=G))
	b.host["M"].join(G)
	time.sleep(0.5)
	b.igmp("O1", "224.0.0.2", IGMP(type=0x17, gaddr=G))	# O1 never joined G
	b.gsq(G)
	b.st("garbage.leave-from-nonmember", G, "S", G)
	b.igmp("O1", "224.0.0.2", IGMP(type=0x17, gaddr=H))
	time.sleep(0.5)
	b.st("garbage.leave-unjoined-group", H, "S", H)
	b.igmp("M", G, IGMP(type=0x16, gaddr=G) / (b"\0" * 8))	# trailing bytes: still a report
	b.host["M"].leave(G)
	b.gsq(G)
	b.done()


def sc_router(b):
	"""The querier's port as a member; a second querier on X."""
	G, H = "239.15.0.1", "239.15.0.2"
	b.fresh()
	b.host["R"].join(G)
	time.sleep(0.5)
	b.st("router.r-member", G, "S", G)
	b.host["R"].leave(G)
	time.sleep(0.5)
	b.st("router.r-left-before-gsq", G, "S", G)
	b.querier("X")
	time.sleep(QI + 1)
	b.st("router.two-queriers-unreg", H, "S", H)
	b.host["M"].join(G)
	time.sleep(0.5)
	b.st("router.two-queriers-reg", G, "S", G)
	b.done()


def sc_link(b):
	"""A member's link goes down and up: its membership goes with it."""
	G = "239.16.0.1"
	b.fresh()
	b.host["M"].join(G)
	time.sleep(0.5)
	b.st("link.member", G, "S", G)
	b.host["M"].vanish()			# a different host plugs in later
	b.link("M", False)
	b.st("link.member-down", G, "S", G)
	b.link("M", True)
	b.st("link.member-back-silent", G, "S", G)
	b.host["O1"].join(G)
	time.sleep(0.5)
	b.link("O", False)
	b.link("O", True)
	b.st("link.hub-flapped", G, "S", G)	# O1 answers the next query
	time.sleep(QI + 1.5)
	b.st("link.hub-after-query", G, "S", G)
	b.done()


def sc_capacity(b, n=48):
	"""n groups on one port: each must reach its member, none leak elsewhere."""
	gs = ["239.17.%d.%d" % (i // 200, 1 + i % 200) for i in range(n)]
	b.fresh()
	for g in gs:
		b.host["M"].join(g)
		time.sleep(0.05)
	time.sleep(1)
	got = {r: 0 for r in b.nic if r != "S"}
	ents = 0
	per = {}
	for g in gs:
		h = b.mc.stream(list(b.nic.values()), b.nic["S"], g, n=4)
		e = b.sw.group_members(g)
		ents += e is not None
		per[g] = (h[b.nic["M"]], e)
		for nic, c in h.items():
			got[b.role[nic]] += c == 4
	b.res["capacity.groups-delivered"] = dict(got, entries=ents)
	b.log("%-26s %s" % ("capacity.groups-delivered", b.res["capacity.groups-delivered"]))
	b.log("  per group (M heard of 4, entry): " + " ".join("%s=%s" % (g.split(".", 2)[2], v) for g, v in per.items()))
	b.st("capacity.unjoined", "239.17.9.9", "S")
	for g in gs:
		b.host["M"].leave(g)
		time.sleep(0.03)
	time.sleep(1)
	b.st("capacity.after-leaves-first", gs[0], "S", gs[0])
	b.done()


def sc_stale(b):
	"""Snooping off and on again: what was learned before is forgotten."""
	G = "239.18.0.1"
	b.fresh()
	b.host["M"].join(G)
	time.sleep(0.5)
	b.host["M"].vanish()
	b.querier("R", False)
	b.sw.cmd("igmp off")
	b.st("stale.off", G, "S", G)
	b.sw.cmd("igmp on")
	time.sleep(0.5)
	b.querier("R")
	time.sleep(1.5)
	b.st("stale.on-again", G, "S", G)
	b.done()


def scale(b, n):
	"""n groups joined on M (and one on O1 per 16): one burst, a frame a group, checks
	that each reaches exactly its members; then that unicast still works (L3MC
	entries share the L2 table with the MACs)."""
	from scapy.all import AsyncSniffer, Ether, IP, UDP, get_if_hwaddr, sendp
	gs = ["239.%d.%d.%d" % (20 + i // 65536, (i // 256) % 256, i % 256) for i in range(1, n + 1)]
	b.fresh()
	b.querier("R", False)			# M would answer each query with n reports
	for i, g in enumerate(gs):
		b.host["O1" if i % 16 == 15 else "M"].join(g)
		time.sleep(0.004)
	time.sleep(2)
	want = {r: {g for i, g in enumerate(gs) if (i % 16 == 15) == (r in ("O1", "O2"))} for r in ("M", "O1", "O2")}
	src = b.nic["S"]
	pkts = [Ether(src=get_if_hwaddr(src), dst=b.mc.mcmac(g)) / IP(src="10.99.0.1", dst=g, ttl=4) /
		UDP(sport=5002, dport=5002) for g in gs]
	heard = {}
	for _ in range(2):			# the second pass: anything the first lost to a full queue
		sn = {r: AsyncSniffer(iface=b.nic[r], store=True, lfilter=lambda p: p.haslayer(UDP) and p[UDP].sport == 5002)
		      for r in ("M", "O1", "O2", "X")}
		for x in sn.values():
			x.start()
		time.sleep(0.5)
		sendp(pkts, iface=src, inter=0.001, verbose=0)
		time.sleep(1.5)
		for r, x in sn.items():
			heard.setdefault(r, set()).update(p[IP].dst for p in x.stop())
	res = {}
	for r in ("M", "O1", "O2"):
		res[r + "-missing"] = len(want[r] - heard[r])
		res[r + "-extra"] = len(heard[r] - want[r])
	res["X-extra"] = len(heard["X"])
	b.res[f"scale{n}.delivery"] = res
	b.log("%-26s %s" % (f"scale{n}.delivery", res))
	miss = sorted(want["M"] - heard["M"])[:12]
	if miss:
		b.log("  M missed e.g. " + " ".join(miss))
	b.st(f"scale{n}.unregistered", "239.250.0.1", "S")
	ok = b.unicast()
	b.res[f"scale{n}.unicast"] = {"ok": ok}
	b.log("%-26s %s" % (f"scale{n}.unicast", ok))
	for h in b.host.values():
		for g in list(h.groups):
			h.leave(g)
			time.sleep(0.004)
	time.sleep(2)
	b.st(f"scale{n}.after-leaves", gs[0], "S", gs[0])
	b.done()


def sc_scale256(b):
	scale(b, 256)


def sc_scale1024(b):
	scale(b, 1024)


def sc_scale4000(b):
	"""Past what the 4096-entry L2 table holds in some buckets: a join must not evict a MAC.
	Linux turns snooping off past its hash limit and floods: no oracle here, not in the
	default set. The 8x (#904) delivered all 4000 exactly, unicast intact, 2026-12-08."""
	scale(b, 4000)


SCENARIOS = {f.__name__[3:]: f for f in (sc_groups, sc_alias, sc_reserved, sc_versions, sc_garbage,
					 sc_router, sc_link, sc_capacity, sc_stale, sc_scale256, sc_scale1024)}


def run(sw, hosts, log, wait_link, names):
	b = Bench(sw, hosts, log, wait_link)
	try:
		for n in names:
			log(f"-- {n}")
			SCENARIOS[n](b)
	finally:
		b.stop()
	return b.res


def linux(log, names):
	from linux_bridge import LinuxBridge
	br = LinuxBridge(list(VETH.values()), ns="refio", mcast_last_member_interval=100, mcast_last_member_count=2,
			 mcast_hash_max=8192)
	br.cmd("igmp off")
	try:
		hub_up(VETH["O"])
		return run(br, VETH, log, lambda n: time.sleep(0.5), names)
	finally:
		hub_down()
		br.stop()


def carrier(nic, timeout=20):
	end = time.time() + timeout
	while time.time() < end:
		try:
			if open(f"/sys/class/net/{nic}/carrier").read().strip() == "1":
				time.sleep(1.5)		# the switch's side settles
				return
		except OSError:
			pass
		time.sleep(0.2)
	raise RuntimeError(f"{nic}: no link")


def hardware(a, log, names):
	from omswitch import OmSwitch
	hosts = dict(zip("SMORX", a.hw[1:]))
	sw = OmSwitch(a.hw[0])
	log("version: " + sw.cli("get state.sys.version").split()[1])
	for n in hosts.values():
		sh("sysctl", "-q", "-w", f"net.ipv6.conf.{n}.disable_ipv6=1")
		sh("ip", "link", "set", n, "up")
	try:
		hub_up(hosts["O"])
		return run(sw, hosts, log, carrier, names)
	finally:
		hub_down()


def compare(ref, res, known):
	fails, rdiff = 0, []
	for step in ref:
		want = {k: v for k, v in ref[step].items() if k != "R"}
		got = {k: v for k, v in res.get(step, {}).items() if k != "R"}
		if ref[step].get("R") != res.get(step, {}).get("R"):
			rdiff.append(f"{step} {res.get(step, {}).get('R')}/{ref[step].get('R')}")
		if want == got:
			print(("XPASS " if step in known else "PASS  ") + f"{step}: {got}")
		elif step in known:
			print(f"KNOWN {step}: {got}, linux {want} ({known[step]})")
		else:
			fails += 1
			print(f"FAIL  {step}: {got}, linux {want}")
	if rdiff:
		print(f"R     the router port differs in {len(rdiff)} steps (got/linux): " + ", ".join(rdiff))
	return fails


def main():
	ap = argparse.ArgumentParser()
	ap.add_argument("--hw", nargs=6, metavar=("IP", "S", "M", "O", "R", "X"))
	ap.add_argument("--self", action="store_true")
	ap.add_argument("-k", nargs="+", choices=list(SCENARIOS), default=list(SCENARIOS))
	ap.add_argument("-v", action="store_true")
	a = ap.parse_args()
	if not a.hw and not a.self:
		ap.error("--hw or --self")
	if os.geteuid():
		return subprocess.run(["sudo", "-n", "--preserve-env=RTLSIM_OVS,MCO_BOARD", sys.executable, *sys.argv]).returncode
	os.environ["PATH"] += ":/usr/sbin:/sbin"
	log = (lambda s: print("  " + s, flush=True)) if a.v else (lambda s: None)
	ref = linux(log, a.k)
	res = linux(log, a.k) if a.self else hardware(a, log, a.k)
	fails = compare(ref, res, {} if a.self else KNOWN)
	print(f"test_igmp_oracle: {'ALL PASS' if not fails else f'{fails} FAILED'}")
	return 1 if fails else 0


if __name__ == "__main__":
	sys.exit(main())
