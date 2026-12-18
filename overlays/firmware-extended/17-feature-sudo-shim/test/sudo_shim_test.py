#!/usr/bin/env python3
"""Behavioural harness for the sudo shim (issue #783).

Loads the real `sudo-shim.c` from the overlay, compiles it natively, and
drives it through the invocations that matter — no printer needed.

The power targets are replaced by a recorder (compile-time overrides
SUDO_SHIM_REBOOT / SUDO_SHIM_POWEROFF / SUDO_SHIM_HALT), so no case can
reboot the machine running the harness. The recorder reproduces BusyBox's
privilege handling for reboot/poweroff/halt: those applets are BB_SUID_DROP
(busybox init/halt.c), so BusyBox switches to the real uid and gid before
running them whenever the real uid is not 0 (libbb/appletlib.c,
check_suid). It then records the ids it ended up with, its arguments, PATH,
working directory, and whether a test variable from the caller survived.

Dispatch cases (run as any user):
  Positive: the exact commands Moonraker's stock fork issues (`machine.py`,
  BaseProvider, provider = none — `exec_sudo_command` runs
  `sudo <command>`), the bare forms, and the `sudo -S …` form.
  Negative: everything else must exit non-zero and run NOTHING.
  When not run as root, the positive cases cannot become root, so they
  must fail visibly instead, still without running anything.

Privilege cases (need root, to create a setuid binary and switch users;
skipped otherwise). The shim is installed in a temporary directory as
root:<test group>, mode 4750, like the build script does:
  - the service account must reach the target as real AND effective root,
    with a clean environment (the PR #966 shim fails this: BusyBox drops
    it back to the caller)
  - another user in the group is refused by the shim, nothing runs
  - a user outside the group cannot execute it at all
  - without the setuid bit the shim fails visibly, nothing runs

Usage:
  python3 sudo_shim_test.py [--cc CC]
  sudo python3 sudo_shim_test.py [--cc CC]   # includes privilege cases
  Exit code 0 means every case behaved as expected.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "src", "sudo-shim.c")

SAFE_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"

# Accounts used for the privilege cases. They need no passwd entries.
SERVICE_UID = 64101
OTHER_UID = 64102
OUTSIDER_UID = 64103
GROUP_GID = 64101

# (argv after "sudo", expected target name)
POSITIVE_CASES = [
    (["systemctl", "reboot"], "reboot"),
    (["systemctl", "poweroff"], "poweroff"),
    (["systemctl", "halt"], "halt"),
    (["reboot"], "reboot"),
    (["poweroff"], "poweroff"),
    (["halt"], "halt"),
    (["-S", "systemctl", "reboot"], "reboot"),
    (["-S", "systemctl", "poweroff"], "poweroff"),
    (["-S", "reboot"], "reboot"),
]

NEGATIVE_CASES = [
    [],
    ["systemctl"],
    ["systemctl", "restart", "moonraker"],
    ["systemctl", "restart", "klipper"],
    ["systemctl", "status", "moonraker"],
    ["systemctl", "show", "moonraker"],
    ["systemctl", "--version"],
    ["systemctl", "daemon-reload"],
    ["ls", "/root"],
    ["sh"],
    ["bash"],
    ["systemctl", "reboot", "--force"],
    ["systemctl", "reboot", "extra"],
    ["systemctl", "poweroff", "extra"],
    ["reboot", "-f"],
    ["reboot", "extra"],
    ["-S", "sh"],
    ["-S"],
    ["-S", "systemctl", "restart", "moonraker"],
    ["SYSTEMCTL", "reboot"],
    ["--help"],
    ["-n", "systemctl", "reboot"],
    ["systemctl", "reboot", "--", "x"],
]

RECORDER_C = r"""
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

