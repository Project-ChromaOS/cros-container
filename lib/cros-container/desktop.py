import configparser
import glob
import json
import os
import sys
from pathlib import Path


class Desktop:
    desktop_root = "/"

    def desktop_app_dirs(self):
        dirs = [
            os.path.join(self.desktop_root, "usr/local/share/applications"),
            os.path.join(self.desktop_root, "usr/share/applications"),
        ]
        if self.desktop_root == "/" and os.getuid() == 1000:
            dirs.insert(0, str(Path.home() / ".local/share/applications"))
        dirs.extend(sorted(glob.glob(f"{self.desktop_root}/opt/apps/*/entries/applications")))
        return [d for d in dirs if os.path.isdir(d)]

    def scan_desktop_apps(self):
        apps = []
        seen_ids = set()
        for app_dir in self.desktop_app_dirs():
            for fname in sorted(os.listdir(app_dir)):
                if not fname.endswith(".desktop"):
                    continue
                did = fname[:-8]
                if did in seen_ids:
                    continue
                fpath = os.path.join(app_dir, fname)
                cp = configparser.ConfigParser(interpolation=None)
                try:
                    cp.read(fpath, encoding="utf-8")
                except Exception:
                    continue
                if "Desktop Entry" not in cp:
                    continue
                de = cp["Desktop Entry"]
                if de.get("Type") != "Application":
                    continue
                if de.get("NoDisplay", "").lower() == "true" or de.get("Hidden", "").lower() == "true":
                    continue
                if de.get("Terminal", "").lower() == "true":
                    continue
                seen_ids.add(did)
                name = de.get("Name[zh_CN]") or de.get("Name", did)
                exec_cmd = de.get("Exec", "")
                if not exec_cmd.strip():
                    continue
                icon = de.get("Icon", "")
                wm_class = de.get("StartupWMClass", "")
                mimes = [m for m in de.get("MimeType", "").split(";") if m]
                apps.append({
                    "desktop_file_id": did,
                    "name": name,
                    "exec": exec_cmd,
                    "icon": icon,
                    "wm_class": wm_class,
                    "categories": de.get("Categories", ""),
                    "mime_types": mimes,
                    "no_display": False,
                })
        return apps

    def find_icon_png(self, icon_name):
        if not icon_name:
            return b""
        if icon_name.startswith("/"):
            p = os.path.join(self.desktop_root, icon_name.lstrip("/"))
            if os.path.isfile(p) and p.lower().endswith((".png", ".svg")):
                with open(p, "rb") as source:
                    return source.read(4 * 1024 * 1024)
        stem = icon_name[:-4] if icon_name.lower().endswith((".png", ".svg", ".xpm")) else icon_name
        patterns = [
            f"{self.desktop_root}/usr/share/icons/hicolor/256x256/apps/{stem}.png",
            f"{self.desktop_root}/usr/share/icons/hicolor/128x128/apps/{stem}.png",
            f"{self.desktop_root}/usr/share/icons/hicolor/96x96/apps/{stem}.png",
            f"{self.desktop_root}/usr/share/icons/hicolor/64x64/apps/{stem}.png",
            f"{self.desktop_root}/usr/share/icons/hicolor/48x48/apps/{stem}.png",
            f"{self.desktop_root}/usr/share/icons/*/*/apps/{stem}.png",
            f"{self.desktop_root}/usr/share/pixmaps/{stem}.png",
            f"{self.desktop_root}/opt/apps/*/entries/icons/hicolor/*/apps/{stem}.png",
            f"{self.desktop_root}/opt/apps/*/entries/icons/{stem}.png",
            f"{self.desktop_root}/usr/share/icons/hicolor/scalable/apps/{stem}.svg",
            f"{self.desktop_root}/opt/apps/*/entries/icons/hicolor/scalable/apps/{stem}.svg",
            f"{self.desktop_root}/usr/share/pixmaps/{stem}.svg",
        ]
        for pat in patterns:
            hits = glob.glob(pat)
            if hits:
                with open(hits[0], "rb") as f:
                    return f.read(4 * 1024 * 1024)
        return b""


if __name__ == "__main__":
    desktop = Desktop()
    if len(sys.argv) == 1:
        print(json.dumps(desktop.scan_desktop_apps()))
    else:
        sys.stdout.buffer.write(desktop.find_icon_png(sys.argv[1]))
