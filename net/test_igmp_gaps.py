#!/usr/bin/env python3
"""test_igmp_gaps.py - the firmware's IGMP snooping against Linux's, gap by gap.
    net/test_igmp_gaps.py IMAGE [--board boards/X.json] [--rtlsim build/rtlsim]
    net/test_igmp_gaps.py --self          the scenario on Linux twice (the harness)
    net/test_igmp_gaps.py --hw IP S M O R  on a real switch with object-model
                                          firmware (POST /cli), hosts on NICs
                                          cabled to four of its ports
One scenario runs on a snooping Linux bridge (linux_bridge.py, RFC 4541's
reference behaviour), then on the firmware in rtlsim, on the same veth hosts,
and every step is compared. Each step belongs to one gap and compares only
what that gap decides, so one missing feature fails its own steps and no
others:

  G1  router ports get multicast data: every stream, registered or not
  G2  a leave waits for the querier's group-specific query (and the
      v3 leave, TO_IN{}); a port with two members keeps the stream
  G3  memberships age out unless reports refresh them
  G4  a router port ages out when its queries stop
  P   policy: who hears a leave (Linux floods 224.0.0.2; #904 sends it
      towards the querier). The firmware is asked for `igmp leave flood`.

Hosts: S (sender) on front 1, M on front 2, O1 and O2 on front 3 through a
hub (a Linux bridge without snooping: one port, two members), R (router,
IGMP querier) on front 4. With --hw they are the NICs S M O R instead (O1
and O2 through a hub on NIC O); Linux runs on veths as ever. A real switch
keeps learned groups across `igmp off`: start it with an empty table (a
power cycle). Timers are shortened on both sides: membership
AGE s, router port RAGE s; the firmware gets `igmp age`, `igmp router-age`
(ignored by one without them, whose steps then differ: known).

KNOWN lists the steps expected to differ from Linux today. A known step that
matches is reported as XPASS (a gap closed: take it off the list); any other
difference is a FAIL. Needs root (re-runs itself with sudo); skipped without.
"""
import argparse, os, subprocess, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../lib"))
import paths
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "hardware"))
sys.path.insert(0, HERE)

AGE, RAGE = 6, 8			# membership, router port: seconds
QI = 2				# the querier's general query interval
NICS = {"1": "igS", "2": "igM", "3": "igO", "4": "igR"}	# front port: the switch side's veth
VETH = dict(zip("SMOR", NICS.values()))	# role: NIC (O: the hub's switch side)
HUB = ("igA", "igB")			# O1, O2 behind O

# step: the gap it belongs to and the keys it compares
STEPS = {
	"g1-unreg":        ("G1", "M O1 R"),
	"g1-link-local":   ("G1", "M O1 R"),
	"g1-reg":          ("G1", "M O1 R"),
	"p-leave":         ("P", "S O1 R"),
	"g2-leave":        ("G2", "M entry"),
	"g2-gsq-stream":   ("G2", "M O1 entry"),
	"g2-shared":       ("G2", "O1 O2"),
	"g2-shared-gsq":   ("G2", "O1 O2"),
	"g2-v3-join":      ("G2", "M entry"),
	"g2-v3-leave":     ("G2", "M entry"),
	"g2-v3-gsq":       ("G2", "M entry"),
	"g3-refreshed":    ("G3", "M entry"),
	"g3-vanished":     ("G3", "M entry"),
	"g4-router-gone":  ("G4", "M O1"),
}
# what upstream 289340a (#904) does otherwise, 2026-11-25
KNOWN = {
	"g1-unreg":       "the router port gets no unregistered stream",
	"g1-reg":         "nor a registered one",
	"p-leave":        "#904 sends a leave towards the querier only",
	"g2-leave":       "a leave drops the port at once",
	"g2-shared":      "so the port's other member loses the stream",
	"g2-v3-leave":    "a v3 leave too",
	"g3-vanished":    "memberships never age",
	"g4-router-gone": "router ports never age: unregistered streams stay dropped",
}


def sh(*cmd):
	subprocess.run(cmd, check=True, capture_output=True)


def hub_up(port):
	"""O1 and O2 behind port: port, igA-b and igB-b in a plain bridge."""
	hub_down()
	sh("ip", "link", "add", "hubO", "type", "bridge", "stp_state", "0", "mcast_snooping", "0", "forward_delay", "0")
	for h in HUB:
		sh("ip", "link", "add", h, "type", "veth", "peer", "name", h + "-b")
		for n in (h, h + "-b"):
			sh("sysctl", "-q", "-w", f"net.ipv6.conf.{n}.disable_ipv6=1")
			sh("ethtool", "-K", n, "tx", "off")
		sh("ip", "link", "set", h + "-b", "master", "hubO")
	sh("ip", "link", "set", port, "master", "hubO")
	for n in ("hubO", port) + HUB + tuple(h + "-b" for h in HUB):
		sh("ip", "link", "set", n, "up")


def hub_down():
	for n in ("hubO",) + HUB:
		subprocess.run(["ip", "link", "del", n], capture_output=True)


