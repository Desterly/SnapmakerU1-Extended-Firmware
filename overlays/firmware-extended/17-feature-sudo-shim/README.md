# 17-feature-sudo-shim

Ships a minimal, allowlisted `sudo` replacement so Fluidd's host
reboot/shutdown works on this firmware.

Base: stock Snapmaker firmware `2.1.2.159` (`vars.mk`); the Moonraker
in the stock rootfs is Snapmaker's fork, run as user `lava`.

## The bug — fixes [#783](https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware/issues/783)

Fluidd's Host → reboot/shutdown does nothing. `moonraker.log`:

```text
shell_command: Command (sudo systemctl reboot) failed
FileNotFoundError: [Errno 2] No such file or directory: 'sudo'
```

The U1 firmware is Buildroot with BusyBox init: there is no `sudo`
binary and no `systemctl`, and `[machine] provider = none`. Reboot
from Paxx Firmware Config works because it calls `/sbin/reboot`
directly (`02-firmware-config/.../22_actions_system.yaml`).

## Mechanism (verified from the stock code, not assumed)

Stock `home/lava/moonraker/moonraker/components/machine.py`:

- `Machine.exec_sudo_command()` (line ~590) runs `sudo <command>`
  (or `sudo -S <command>` when a sudo password is configured).
- `BaseProvider.reboot()` (line ~1173, the class used for
  `provider = none`) runs `sudo systemctl reboot`.
- `BaseProvider.shutdown()` (line ~1170) runs
  `sudo systemctl poweroff` (or `sudo systemctl halt` when
  `shutdown_action: halt`).
- `BaseProvider.do_service_action()` raises 503, so with
  `provider = none` reboot/shutdown are the ONLY commands Moonraker
  ever routes through sudo. (Upstream Moonraker has a bare
  `reboot`/`poweroff` fallback when `systemctl` is absent; the stock
  fork does not — it hardcodes the `systemctl` form.)
- Moonraker runs as user `lava` (stock `/etc/init.d/S61moonraker`:
  `start-stop-daemon -c lava`), and `/sbin/reboot`, `/sbin/poweroff`,
  `/sbin/halt` are BusyBox applets needing root.

So the fix is a `sudo` binary that (a) exists, (b) translates the
`systemctl` power commands to the BusyBox targets, and (c) runs them
as root. A shell script cannot do (c) — scripts cannot be setuid —
so the shim is a small compiled C binary, installed setuid root at
`/usr/bin/sudo` with group `lava` and mode `4750`.

Setuid alone is not enough for (c). A setuid binary gets an effective
uid of 0 but keeps the caller's real uid, and BusyBox marks `reboot`,
`poweroff` and `halt` as `BB_SUID_DROP` (`init/halt.c`): when the real
uid is not 0, it switches back to the real uid before running them
(`libbb/appletlib.c`, `check_suid`). Executed that way, `reboot` runs
as `lava` and fails with "Operation not permitted". The shim therefore
sets its real, effective and saved uid and gid to 0 and drops
supplementary groups before executing the target. On a U1 the drop is
visible with `su -s /bin/sh lava -c 'busybox id'`, which shows no
`euid=0` even though `/bin/busybox` is setuid root.

## What ships

- `src/sudo-shim.c` — the shim. Only root and uid 1000 (`lava`) may
  call it; exact-argv allowlist only, no shell, no PATH lookup, no
  extra arguments:

  | Invocation | Executes |
  |---|---|
  | `systemctl reboot` | `/sbin/reboot` |
  | `systemctl poweroff` | `/sbin/poweroff` |
  | `systemctl halt` | `/sbin/halt` |
  | `reboot` / `poweroff` / `halt` | the matching `/sbin/…` |
  | `sudo -S <any of the above>` | same (see below) |

  Everything else — `systemctl restart …`, `systemctl --version`,
  `ls /root`, any shell, any flag or extra argument — is refused
  with exit code 1 and a message on stderr. Nothing is ever executed
  except the three fixed power commands. Before executing one, the
  shim becomes real root (and verifies it), clears the environment,
  sets a fixed `PATH`, `umask 022` and working directory `/`. Every
  refusal, failure and executed command is logged to syslog
  (`authpriv`), and errors also go to stderr, so they appear in
  `moonraker.log`.

- `scripts/01-build-sudo-shim.sh` — cross-compiles the shim with
  `aarch64-linux-gnu-gcc` from the dev image (see
  `.github/dev/Dockerfile`; the same toolchain the
  toolhead-simulator overlay already uses), statically linked so it
  has no runtime libc dependency, and installs it as `root:1000`
  (`lava`) with mode `4750`, so the kernel only lets root and the
  `lava` group execute it. The script first checks that the rootfs
  `lava` account and group have id 1000, then verifies the installed
  mode/owner, and aborts the build otherwise.
  `SUDO_SHIM_CC` overrides the compiler for local testing only.

## Design notes

- **Why setuid, and why it is safe here.** The privilege the shim
  grants is exactly one thing: rebooting, halting, or powering off
  the printer — the operations Fluidd's Host menu already offers to
  any authenticated Fluidd user. Only root and the Moonraker service
  account can run it (file mode plus a caller check in the binary),
  and the allowlist limits what they can run; there is no general
  root shell, no command injection surface (fixed argv, `execv` on
  absolute paths, cleared environment), and no configuration to get
  wrong.
- **Why `-S` is accepted and its password ignored.** Moonraker
  passes `sudo -S <command>` only when a sudo password is configured
  (stock has none). The password would protect nothing here — the
  caller check and the allowlist already decide everything — so the
  shim skips the flag and never reads stdin.
- **Deliberately not covered.** `systemctl --version` and
  `ls /root` are used only by Moonraker's `/machine/sudo/info` probe
  and the sudo-password endpoint, never by reboot/shutdown, so the
  shim refuses them. `/machine/sudo/info` therefore keeps reporting
  `sudo_access: false`, exactly as it does today with no sudo binary
  at all — cosmetic, unchanged. Service actions (`systemctl restart
  moonraker` etc.) stay unavailable, as `provider = none` already
  reports them (503); the printer's own service restarts live in
  Firmware Config (`21_actions_services.yaml`, direct
  `/etc/init.d/S6*` calls) and are untouched by this change.
- **No Moonraker patch.** Patching the fork's `machine.py` to drop
  the `sudo` prefix would not help: Moonraker runs as `lava`, and
  BusyBox drops `lava` back to its own uid for the power applets, so
  a root helper is needed either way. The shim is that helper; it
  fixes the missing binary the log complains about and leaves
  Moonraker alone.

## Tests

`test/sudo_shim_test.py` is a stdlib-only harness (see
`test/README.md`). It compiles the real `sudo-shim.c` natively and
replaces the power targets with a recorder that reproduces BusyBox's
`BB_SUID_DROP` handling, then records the ids, environment and
working directory it ended up with. As any user it checks dispatch
(9 allowed invocations, 23 refused ones that must run nothing). As
root it also installs the shim setuid `root:<group>` mode `4750` in a
temporary directory and checks, from separate test accounts, that the
service account reaches the target as real root with a clean
environment, that other users are refused, and that a missing setuid
bit fails visibly. No printer needed, but see `test/README.md` for
the on-printer check.
