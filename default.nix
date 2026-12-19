{
  buildPythonPackage,
  python,
  lib,
  pytestCheckHook,
  setuptools,
  vncdotool,
  pygobject3,
  pywayland,
  xlib,
  pyudev,
  wayland-protocols,
  fetchPypi,
  pygobject-stubs,
  pillow,
  wrapGAppsHook4,
  gobject-introspection,
  gtk4,
  dbus,
  at-spi2-core,
  xdg-desktop-portal,
  xdg-desktop-portal-gtk,
  sway-unwrapped,
  wayvnc,
  grim,
  wf-recorder,
  wtype,
  bash,
  git,
  xwayland,
  xdotool,
  xmodmap,
  xvfb,
  xinput,
  umockdev,
  ffmpeg,
  gst_all_1,
  pipewire,
  fontconfig,
  mesa,
  runCommand,
  writeText,
  dejavu_fonts,
  noto-fonts,
  noto-fonts-cjk-sans,
  noto-fonts-monochrome-emoji,
}:
let
  # Fontconfig's stock rules supply the generic family aliases. Its user and
  # local rules load host configuration, so they are left out.
  fontRules = runCommand "framewisp-font-rules" { } ''
    mkdir "$out"
    for rule in ${fontconfig.out}/etc/fonts/conf.d/*.conf; do
      case "$(basename "$rule")" in
        50-user.conf | 51-local.conf) ;;
        *) ln -s "$rule" "$out/" ;;
      esac
    done
  '';
  fontsConf = writeText "framewisp-fonts.conf" ''
    <?xml version="1.0"?>
    <!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
    <fontconfig>
      <dir>${dejavu_fonts}</dir>
      <dir>${noto-fonts}</dir>
      <dir>${noto-fonts-cjk-sans}</dir>
      <dir>${noto-fonts-monochrome-emoji}</dir>
      <cachedir prefix="xdg">fontconfig</cachedir>
      <include>${fontRules}</include>
    </fontconfig>
  '';
  # One directory per lookup mechanism, so no other Mesa library or driver reaches
  # the app.
  softwareDrivers = runCommand "framewisp-software-drivers" { } ''
    mkdir -p "$out"/{vulkan,egl,glx,dri}
    ln -s ${mesa}/share/vulkan/icd.d/lvp_icd.*.json "$out/vulkan/lvp_icd.json"
    ln -s ${mesa}/share/glvnd/egl_vendor.d/50_mesa.json "$out/egl/"
    ln -s ${mesa}/lib/libGLX_mesa.so.0 "$out/glx/"
    ln -s ${mesa}/lib/dri/swrast_dri.so "$out/dri/"
    broken=$(find -L "$out" -type l)
    if [[ -n $broken ]]; then
      echo "Mesa no longer has the files these link to: $broken" >&2
      exit 1
    fi
  '';
  capturePlugins = lib.makeSearchPath "lib/gstreamer-1.0" [
    (lib.getLib gst_all_1.gstreamer)
    pipewire
    gst_all_1.gst-plugins-base
    gst_all_1.gst-plugins-good
  ];
  portal = "${xdg-desktop-portal}/libexec/xdg-desktop-portal";
  portalGtk = "${xdg-desktop-portal-gtk}/libexec/xdg-desktop-portal-gtk";
in
buildPythonPackage {
  name = "framewisp";
  src = lib.cleanSource ./.;
  pyproject = true;

  nativeBuildInputs = [
    setuptools
    wrapGAppsHook4
    gobject-introspection
  ];
  buildInputs = [
    gtk4
    gst_all_1.gstreamer
    gst_all_1.gst-plugins-base
  ];

  dontWrapGApps = true;
  # Nix adds the dependency paths to these scripts during fixup. Isolated mode
  # ignores the caller's Python settings without removing them from the app env.
  postInstall = ''
    sed -i '1s/$/ -I/' "$out/bin/framewisp" "$out/bin/framewisp-demo"
  '';
  preFixup = ''
    makeWrapperArgs+=(
      "''${gappsWrapperArgs[@]}"
      --set FRAMEWISP_FONTCONFIG_FILE "${fontsConf}"
      --set FRAMEWISP_SOFTWARE_DRIVERS "${softwareDrivers}"
      --set FRAMEWISP_ATSPI_REGISTRY "${at-spi2-core}/libexec/at-spi2-registryd"
      --set FRAMEWISP_PORTAL "${portal}"
      --set FRAMEWISP_PORTAL_GTK "${portalGtk}"
      --prefix GST_PLUGIN_SYSTEM_PATH_1_0 : "${capturePlugins}"
      --prefix PATH : "$out/bin:${
        lib.makeBinPath [
          sway-unwrapped
          wayvnc
          grim
          wf-recorder
          wtype
          bash
          git
          dbus
          xwayland
          xdotool
          xmodmap
          ffmpeg
          gst_all_1.gstreamer
          vncdotool
        ]
      }"
    )
  '';

  # Install outside Python fixup: this entry point must see the environment
  # before any generated wrapper changes it, including Python's own PATH prefix.
  postFixup = ''
    mv "$out/bin/framewisp" "$out/bin/.framewisp-runtime"
    cat > "$out/bin/framewisp" <<EOF
    #!${python.interpreter} -I
    import runpy
    import sys
    sys.argv = ["${placeholder "out"}/${python.sitePackages}/framewisp/_launch.py", "${placeholder "out"}/bin/.framewisp-runtime", *sys.argv[1:]]
    runpy.run_path(sys.argv[0], run_name="__main__")
    EOF
    chmod +x "$out/bin/framewisp"
  '';

  passthru = {
    inherit
      fontsConf
      softwareDrivers
      capturePlugins
      portal
      portalGtk
      ;
    # The dev shell must run the same patched compositor as the package.
    sway = sway-unwrapped;
    atspiRegistry = "${at-spi2-core}/libexec/at-spi2-registryd";
  };

  propagatedBuildInputs = [
    vncdotool
    pygobject3
    # Observes physical input on Xorg desktops.
    xlib
    # Finds a seat's input devices.
    pyudev
    # TODO: Drop the fallback when the flake's nixpkgs pin includes PyWayland 0.4.19.
    (
      if lib.versionAtLeast pywayland.version "0.4.19" then
        pywayland
      else
        pywayland.overridePythonAttrs (old: rec {
          version = "0.4.19";
          format = "pyproject";
          build-system = [ setuptools ];
          postBuild = "";
          nativeBuildInputs = old.nativeBuildInputs ++ [ wayland-protocols ];
          src = fetchPypi {
            inherit (old) pname;
            inherit version;
            hash = "sha256-nYR49bDfNUAzPM+FpV/os0FQssKMaFgF3p/6hViYVJ4=";
          };
        })
    )
  ];

  nativeCheckInputs = [
    pytestCheckHook
    # Tests drive a private Xvfb through XTEST.
    xvfb
    xinput
    # Tests of input device discovery need a synthetic /sys and udev.
    umockdev
    xdotool
    pygobject-stubs
    pillow
    ffmpeg
    dbus
    git
  ];

  preCheck = ''
    export FRAMEWISP_ATSPI_REGISTRY="${at-spi2-core}/libexec/at-spi2-registryd"
    export FRAMEWISP_PORTAL="${portal}"
    export FRAMEWISP_PORTAL_GTK="${portalGtk}"
    export FRAMEWISP_FONTCONFIG_FILE="${fontsConf}"
    export FRAMEWISP_SOFTWARE_DRIVERS="${softwareDrivers}"
    export GST_PLUGIN_SYSTEM_PATH_1_0="${capturePlugins}"
    export GI_TYPELIB_PATH="${lib.getLib umockdev}/lib/girepository-1.0:$GI_TYPELIB_PATH"
  '';

  # Skip integration tests during build (they require the installed executable)
  disabledTestMarks = [ "integration" ];
  pytestFlags = [ "--durations=30" ];

  # pythonImportsCheck = [ "framewisp" ];

  meta = {
    mainProgram = "framewisp";
    # description = "A short description of my application";
    # homepage = "https://github.com";
    license = lib.licenses.gpl3Only;
  };
}
