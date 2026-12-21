# The systemd units of the activity service, for NixOS and other distributions.
{
  lib,
  runCommand,
  framewisp,
}:
let
  python = framewisp.pythonModule.withPackages (_: [ framewisp ]);
in
runCommand "framewisp-activity-service" { meta = { inherit (framewisp.meta) license; }; } ''
  units=$out/lib/systemd/system
  mkdir -p "$units"
  cp ${./framewisp-activity.socket} "$units/framewisp-activity.socket"
  substitute ${./framewisp-activity.service} "$units/framewisp-activity.service" \
    --replace-fail @python@ ${lib.getExe python}
''