def scenario(sw, log, hosts=VETH):
	"""The steps on any switch (LinuxBridge, the firmware's console, a real
	one) with hosts {role: NIC}: {step: {role: frames heard, "entry":
	members of the group}}."""
	import mc_oracle as mc
	from scapy.all import Ether, IP, conf, get_if_hwaddr, sendp
	from scapy.contrib.igmpv3 import IGMPv3, IGMPv3mr, IGMPv3gr
	from scapy.layers.inet import IPOption_Router_Alert
	conf.verb = 0
	conf.ifaces.reload()
	S, M, R = hosts["S"], hosts["M"], hosts["R"]
	O1, O2 = HUB
	nics = [S, M, O1, O2, R]
	ROLE = dict(zip(nics, ("S", "M", "O1", "O2", "R")))
	G, H, LL = mc.G, mc.H, mc.LL
	res = {}

	def rec(step, h, ig=False):
		res[step] = {ROLE[n]: c for n, c in h.items()}
		if ig:
			res[step]["entry"] = sw.group_members(G)
		log("%-15s %s" % (step, res[step]))

	def st(step, group=G, ig=False):
		rec(step, mc.stream(nics, S, group), ig)

	def act(nic, fn):	# who heard the leave fn sends from nic (not a report answering a query meanwhile)
		return mc.heard(nics, nic, fn, lambda p: p.haslayer("IGMP") and p["IGMP"].type == 0x17)

	def v3(nic, rtype):	# a v3 report of one record for G: 2 IS_EX{} (a join), 3 TO_IN{} (a leave)
		sendp(Ether(src=get_if_hwaddr(nic), dst=mc.mcmac("224.0.0.22")) /
		      IP(src="10.99.0.2", dst="224.0.0.22", ttl=1, tos=0xc0, options=[IPOption_Router_Alert()]) /
		      IGMPv3(type=0x22) / IGMPv3mr(records=[IGMPv3gr(rtype=rtype, maddr=G)]), iface=nic, verbose=0)

	import threading
	querying = threading.Event()

	def querier():		# R: a general query every QI s while querying is set
		from scapy.contrib.igmp import IGMP
		q = Ether(src=get_if_hwaddr(R), dst="01:00:5e:00:00:01") / \
			IP(src="10.99.0.254", dst="224.0.0.1", ttl=1, options=[IPOption_Router_Alert()]) / \
			IGMP(type=0x11, mrcode=10, gaddr="0.0.0.0")
		while querying.is_set():
			sendp(q, iface=R, verbose=0)
			querying.wait(0)
			time.sleep(QI)

	hm, h1, h2 = mc.Host(M), mc.Host(O1), mc.Host(O2)
	try:
		sw.cmd("igmp off")
		for c in (f"igmp age {AGE}", f"igmp router-age {RAGE}", "igmp leave flood"):
			sw.optional(c)
		sw.cmd("igmp on")
		time.sleep(0.5)
		querying.set()		# R is the querier, from now until G4: its port a router port
		threading.Thread(target=querier, daemon=True).start()
		time.sleep(1.5)

		# G1: router ports get every stream
		st("g1-unreg", H)
		st("g1-link-local", LL)
		hm.join(G)
		time.sleep(0.5)
		st("g1-reg", G, True)

		# P, G2: a leave; the querier's follow-up; a port of two members
		rec("p-leave", act(M, lambda: hm.leave(G)))
		st("g2-leave", G, True)			# before any query: still a member
		h1.join(G)
		h2.join(G)
		time.sleep(0.5)
		mc.gsq(nics, R, G)			# M is silent, O1 and O2 answer
		time.sleep(1.5)
		st("g2-gsq-stream", G, True)		# M gone, front 3 kept
		h1.leave(G)
		time.sleep(0.5)
		st("g2-shared", G)			# O2 is still on front 3
		mc.gsq(nics, R, G)			# O2 answers
		time.sleep(1.5)
		st("g2-shared-gsq", G)
		h2.leave(G)
		mc.gsq(nics, R, G)
		time.sleep(1.5)

		# G2, IGMPv3: a join and a TO_IN{} leave
		v3(M, 2)
		time.sleep(0.5)
		st("g2-v3-join", G, True)
		v3(M, 3)
		time.sleep(0.5)
		st("g2-v3-leave", G, True)		# before the query: still a member
		mc.gsq(nics, R, G)
		time.sleep(1.5)
		st("g2-v3-gsq", G, True)

		# G3: a refreshed member stays, a vanished one ages out
		hm.join(G)
		time.sleep(2 * AGE)			# M answers every query: past two intervals
		st("g3-refreshed", G, True)
		hm.vanish()
		time.sleep(AGE + 2)			# nobody answers
		st("g3-vanished", G, True)

		# G4: the querier stops; past the router port's age, nobody is a
		# querier: Linux floods unregistered streams again
		querying.clear()
		time.sleep(RAGE + 2)
		st("g4-router-gone", H)
		sw.cmd("igmp off")
	finally:
		querying.clear()
		for h in (hm, h1, h2):
			h.stop()
	return res


