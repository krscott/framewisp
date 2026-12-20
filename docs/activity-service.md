# Activity service

TODO: No attached session uses the activity service yet. Remove this note when one
does.

The activity service lets an attached session pause actions when you use your
computer, on desktops where framewisp cannot see your input by itself. It is
optional, and an administrator must install it because it reads the computer's
input devices.

It needs an x86-64 computer, systemd with logind, Linux 6.5 or later and an `input`
group that can read `/dev/input/event*`, as on NixOS and Ubuntu. Install the same
framewisp version as the one you run.

## NixOS

Import the module from framewisp's flake and enable the service:

```nix
{
  inputs.framewisp.url = "github:krscott/framewisp";

  outputs = { nixpkgs, framewisp, ... }: {
    nixosConfigurations.HOST = nixpkgs.lib.nixosSystem {
      modules = [
        framewisp.nixosModules.activity-service
        { services.framewisp-activity.enable = true; }
        # ...
      ];
    };
  };
}
```

To remove the service, remove these lines.

## Ubuntu and other distributions

Home Manager can install framewisp, but not this service: it runs as you, and must
not give your account access to input devices. Use a multi-user Nix installation,
where only root can change `/nix/store`.

In a root shell (`sudo -i`), choose the commit of framewisp to trust, create the
service's user and install its units. If a flake provides your framewisp, the commit
is its `rev` in `flake.lock`.

```sh
rev=FULL_COMMIT_SHA
nix=/nix/var/nix/profiles/default/bin/nix
profile=/nix/var/nix/profiles/framewisp-activity
units=$profile/lib/systemd/system

"$nix" --extra-experimental-features 'nix-command flakes' build --no-link \
  --profile "$profile" "github:krscott/framewisp/$rev#activity-service"
useradd --system --user-group --shell /usr/sbin/nologin framewisp-activity
systemctl link "$units/framewisp-activity.service"
systemctl enable --now "$units/framewisp-activity.socket"
```

The profile belongs to root and keeps Nix from garbage-collecting the service.
Never link the units from your home directory, `~/.nix-profile` or a `result` link,
and do not run `nix` from there as root. Any program of yours could replace those
and then read all your input.

To update, set the variables again with another commit, repeat the `build` command,
then run:

```sh
systemctl daemon-reload
systemctl restart framewisp-activity.socket
```

To turn the service off until the next boot, run
`systemctl stop framewisp-activity.socket`. To remove it, stop it first, since
disabling it also removes its units:

```sh
systemctl stop framewisp-activity.socket
systemctl disable framewisp-activity.socket framewisp-activity.service
rm /nix/var/nix/profiles/framewisp-activity /nix/var/nix/profiles/framewisp-activity-*-link
userdel framewisp-activity
```

Updating, stopping or removing the service ends the desktop shares that use it.

## Security

- The service runs as a user of its own, `framewisp-activity`. The unit lets it read
  input devices but not write to them. The user itself has no access to them. Do not add your account to the `input` group: every program you
  run could then record your keystrokes and make up input.
- systemd listens on `/run/framewisp-activity.sock`. Every user can connect, but the
  service opens the input devices only for a process of the user at the desktop.
- That process learns roughly when there is input and whether a key or button is
  held, never which one. Any process of yours can ask, even without a desktop share.
- Stock COSMIC does not tell logind when it locks. So while COSMIC is locked, your
  own processes can still learn this timing. Other users cannot.
- Users in Nix's `trusted-users` can change the store, and so the service. Nix treats
  them like root.

See [physical input](physical-input.md#trust-boundary) for the details.

## Troubleshooting

Check the socket, the service and its log:

```sh
systemctl status framewisp-activity.socket framewisp-activity.service
journalctl -u framewisp-activity.service
```

The service is inactive until the first client connects. After a failure, it
restarts within about 10 seconds. If the log repeats `Cannot watch logind: The
connection is closed`, check that the user `framewisp-activity` exists.

The service never logs clients or input, so check these when it ends a connection at
once:

- `loginctl session-status` must show an active, graphical login at a seat, in the
  foreground. Remote logins do not count. From a terminal that the desktop started,
  you must have only one graphical login.
- Only one attached session can use a seat at a time.
- After logind restarts, such as in a systemd update, log out and in again. logind may
  have forgotten that the screen was locked.
- The kernel must be Linux 6.5 or later (`uname -r`).
- The client and the service may come from different framewisp versions.
