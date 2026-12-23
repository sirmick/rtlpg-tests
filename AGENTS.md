# Firmware regression tests

Test observable behaviour of unmodified RTLPlayground images here. Chip
model tests belong in ovs-rtlpg. Keep scenarios shared across firmware
generations. Use [fwcli](lib/fwcli.py) for CLI detection and
[translate](oldnew/translate.py) for legacy and object-model mappings.
Cover translation changes with samples and unit tests.

## Part of the shared development system

This suite, the `RTLPlayground` fork and `ovs-rtlpg` are one project. Read their
`AGENTS.md` files for firmware constraints and model fidelity, and use the
firmware guide's simulator-driven loop. Keep firmware expectations here rather
than creating a second suite in the simulator. Firmware/controller unit tests
and chip-model unit tests retain their own homes.

Record the three Git revisions and local diffs, toolchain, board JSON, build
flags and exact matching application/boot/map artifacts. For a regression,
establish the expected outcome independently and demonstrate baseline failure
and candidate success where possible. Equal old/new outputs are not sufficient
if both violate the requirement; keep explicit expected-behaviour assertions.
Missing images, missing board coverage and skipped checks are not passes.
When a change spans repos, list which combinations ran and link the companion
changes. Do not repair a failing result merely by updating a golden, known
failure or simulator assumption; explain and test the intended contract change.

## From this checkout

```sh
make unit
make -C ../ovs-rtlpg RTLPG="$PWD/../RTLPlayground" build/rtlsim
make -C ../RTLPlayground MACHINE=SWGT024_V2_0_UNMANAGED LAYOUT=compact
make core
```

- Start with `make unit` for the Python harness. It needs no firmware or
  simulator. Reuse matching builds for `core` when available. See
  [paths](lib/paths.py) for `RTLPG`, `RTLSIM_OVS` and `RTLSIM` overrides.
  The simulator checkout also supplies Python helpers and board files.
- `core` picks the newest compact application and boot images independently.
  Pin `FW_IMAGE` and `FW_BOOT_IMAGE` from the same build for repeatable runs.
  Check that `fw/test_holds.py` actually ran. It drops out without a boot
  image. For another machine set `FW_MACHINE` and matching `FW_BOARD`.
- Follow [old vs new](oldnew/README.md) for comparisons. Specify both boot
  images and use `BOARD` there. Review unexpected differences before
  editing goldens or known failures. Report skips and known failures
  separately from passes.

Choose further [tiers](README.md#running) by behaviour. Direct NIC tests
bypass switching. Use `make net` with isolated virtual peers for forwarding
and isolation. It and `make update` require privileges. Keep physical
interfaces and `net/hardware/` out of simulator runs. Power-cut sweeps
check flash contents and recovery logic. Hardware timing remains unverified.