def compare(ref, res, known):
	"""Print a line a step; the number of FAILs (unexpected differences)."""
	fails = 0
	for step, (gap, keys) in STEPS.items():
		want = {k: ref.get(step, {}).get(k) for k in keys.split()}
		got = {k: res.get(step, {}).get(k) for k in keys.split()}
		same = want == got
		if same and step in known:
			print(f"XPASS {gap} {step}: {got} (a gap closed: take it off KNOWN)")
		elif same:
			print(f"PASS  {gap} {step}: {got}")
		elif step in known:
			print(f"KNOWN {gap} {step}: {got}, linux {want} ({known[step]})")
		else:
			fails += 1
			print(f"FAIL  {gap} {step}: {got}, linux {want}")
	return fails


def linux(log):
	from linux_bridge import LinuxBridge
	br = LinuxBridge(list(NICS.values()), mcast_membership_interval=AGE * 100,
			 mcast_querier_interval=RAGE * 100, mcast_last_member_interval=100,
			 mcast_last_member_count=2)
	br.optional = lambda c: None	# its timers are the bridge's options
	try:
		hub_up(VETH["O"])
		return scenario(br, log)
	finally:
		hub_down()
		br.stop()


def firmware(a, log):
	from console import PROMPT
	from rtlswitch import Lab
	from test_igmp import ConsoleSwitch
	for n in NICS.values():
		subprocess.run(["ip", "link", "del", n], capture_output=True)
		sh("ip", "link", "add", n, "type", "veth", "peer", "name", n + "-p")
		sh("sysctl", "-q", "-w", f"net.ipv6.conf.{n}.disable_ipv6=1")
		sh("ethtool", "-K", n, "tx", "off")
		sh("ip", "link", "set", n, "up")
	lab = Lab(a.image, board=a.board, name=f"g{os.getpid() % 100000}", ports={f: n + "-p" for f, n in NICS.items()},
		  rtlsim=a.rtlsim, console=True, stderr=open(os.devnull, "w"))
	try:
		hub_up(VETH["O"])
		lab.start(attach=False)
		if not lab.console.expect(PROMPT, 30):
			raise SystemExit("FAIL  boots to the prompt")
		lab.attach()
		time.sleep(2)
		sw = ConsoleSwitch(lab.console)
		def optional(c):	# a firmware without the command: an error line (or no translation)
			try:
				sw.cmd(c)
			except Exception as e:
				log(f"{c}: {e!r}")
		sw.optional = optional
		return scenario(sw, log)
	finally:
		lab.stop()
		hub_down()
		for n in NICS.values():
			subprocess.run(["ip", "link", "del", n], capture_output=True)


def hardware(a, log):
	"""The scenario on a real switch, hosts on the NICs a.hw[1:]."""
	from omswitch import OmSwitch
	hosts = dict(zip("SMOR", a.hw[1:]))
	sw = OmSwitch(a.hw[0])
	log("version: " + sw.cli("get state.sys.version").split()[1])
	def optional(c):	# a firmware without the command: an error, or no translation
		try:
			log(f"{c}: {sw.cmd(c).strip()!r}")
		except Exception as e:
			log(f"{c}: {e!r}")
	sw.optional = optional
	for n in hosts.values():
		sh("sysctl", "-q", "-w", f"net.ipv6.conf.{n}.disable_ipv6=1")
		sh("ip", "link", "set", n, "up")
	try:
		hub_up(hosts["O"])
		return scenario(sw, log, hosts)
	finally:
		hub_down()


def main():
	ap = argparse.ArgumentParser()
	ap.add_argument("image", nargs="?")
	ap.add_argument("--board", default=os.path.join(paths.OVS, "boards/swgt024_v2_0_unmanaged.json"))
	ap.add_argument("--rtlsim", default=paths.RTLSIM)
	ap.add_argument("--self", action="store_true", help="Linux against Linux: the harness is deterministic")
	ap.add_argument("--hw", nargs=5, metavar=("IP", "S", "M", "O", "R"), help="a real switch and its hosts' NICs")
	ap.add_argument("-v", action="store_true", help="each side's steps as they run")
	a = ap.parse_args()
	if not a.image and not a.self and not a.hw:
		ap.error("an IMAGE, --self or --hw")
	if os.geteuid():
		if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode:
			print("igmp gaps: no passwordless sudo, skipped")
			return 0
		return subprocess.run(["sudo", "-n", "--preserve-env=RTLSIM_OVS,RTLSIM,RTLPG,RTLSIM_IMAGES,MCO_BOARD",
		                       sys.executable, *sys.argv]).returncode
	os.environ["PATH"] += ":/usr/sbin:/sbin"
	log = (lambda s: print("  " + s)) if a.v else (lambda s: None)
	ref = linux(log)
	res = linux(log) if a.self else hardware(a, log) if a.hw else firmware(a, log)
	fails = compare(ref, res, {} if a.self else KNOWN)
	print(f"test_igmp_gaps: {'ALL PASS' if not fails else f'{fails} FAILED'}")
	return 1 if fails else 0


if __name__ == "__main__":
	sys.exit(main())
