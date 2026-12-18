/*
 * sudo-shim.c — minimal `sudo` replacement for the Snapmaker U1.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 * SPDX-PackageHomePage: https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware
 *
 * The U1 firmware is Buildroot with BusyBox init: there is no `sudo`
 * binary and no systemd, so Moonraker's reboot/shutdown paths fail
 * (issue #783, moonraker.log: "Command (sudo systemctl reboot) failed …
 * No such file or directory: 'sudo'").
 *
 * Moonraker runs as user `lava` (stock /etc/init.d/S61moonraker uses
 * `start-stop-daemon -c lava`), and the stock Moonraker fork hardcodes
 * the systemd form in machine.py (BaseProvider, provider = none):
 *
 *   reboot()   -> exec_sudo_command("systemctl reboot")
 *   shutdown() -> exec_sudo_command("systemctl poweroff")   [or "halt"]
 *
 * where exec_sudo_command() runs `sudo <command>` (or `sudo -S <command>`
 * when a sudo password is configured). With provider = none,
 * do_service_action() raises 503, so reboot/shutdown are the ONLY
 * commands Moonraker ever routes through sudo on this firmware.
 *
 * INSTALLATION: /usr/bin/sudo, owner root, group lava (gid 1000), mode
 * 4750. Only root and members of the lava group can execute it; the
 * kernel enforces that before any code here runs.
 *
 * WHY THE SHIM BECOMES FULLY ROOT: a setuid binary starts with an
 * effective uid of 0 but keeps the caller's real uid. The targets are
 * BusyBox applets that BusyBox marks BB_SUID_DROP (init/halt.c), and
 * BusyBox drops to the REAL uid before running them whenever the real
 * uid is not 0 (libbb/appletlib.c, check_suid). Executing the target
 * with only the effective uid would therefore run it as `lava`, and
 * kill(1, …) / reboot(2) would fail with EPERM. So the shim sets the
 * real, effective and saved uid and gid to 0 and drops supplementary
 * groups before exec, and verifies the result.
 *
 * ALLOWLIST — exact argv matches only, no shell, no PATH lookup, no
 * extra arguments. Anything else is refused with exit code 1:
 *
 *   systemctl reboot    -> /sbin/reboot
 *   systemctl poweroff  -> /sbin/poweroff
 *   systemctl halt      -> /sbin/halt
 *   reboot              -> /sbin/reboot
 *   poweroff            -> /sbin/poweroff
 *   halt                -> /sbin/halt
 *
 * A single leading `-S` is tolerated (Moonraker passes `sudo -S …`
 * when a sudo password is configured) and ignored: the allowlist and
 * the caller check are the authorization, so there is nothing a
 * password would protect. The password bytes on stdin are never read.
 *
 * Every refusal and every executed command is logged to syslog
 * (facility authpriv) and errors are printed to stderr, so a failure
 * also shows up in moonraker.log.
 *
 * Deliberately NOT covered: `systemctl --version` / `ls /root` (used
 * only by Moonraker's /machine/sudo/info probe and the sudo-password
 * endpoint, never by reboot/shutdown), and any `systemctl restart …`
 * service action (provider = none reports those as unavailable).
 *
 * Build-time overrides, for the test harness only:
 *   SUDO_SHIM_REBOOT / SUDO_SHIM_POWEROFF / SUDO_SHIM_HALT
 *       replace the exec targets with recorder programs.
 *   SUDO_SHIM_SERVICE_UID
 *       the non-root uid allowed to call the shim (default 1000, lava).
 */

#define _GNU_SOURCE

#include <errno.h>
#include <grp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <syslog.h>
#include <unistd.h>

#ifndef SUDO_SHIM_REBOOT
#define SUDO_SHIM_REBOOT "/sbin/reboot"
#endif
#ifndef SUDO_SHIM_POWEROFF
#define SUDO_SHIM_POWEROFF "/sbin/poweroff"
#endif
#ifndef SUDO_SHIM_HALT
#define SUDO_SHIM_HALT "/sbin/halt"
#endif
#ifndef SUDO_SHIM_SERVICE_UID
#define SUDO_SHIM_SERVICE_UID 1000
#endif

