{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs =
    {
      self,
      nixpkgs,
      flake-utils,
    }:
    let
      supportedSystems = [
        "x86_64-linux"
      ];
    in
    flake-utils.lib.eachSystem supportedSystems (
      system:
      let
        localOverlay = import ./overlay.nix;

        pkgs = import nixpkgs {
          inherit system;
          overlays = [ localOverlay ];
        };

        libraryShards = 2;
        packageShards = 12;
        libraryChecks = builtins.listToAttrs (
          map (shard: {
            name = "library-${toString shard}";
            value = pkgs.framewisp.overridePythonAttrs (old: {
              doCheck = true;
              pytestFlags = (old.pytestFlags or [ ]) ++ [
                "--test-shards=${toString libraryShards}"
                "--test-shard=${toString shard}"
                "--junitxml=junit.xml"
              ];
              # Fails the check unless pytest ran at least one test.
              postPhases = (old.postPhases or [ ]) ++ [ "requireTestReportPhase" ];
              requireTestReportPhase = ''
                grep -qs '<testsuite [^>]*tests="[1-9]' junit.xml || {
                  echo "pytest ran no tests in library shard ${toString shard}" >&2
                  exit 1
                }
              '';
            });
          }) (pkgs.lib.range 1 libraryShards)
        );

        pythonDev = pkgs.python3.pkgs.framewisp.pythonModule.withPackages (
          ps:
          with ps;
          [
            black
            isort
            mypy
            pillow
            pytest
            pygobject-stubs
          ]
          ++ pkgs.framewisp.propagatedBuildInputs
          ++ pkgs.framewisp.nativeBuildInputs
        );

        mkApp = text: {
          type = "app";
          program = pkgs.lib.getExe (
            pkgs.writeShellApplication {
              name = "app";
              runtimeInputs = [
                pythonDev
                pkgs.pyright
                pkgs.just
              ];
              inherit text;
            }
          );
        };
      in
      {
        packages = {
          inherit (pkgs) framewisp;
          default = pkgs.framewisp;
          activity-service = pkgs.callPackage ./nix/activity-service {
            inherit (pkgs.python3.pkgs) framewisp;
          };
        };

        checks =
          libraryChecks
          // {
            library = pkgs.linkFarm "framewisp-library-tests" (
              pkgs.lib.mapAttrsToList (name: path: { inherit name path; }) libraryChecks
            );
          }
          // {
            activity-service = import ./nix/activity-service/test.nix {
              inherit pkgs;
              inherit (pkgs.python3.pkgs) framewisp;
              module = self.nixosModules.activity-service;
              activityService = self.packages.${system}.activity-service;
            };
          }
          // builtins.listToAttrs (
            map (shard: {
              name = "package-${toString shard}";
              value = import ./nix/package-check.nix {
                inherit pkgs shard;
                shards = packageShards;
              };
            }) (pkgs.lib.range 1 packageShards)
          );

        devShells = {
          default = pkgs.mkShell {
            inputsFrom = [ pkgs.framewisp ];
            nativeBuildInputs = [
              pythonDev
              pkgs.pyright
              pkgs.nodejs # For missing libatomic in some environments
              pkgs.gobject-introspection
            ];
            buildInputs = [
              pkgs.gtk4
              pkgs.libadwaita
            ];
            packages = [
              pkgs.python3.pkgs.venvShellHook
              pkgs.sway-unwrapped
              pkgs.wayvnc
              pkgs.grim
              pkgs.wf-recorder
              pkgs.wtype
              pkgs.bash
              pkgs.git
              pkgs.dbus
              pkgs.xwayland
              pkgs.xdotool
              pkgs.xmodmap
              pkgs.xvfb # X11 release test
              pkgs.xinput
              pkgs.umockdev # Synthetic input devices for discovery tests
              pkgs.ffmpeg
              pkgs.gst_all_1.gstreamer
              pkgs.qt6.qtdeclarative # Qt menu regression probe
              pkgs.fontconfig.bin # Font selection regression probe
              pkgs.vulkan-tools # Vulkan rendering test
              pkgs.mesa-demos # OpenGL rendering test
            ];
            venvDir = ".venv";
            postVenvCreation = ''
              # Nix supplies dependencies and setuptools; only install this worktree's code.
              python -m pip install --no-deps --no-build-isolation -e .
            '';
            shellHook = ''
              export GST_PLUGIN_SYSTEM_PATH_1_0=${pkgs.framewisp.capturePlugins}
              export FRAMEWISP_FONTCONFIG_FILE=${pkgs.framewisp.fontsConf}
              export FRAMEWISP_SOFTWARE_DRIVERS=${pkgs.framewisp.softwareDrivers}
              export FRAMEWISP_TEST_GTK_APP=${pkgs.gtk4.dev}/bin/gtk4-demo
              export FRAMEWISP_TEST_DCONF_MODULES=${pkgs.dconf.lib}/lib/gio/modules
              export FRAMEWISP_TEST_DCONF_SERVICE=${pkgs.dconf}/share/dbus-1/services/ca.desrt.dconf.service
              export FRAMEWISP_TEST_GTK_SCHEMAS=${pkgs.gtk4}/share/gsettings-schemas/${pkgs.gtk4.name}/glib-2.0/schemas
              export FRAMEWISP_ATSPI_REGISTRY=${pkgs.framewisp.atspiRegistry}
              export FRAMEWISP_PORTAL=${pkgs.framewisp.portal}
              export FRAMEWISP_PORTAL_GTK=${pkgs.framewisp.portalGtk}
              # GTK aborts when it opens a file dialog without its settings schemas.
              export XDG_DATA_DIRS="''${XDG_DATA_DIRS:-/usr/local/share:/usr/share}:${pkgs.gtk4}/share/gsettings-schemas/${pkgs.gtk4.name}"
              export QML_IMPORT_PATH=${pkgs.qt6.qtdeclarative}/lib/qt-6/qml
              export QT_PLUGIN_PATH=${pkgs.qt6.qtbase}/lib/qt-6/plugins
              runHook venvShellHook
              export PYTHONPATH="''${PYTHONPATH:-}:."
            '';
          };
        };

        apps = {
          format = mkApp "just format";
          lint = mkApp "${pkgs.nix}/bin/nix develop --command ${pkgs.just}/bin/just lint";
        };

        formatter = pkgs.nixfmt;
      }
    )
    // {
      nixosModules.activity-service = nixpkgs.lib.modules.importApply ./nix/activity-service/module.nix (
        system: self.packages.${system}.activity-service
      );
    };
}
