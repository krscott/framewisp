# Runs the installed units in a virtual machine, with its simulated keyboard.
{
  pkgs,
  module,
  activityService,
  framewisp,
}:
let
  python = framewisp.pythonModule.withPackages (_: [ framewisp ]);
  # Connects as an attached session does, which also checks that root owns and
  # listens on the socket. Unlike an attached session, it connects again whenever
  # that fails or it loses the connection. Prints when it is served, each activity
  # report, and when it loses the connection. Says on stderr why it lost the
  # connection, and each new reason it cannot connect.
  client = pkgs.writeScript "activity-client" ''
    #!${python.interpreter} -Iu
    import sys
    import time
    from framewisp import activity_client
    from framewisp.physical_input import Unavailable

    failure = None
    while True:
        time.sleep(0.2)
        reports = activity_client.connect(lambda: False)
        if isinstance(reports, Unavailable):
            if reports.reason != failure:
                failure = reports.reason
                print(failure, file=sys.stderr)
            continue
        failure = None
        print("served")
        while not isinstance(sample := reports.read(), Unavailable):
            for report in sample.reports:
                print("held" if report.held else "idle")
            time.sleep(0.05)
        print(sample.reason, file=sys.stderr)
        print("ended")
  '';
  # Succeeds once the service ends the connection, before any request.
  refused = pkgs.writeScript "refused-client" ''
    #!${python.interpreter} -I
    import socket

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    sock.settimeout(20)
    sock.connect("/run/framewisp-activity.sock")
    assert sock.recv(1) == b""
  '';
in
pkgs.testers.runNixOSTest {
  name = "framewisp-activity-service";
  globalTimeout = 300;

  nodes.machine = {
    imports = [ module ];
    services.framewisp-activity = {
      enable = true;
      package = activityService;
    };
    # Ubuntu's bus, which is stricter about users than NixOS's default.
    services.dbus.implementation = "dbus";
    users.users.alice.isNormalUser = true;
    users.users.bob.isNormalUser = true;

    # Alice's graphical login at the machine's seat, with the client as its desktop.
    systemd.services.desktop = {
      after = [ "systemd-user-sessions.service" ];
      environment = {
        XDG_SESSION_TYPE = "wayland";
        XDG_SESSION_CLASS = "user";
      };
      serviceConfig = {
        User = "alice";
        PAMName = "login";
        TTYPath = "/dev/tty7";
        StandardInput = "tty";
        StandardOutput = "file:/tmp/client";
        # Keeps the reasons out of the lines that the test counts.
        StandardError = "journal";
        ExecStartPre = "+${pkgs.kbd}/bin/chvt 7";
        ExecStart = client;
      };
    };
  };

  testScript = ''
    SOCKET = "framewisp-activity.socket"
    SERVICE = "framewisp-activity.service"


    def opened_devices():
        pid = machine.succeed(f"systemctl show -P MainPID {SERVICE}").strip()
        return int(machine.succeed(f"find /proc/{pid}/fd -lname '/dev/input/*' | wc -l"))


    def wait_for_lines(line, count):
        machine.wait_until_succeeds(f"test $(grep -c {line} /tmp/client) -ge {count}")


    # R-ACTIVITY-12
    machine.wait_for_unit("multi-user.target")
    machine.succeed(f"systemctl is-active {SOCKET}")
    machine.fail(f"systemctl is-active {SERVICE}")
    assert machine.succeed("stat -c '%U %F' /run/framewisp-activity.sock") == "root socket\n"
    machine.succeed(f"systemd-analyze verify {SERVICE}")

    with subtest("A user without a desktop starts the service but opens no devices"):
        machine.succeed("su bob -c ${refused}")
        assert opened_devices() == 0
        assert machine.succeed(f"ps -o user= -p $(systemctl show -P MainPID {SERVICE})") == "framewisp-activity\n"

    with subtest("The service can read input devices but not write to them"):
        enter = f"echo $BASHPID > /sys/fs/cgroup/system.slice/{SERVICE}/cgroup.procs"
        machine.succeed(f"bash -c '{enter} && : < /dev/input/event0'")
        machine.fail(f"bash -c '{enter} && : >> /dev/input/event0'")

    with subtest("The user at the desktop receives reports without the input group"):
        machine.systemctl("start desktop.service")
        wait_for_lines("served", 1)
        machine.fail("id -nG alice | grep -w input")
        machine.send_key("a")
        wait_for_lines("idle", 1)

    with subtest("A device plugged in later is observed"):
        before = opened_devices()
        assert before > 0
        machine.send_monitor_command("device_add usb-kbd")
        retry(lambda _: opened_devices() > before)

    with subtest("The service restarts after a crash"):
        served = int(machine.succeed("grep -c served /tmp/client"))
        machine.succeed(f"systemctl kill --signal=KILL {SERVICE}")
        wait_for_lines("served", served + 1)

    with subtest("Stopping the socket ends the service"):
        ended = int(machine.succeed("grep -c ended /tmp/client"))
        machine.succeed(f"systemctl stop {SOCKET}")
        wait_for_lines("ended", ended + 1)
        machine.fail(f"systemctl is-active {SERVICE}")
        assert machine.succeed(f"systemctl show -P Result {SERVICE}") == "success\n"
        machine.fail("test -e /run/framewisp-activity.sock")

    with subtest("The service does not start without its user"):
        machine.succeed("userdel framewisp-activity")
        machine.fail(f"systemctl start {SERVICE}")
        assert machine.succeed(f"systemctl show -P ExecMainStatus {SERVICE}") == "217\n"
  '';
}