#define SAFE_PATH "/usr/sbin:/usr/bin:/sbin:/bin"

static uid_t caller;

static int fail(const char *message)
{
    fprintf(stderr, "sudo-shim: %s\n", message);
    syslog(LOG_ERR, "uid %u: %s", (unsigned)caller, message);
    return 1;
}

static int refuse(const char *reason)
{
    fprintf(stderr,
            "sudo-shim: refusing %s: only 'systemctl reboot|poweroff|halt' "
            "and bare 'reboot|poweroff|halt' are permitted\n",
            reason);
    syslog(LOG_WARNING, "uid %u: refused %s", (unsigned)caller, reason);
    return 1;
}

static const char *power_target(const char *command)
{
    if (strcmp(command, "reboot") == 0)
        return SUDO_SHIM_REBOOT;
    if (strcmp(command, "poweroff") == 0)
        return SUDO_SHIM_POWEROFF;
    if (strcmp(command, "halt") == 0)
        return SUDO_SHIM_HALT;
    return NULL;
}

/* Become root for real: real, effective and saved ids, no supplementary
 * groups. Group before user, as dropping the uid first would remove the
 * privilege needed to change groups. */
static int become_root(void)
{
    uid_t ruid, euid, suid;
    gid_t rgid, egid, sgid;

    if (setgroups(0, NULL) != 0)
        return -1;
    if (setresgid(0, 0, 0) != 0)
        return -1;
    if (setresuid(0, 0, 0) != 0)
        return -1;

    if (getresuid(&ruid, &euid, &suid) != 0 || ruid || euid || suid)
        return -1;
    if (getresgid(&rgid, &egid, &sgid) != 0 || rgid || egid || sgid)
        return -1;
    return 0;
}

int main(int argc, char *argv[])
{
    const char *command;
    const char *target = NULL;
    int i = 1;

    caller = getuid();
    openlog("sudo-shim", LOG_PID, LOG_AUTHPRIV);

    if (caller != 0 && caller != SUDO_SHIM_SERVICE_UID)
        return fail("caller is not root or the Moonraker service account");

    /* Tolerate Moonraker's `sudo -S <command>` form (sudo password
     * configured). The password on stdin is ignored; see header. */
    if (i < argc && strcmp(argv[i], "-S") == 0)
        i++;

    if (i < argc && strcmp(argv[i], "systemctl") == 0) {
        /* systemctl <power-command>, exactly one more argument. */
        if (i + 2 != argc)
            return refuse("systemctl with wrong number of arguments");
        command = argv[i + 1];
        target = power_target(command);
        if (target == NULL)
            return refuse("unsupported systemctl subcommand");
    } else if (i + 1 == argc) {
        /* Bare power command, exactly one argument. */
        command = argv[i];
        target = power_target(command);
        if (target == NULL)
            return refuse("unsupported command");
    } else {
        return refuse("unrecognised invocation");
    }

    if (become_root() != 0) {
        char message[128];
        snprintf(message, sizeof(message),
                 "cannot become root (%s); is /usr/bin/sudo setuid root?",
                 strerror(errno ? errno : EPERM));
        return fail(message);
    }

    /* Nothing from the caller's environment reaches the root process. */
    if (clearenv() != 0 || setenv("PATH", SAFE_PATH, 1) != 0)
        return fail("cannot reset the environment");
    umask(022);
    if (chdir("/") != 0)
        return fail("cannot change to /");

    syslog(LOG_NOTICE, "uid %u: %s requested, running %s",
           (unsigned)caller, command, target);

    /* Absolute path, fixed argv, no shell: the target cannot be
     * redirected by PATH, cwd, or extra arguments. BusyBox picks the
     * applet from argv[0], so it must be the target path itself. */
    char *const exec_argv[] = {(char *)target, NULL};
    execv(target, exec_argv);

    /* execv only returns on failure. */
    char message[160];
    snprintf(message, sizeof(message), "cannot execute %s: %s",
             target, strerror(errno));
    return fail(message);
}
