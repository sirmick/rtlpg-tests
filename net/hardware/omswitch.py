"""omswitch.py - a real switch with object-model firmware, for the hardware
tests: hwprobe's Switch over POST /cli, the old lines the tests send (igmp
on/off, ...) translated by lib/fwcli.py into the object model's sets and an
apply; regget/regset typed as they are. Board: $MCO_BOARD (fwcli's port map)."""
import os
import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../lib"))
import paths
sys.path.insert(0, os.path.join(paths.OVS, "tools"))
import fwcli  # noqa: E402
from hwprobe import Switch  # noqa: E402


class OmSwitch(Switch):
	def __init__(self, ip, board=None):
		super().__init__(ip)
		self.fw = fwcli.FwCli(self.cli, board=board or os.environ.get("MCO_BOARD"))

	def cli(self, line):
		if not self.cookie:
			self.login()
		r, data = self._post("/cli", line + "\n", "text/plain")
		if r.status == 401:
			self.login()
			r, data = self._post("/cli", line + "\n", "text/plain")
		return data

	def cmd(self, *lines):
		return "".join(self.fw.cmd(l) for l in lines)

	def group_members(self, dip):
		"""As hwprobe's, read until two lookups agree: a lookup is several
		requests, and the firmware's own table writes (a report it handles)
		can land between them."""
		last = object()
		for _ in range(5):
			cur = super().group_members(dip)
			if cur == last:
				return cur
			last = cur
		return last
