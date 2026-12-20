# `activityService` gives the package for a system.
activityService:
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.framewisp-activity;
in
{
  options.services.framewisp-activity = {
    enable = lib.mkEnableOption "the framewisp activity service, which tells the user's attached sessions when there is input at their seat";
    package = lib.mkOption {
      type = lib.types.package;
      default = activityService pkgs.stdenv.hostPlatform.system;
      defaultText = lib.literalExpression "framewisp.packages.\${system}.activity-service";
      description = "The package with the systemd units of the activity service.";
    };
  };

  config = lib.mkIf cfg.enable {
    users.users.framewisp-activity = {
      isSystemUser = true;
      group = "framewisp-activity";
    };
    users.groups.framewisp-activity = { };
    systemd.packages = [ cfg.package ];
    # NixOS ignores the [Install] section of packaged units.
    systemd.sockets.framewisp-activity.wantedBy = [ "sockets.target" ];
  };
}