int main(int argc, char *argv[])
{
    /* BusyBox check_suid() for BB_SUID_DROP applets */
    if (getuid() != 0) {
        if (setgid(getgid()) != 0 || setuid(getuid()) != 0)
            return 99;
    }

    FILE *log = fopen(LOG_PATH, "a");
    if (log == NULL)
        return 98;
    char cwd[256];
    const char *path = getenv("PATH");
    const char *leak = getenv("SHIM_TEST_LEAK");
    fprintf(log, "%s argc=%d ruid=%u euid=%u rgid=%u egid=%u path=%s cwd=%s leak=%s\n",
            argv[0], argc, (unsigned)getuid(), (unsigned)geteuid(),
            (unsigned)getgid(), (unsigned)getegid(), path ? path : "-",
            getcwd(cwd, sizeof(cwd)) ? cwd : "-", leak ? leak : "-");
    fclose(log);
    return 0;
}
"""


class Harness:
    def __init__(self, tmpdir, cc):
        self.tmpdir = tmpdir
        self.cc = cc
        self.log = os.path.join(tmpdir, "recorder.log")
        self.passed = 0
        self.failed = 0
        recorder_src = os.path.join(tmpdir, "recorder.c")
        with open(recorder_src, "w") as f:
            f.write(RECORDER_C)
        self.targets = {}
        for name in ("reboot", "poweroff", "halt"):
            path = os.path.join(tmpdir, "fake-" + name)
            self.compile(recorder_src, path, ['-DLOG_PATH="%s"' % self.log])
            self.targets[name] = path

    def compile(self, src, out, defines):
        cmd = [self.cc, "-O2", "-Wall", "-Wextra", "-Werror", *defines,
               "-o", out, src]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            print("COMPILE FAILED:\n" + proc.stderr)
            sys.exit(2)

    def build_shim(self, out, service_uid):
        self.compile(SRC, out, [
            '-DSUDO_SHIM_REBOOT="%s"' % self.targets["reboot"],
            '-DSUDO_SHIM_POWEROFF="%s"' % self.targets["poweroff"],
            '-DSUDO_SHIM_HALT="%s"' % self.targets["halt"],
            "-DSUDO_SHIM_SERVICE_UID=%d" % service_uid,
        ])
        return out

    def run(self, shim, argv, uid=None, groups=()):
        """Run one invocation; return (exit code, recorded lines, stderr)."""
        # Writable by every test user, so a target that was dropped back to
        # the caller still records which uid it ran as.
        with open(self.log, "w"):
            pass
        os.chmod(self.log, 0o666)

        def switch_user():
            os.setgroups(list(groups))
            os.setresgid(GROUP_GID if groups else uid, GROUP_GID if groups else uid,
                         GROUP_GID if groups else uid)
            os.setresuid(uid, uid, uid)

        env = {"PATH": "/nonexistent", "SHIM_TEST_LEAK": "yes"}
        try:
            proc = subprocess.run(
                [shim] + argv, capture_output=True, text=True, env=env,
                cwd=self.tmpdir, preexec_fn=switch_user if uid is not None else None)
            rc, stderr = proc.returncode, proc.stderr.strip()
        except PermissionError as e:
            rc, stderr = "EACCES", str(e)
        with open(self.log) as f:
            recorded = f.read().splitlines()
        return rc, recorded, stderr

    def check(self, ok, label, detail):
        if ok:
            self.passed += 1
        else:
            self.failed += 1
            print(f"FAIL {label}: {detail}")

    def expect_nothing_ran(self, label, rc, recorded, stderr, want_stderr=None):
        ok = rc not in (0,) and recorded == []
        if want_stderr is not None:
            ok = ok and want_stderr in stderr
        self.check(ok, label, f"rc={rc} recorded={recorded} stderr={stderr!r}")

    def expect_root_target(self, label, rc, recorded, stderr, target):
        want = (f"{self.targets[target]} argc=1 ruid=0 euid=0 rgid=0 egid=0 "
                f"path={SAFE_PATH} cwd=/ leak=-")
        self.check(rc == 0 and recorded == [want], label,
                   f"rc={rc} recorded={recorded} stderr={stderr!r} (want {want!r})")


def dispatch_cases(h, as_root):
    # Caller uid 0 (root) is always allowed; otherwise allow ourselves.
    shim = h.build_shim(os.path.join(h.tmpdir, "shim-dispatch"),
                        service_uid=os.getuid() or SERVICE_UID)
    for argv, target in POSITIVE_CASES:
        rc, recorded, stderr = h.run(shim, argv)
        if as_root:
            h.expect_root_target(f"positive {argv}", rc, recorded, stderr, target)
        else:
            h.expect_nothing_ran(f"positive {argv} without privilege", rc,
                                 recorded, stderr, "cannot become root")
    for argv in NEGATIVE_CASES:
        rc, recorded, stderr = h.run(shim, argv)
        h.expect_nothing_ran(f"negative {argv}", rc, recorded, stderr, "refusing")


def setuid_works(h):
    """Check that this system honours setuid at all, independently of the shim."""
    src = os.path.join(h.tmpdir, "probe.c")
    probe = os.path.join(h.tmpdir, "probe")
    with open(src, "w") as f:
        f.write('#include <stdio.h>\n#include <unistd.h>\n'
                'int main(void) { printf("%u\\n", (unsigned)geteuid()); return 0; }\n')
    h.compile(src, probe, [])
    os.chmod(probe, 0o4755)

    def switch_user():
        os.setgroups([])
        os.setresgid(SERVICE_UID, SERVICE_UID, SERVICE_UID)
        os.setresuid(SERVICE_UID, SERVICE_UID, SERVICE_UID)

    proc = subprocess.run([probe], capture_output=True, text=True,
                          preexec_fn=switch_user)
    return proc.stdout.strip() == "0"


def privilege_cases(h):
    # Everything the test users touch must be reachable by them.
    os.chmod(h.tmpdir, 0o755)
    for path in h.targets.values():
        os.chmod(path, 0o755)

    if not setuid_works(h):
        print("SKIP privilege cases: setuid is not honoured here "
              "(nosuid mount or no_new_privs)")
        return

    built = h.build_shim(os.path.join(h.tmpdir, "shim-build"), SERVICE_UID)
    installed = os.path.join(h.tmpdir, "sudo")
    shutil.copy(built, installed)
    os.chown(installed, 0, GROUP_GID)
    os.chmod(installed, 0o4750)  # after chown, which clears setuid
    if not os.stat(installed).st_mode & 0o4000:
        print("SKIP privilege cases: cannot create a setuid file here")
        return

    rc, recorded, stderr = h.run(installed, ["systemctl", "reboot"],
                                 uid=SERVICE_UID, groups=[GROUP_GID])
    h.expect_root_target("service account becomes real root", rc, recorded,
                         stderr, "reboot")

    rc, recorded, stderr = h.run(installed, ["systemctl", "poweroff"],
                                 uid=SERVICE_UID, groups=[GROUP_GID])
    h.expect_root_target("service account poweroff", rc, recorded, stderr,
                         "poweroff")

    rc, recorded, stderr = h.run(installed, ["systemctl", "restart", "moonraker"],
                                 uid=SERVICE_UID, groups=[GROUP_GID])
    h.expect_nothing_ran("service account, refused command", rc, recorded,
                         stderr, "refusing")

    rc, recorded, stderr = h.run(installed, ["systemctl", "reboot"],
                                 uid=OTHER_UID, groups=[GROUP_GID])
    h.expect_nothing_ran("other group member refused", rc, recorded, stderr,
                         "caller is not root")

    rc, recorded, stderr = h.run(installed, ["systemctl", "reboot"],
                                 uid=OUTSIDER_UID)
    h.check(rc == "EACCES" and recorded == [], "outsider cannot execute",
            f"rc={rc} recorded={recorded} stderr={stderr!r}")

    plain = os.path.join(h.tmpdir, "sudo-not-setuid")
    shutil.copy(built, plain)
    os.chmod(plain, 0o755)
    rc, recorded, stderr = h.run(plain, ["systemctl", "reboot"],
                                 uid=SERVICE_UID, groups=[GROUP_GID])
    h.expect_nothing_ran("missing setuid fails visibly", rc, recorded, stderr,
                         "cannot become root")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cc", default=os.environ.get("CC", "cc"),
                        help="C compiler for the native build")
    args = parser.parse_args()
    if not os.path.exists(SRC):
        print(f"missing source: {SRC}")
        return 2

    as_root = os.geteuid() == 0
    with tempfile.TemporaryDirectory() as tmpdir:
        h = Harness(tmpdir, args.cc)
        dispatch_cases(h, as_root)
        if as_root:
            privilege_cases(h)
        else:
            print("SKIP privilege cases: run as root to include them")
    print(f"{h.passed} passed, {h.failed} failed")
    return 1 if h.failed else 0


if __name__ == "__main__":
    sys.exit(main())
