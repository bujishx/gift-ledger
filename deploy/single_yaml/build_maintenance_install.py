"""Bundle the site-owner's host installer with the identical release backup engine."""
from pathlib import Path
import argparse
import sys
import zipfile


def build(backup, output):
    root = Path(__file__).resolve().parent
    sys.path.insert(0, str(root.parents[1] / "backend/app/services"))
    try:
        from archive_time import source_time, zip_entry
    finally:
        sys.path.pop(0)
    instant = source_time(root / "build_maintenance_install.py")
    files = {name: (root / name).read_bytes() for name in
             ("maintenance_install.py", "finish_jobs.py", "dsm_deploy.py", "dsm_maintenance.py", "ubuntu_maintenance.py",
              "maintenance_host.py", "owner_login_code.py", "ubuntu_certificate_timer.py")}
    files["dsm-backup.pyz"] = Path(backup).read_bytes()
    files["__main__.py"] = b"from maintenance_install import main\nraise SystemExit(main())\n"
    with zipfile.ZipFile(output, "w") as archive:
        for name, data in sorted(files.items()):
            info = zip_entry(name, instant, mode=0o100644)
            archive.writestr(info, data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build(args.backup, args.output)
