#!/usr/bin/env python3
"""test_loop_neighbour.py - loop detection on two switches, one cable between them.

    net/test_loop_neighbour.py IMAGE [--rtlsim build/rtlsim]

One cable is no loop: each switch hears the other's probes, not its own.
Switches a and b (tools/rtlswitch.py Net), a cable between their front ports
4, host h1 on a.1 and h2 on b.1. With "loop on" on both, checks:
- neither firmware reports a loop;
- the cable's port still forwards on both (MSTP_STATES);
- h1 still reaches h2.
Skipped on an image without the "loop" command, and without sudo.
"""
import argparse, os, re, subprocess, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../lib"))
import paths
sys.path.insert(0, os.path.join(paths.OVS, "tools"))
from rtlswitch import Net
import fwcli
from console import PROMPT

failures = 0
IP = {"a": "192.168.2.2", "b": "192.168.2.3", "h1": "192.168.2.11", "h2": "192.168.2.12"}
CABLE_PHYS = 7		# front port 4 on the SWTG024AS
WATCH = 10		# s: the firmware reports a loop within a few


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def reg(fw, addr):
    m = re.search(r"VAL: 0x([0-9a-f]+)", fw.cmd(f"regget {addr}"))
    return int(m.group(1), 16) if m else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--rtlsim", default=paths.RTLSIM)
    a = ap.parse_args()
    if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode:
        print("loop_neighbour: no passwordless sudo, skipped")
        return 0
    topo = {"switches": {"a": {}, "b": {}},
            "links": [["a.4", "b.4"]],
            "hosts": {"h1": {"port": "a.1", "ip": IP["h1"] + "/24"}, "h2": {"port": "b.1", "ip": IP["h2"] + "/24"}}}
    net = Net(a.image, topo, a.rtlsim, prefix=f"n{os.getpid() % 10000}", stderr=open(os.devnull, "w"))
    fw = {}

    def addresses(net):
        for sw in "ab":
            fw[sw] = fwcli.FwCli(fwcli.console_sender(net.labs[sw].console))
            fw[sw].config(f"ip {IP[sw]}")

    def ping():
        return net.sh("h1", "ping", "-c", "3", "-i", "0.2", "-W", "1", IP["h2"]).returncode == 0

    try:
        net.start(ready=PROMPT, after_boot=addresses)
        time.sleep(1)
        check(ping(), "h1 on a reaches h2 on b across the cable")
        for sw in "ab":
            fw[sw].config("loop on")
        if not all(reg(fw[sw], "106c") & 1 for sw in "ab"):	# RLDP's enable bit
            print("loop_neighbour: the image has no loop detection, skipped")
            return 0
        said, end = {sw: [] for sw in "ab"}, time.time() + WATCH
        while time.time() < end and not any(said.values()):
            for sw in "ab":
                net.labs[sw].console.expect(b"\n", 0.5)
                said[sw] = re.findall(r"Loop: port .*", net.labs[sw].console.log.decode(errors="replace"))
        check(not any(said.values()), f"loop detection on: no loop reported in {WATCH} s (a: {said['a'][:1]}, b: {said['b'][:1]})")
        states = {sw: reg(fw[sw], "5310") >> (2 * CABLE_PHYS) & 3 for sw in "ab"}
        check(states == {"a": 3, "b": 3}, f"MSTP_STATES: the cable's port forwards on both ({states})")
        check(ping(), "h1 still reaches h2")
    finally:
        net.stop()
    print("test_loop_neighbour: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
