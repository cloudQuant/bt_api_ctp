"""Verify an *installed* bt_api_ctp distribution against the frozen contract.

CTP-Q01-13 / CTP-Q02-09. Run this **inside the environment where the candidate
wheel (or a wheel rebuilt from the candidate sdist) has been installed**, from
a directory outside the repository checkout, with ``PYTHONPATH`` unset and the
user site disabled (``python -s``). It never imports the repository's
``tests/`` and never puts ``src/`` on ``sys.path``: the point is to prove the
*distribution* works, not the source tree.

Usage::

    python -s tools/verify_installed_package.py \\
        --contract tools/installed_package_contract.json \\
        --expect-version 2.1.0.dev64 [--allow-fallback-native] [--json report.json]

Exit status is non-zero on any failed check; ``--json`` writes every check.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata as md
import importlib.resources as resources
import json
import os
import site
import sys
from pathlib import Path, PurePosixPath


class Report:
    def __init__(self) -> None:
        self.checks: list[dict] = []
        self.failed = 0

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"check": name, "ok": bool(ok), "detail": detail})
        if not ok:
            self.failed += 1
        return bool(ok)


def _in_site_packages(path: Path) -> bool:
    roots = [Path(p).resolve() for p in site.getsitepackages() + [site.getusersitepackages()]]
    return any(path.is_relative_to(root) for root in roots if root.exists())


def _outside_checkout(path: Path) -> bool:
    """True when ``path`` does not resolve through a source checkout's ``src/``.

    An installed package counts as outside even if ``site-packages`` happens to
    live below a directory that also contains a checkout (a venv created inside
    the repository tree): what matters is that the import came from
    ``site-packages``, not from ``src/``.
    """
    if _in_site_packages(path):
        return True
    for parent in (path, *path.parents):
        if (parent / "src" / "bt_api_ctp").is_dir() and (parent / "pyproject.toml").is_file():
            return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--contract", required=True, type=Path)
    parser.add_argument("--expect-version", default=None)
    parser.add_argument(
        "--allow-fallback-native",
        action="store_true",
        help="Do not fail when the native extension did not load (record it only).",
    )
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args()

    contract = json.loads(args.contract.read_text(encoding="utf-8"))
    dist_name = contract["distribution"]
    report = Report()
    env = {
        "executable": sys.executable,
        "python": sys.version.split()[0],
        "cwd": os.getcwd(),
        "pythonpath": os.environ.get("PYTHONPATH"),
        "user_site_enabled": site.ENABLE_USER_SITE,
        "platform": sys.platform,
    }

    # --- 0. environment hygiene ----------------------------------------------
    report.check(
        "env.no_pythonpath",
        not os.environ.get("PYTHONPATH"),
        f"PYTHONPATH={os.environ.get('PYTHONPATH')!r}",
    )
    report.check("env.no_user_site", not site.ENABLE_USER_SITE, "run with python -s")
    # The cwd may legitimately be the project dir (cibuildwheel runs the test
    # command there); what must hold is that *imports* resolve through
    # site-packages, which is checked below on the package location.
    report.check(
        "env.import_path_not_src",
        not any(
            Path(entry).name == "src" and Path(entry, "bt_api_ctp").is_dir()
            for entry in sys.path
            if entry
        ),
        f"cwd={Path.cwd()}",
    )

    # --- 1. distribution metadata -----------------------------------------------
    try:
        dist = md.distribution(dist_name)
    except md.PackageNotFoundError:
        report.check("dist.installed", False, f"{dist_name} is not installed")
        return _finish(report, env, args)
    report.check("dist.installed", True, f"version={dist.version}")
    if args.expect_version:
        report.check("dist.version", dist.version == args.expect_version, dist.version)
    dist_path = Path(str(dist.locate_file(""))).resolve()

    # --- 2. import location -------------------------------------------------------
    try:
        package = importlib.import_module(dist_name)
    except Exception as exc:  # noqa: BLE001
        report.check("import.package", False, f"{type(exc).__name__}: {exc}")
        return _finish(report, env, args)
    package_file = Path(package.__file__).resolve()
    report.check("import.package", True, str(package_file))
    report.check("import.outside_checkout", _outside_checkout(package_file), str(package_file))
    report.check("import.from_site_packages", _in_site_packages(package_file), str(package_file))
    report.check(
        "import.matches_distribution",
        package_file.is_relative_to(dist_path),
        f"package={package_file} dist={dist_path}",
    )

    # --- 3. public surface ----------------------------------------------------------
    public_all = contract["public_all"]
    exported = getattr(package, "__all__", [])
    missing = sorted(set(public_all) - set(exported))
    report.check("public.__all__", not missing, f"missing={missing}" if missing else "ok")
    unresolved = [name for name in public_all if not hasattr(package, name)]
    report.check("public.attributes", not unresolved, f"unresolved={unresolved}")

    # --- 4. resources -----------------------------------------------------------------
    for rel in contract["resources"]:
        try:
            resource = resources.files(dist_name) / PurePosixPath(rel)
            size = len(resource.read_bytes()) if resource.is_file() else 0
            report.check(f"resource.{rel}", size > 0, f"{size} bytes")
        except Exception as exc:  # noqa: BLE001
            report.check(f"resource.{rel}", False, f"{type(exc).__name__}: {exc}")

    # --- 5. entry points: exact set, then load each -------------------------------------
    expected = {
        (group, name): value
        for group, eps in contract["entry_points"].items()
        for name, value in eps.items()
    }
    installed: dict[tuple[str, str], str] = {}
    for group in contract["entry_points"]:
        for ep in md.entry_points(group=group):
            installed[(group, ep.name)] = ep.value
    missing_eps = sorted(set(expected) - set(installed))
    extra_eps = sorted(set(installed) - set(expected))
    report.check(
        "entrypoints.set",
        not missing_eps and not extra_eps,
        f"missing={missing_eps} extra={extra_eps}" if (missing_eps or extra_eps) else "ok",
    )
    changed = [
        (g, n, expected[(g, n)], installed[(g, n)])
        for (g, n) in set(expected) & set(installed)
        if expected[(g, n)] != installed[(g, n)]
    ]
    report.check("entrypoints.values", not changed, f"changed={changed}" if changed else "ok")
    for (group, name), value in sorted(expected.items()):
        module_name, _, attr = value.partition(":")
        try:
            module = importlib.import_module(module_name)
            if attr:
                getattr(module, attr)
            report.check(f"entrypoint.load[{group}/{name}]", True, value)
        except Exception as exc:  # noqa: BLE001
            report.check(
                f"entrypoint.load[{group}/{name}]",
                False,
                f"{value} -> {type(exc).__name__}: {exc}",
            )

    # --- 6. native extension ---------------------------------------------------------------
    from bt_api_ctp.ctp import _ctp_base  # noqa: PLC0415  (the installed package)

    native_loaded = bool(_ctp_base.is_ctp_native_loaded())
    native_error = _ctp_base.get_ctp_import_error()
    report.check(
        "native.loaded",
        native_loaded or args.allow_fallback_native,
        f"loaded={native_loaded} error={native_error!r}",
    )
    try:
        ext = importlib.import_module("bt_api_ctp.ctp._ctp")
        ext_file = Path(getattr(ext, "__file__", "") or "").resolve()
        report.check(
            "native.from_distribution",
            bool(ext_file.name) and ext_file.is_relative_to(dist_path),
            str(ext_file) if ext_file.name else "no __file__",
        )
    except Exception as exc:  # noqa: BLE001
        report.check(
            "native.from_distribution",
            args.allow_fallback_native,
            f"{type(exc).__name__}: {exc}",
        )

    # --- 7. offline smoke with the base install only ----------------------------------------
    # These two modules import nothing beyond bt_api_base at module level. The
    # tick schema lives behind the ``collector`` extra (pyarrow) and is only
    # checked when that extra is present, so a base install is not failed for it.
    try:
        from bt_api_ctp._direct_write_projection import project_ctp_execution_event
        from bt_api_ctp._query_validation import _validate_futures_filter_shape

        event = project_ctp_execution_event(
            "order",
            {"InstrumentID": "rb2510", "OrderRef": "1", "OrderStatus": "0"},
            sequence=1,
        )
        blocker = _validate_futures_filter_shape(
            "futures_session",
            {
                "environment": "p",
                "trading_day": None,
                "venues": None,
                "require_active_session": True,
            },
        )
        report.check(
            "smoke.pure_functions",
            event is not None and event.symbol == "rb2510" and blocker is None,
            f"symbol={getattr(event, 'symbol', None)} blocker={blocker}",
        )
    except Exception as exc:  # noqa: BLE001
        report.check("smoke.pure_functions", False, f"{type(exc).__name__}: {exc}")

    try:
        import pyarrow  # noqa: F401

        has_pyarrow = True
    except ImportError:
        has_pyarrow = False
    if has_pyarrow:
        try:
            from bt_api_ctp._tick_storage import TICK_ARROW_SCHEMA

            report.check(
                "smoke.tick_schema(collector extra)",
                len(TICK_ARROW_SCHEMA.names) == 47,
                f"{len(TICK_ARROW_SCHEMA.names)} columns",
            )
        except Exception as exc:  # noqa: BLE001
            report.check(
                "smoke.tick_schema(collector extra)", False, f"{type(exc).__name__}: {exc}"
            )
    else:
        report.check(
            "smoke.tick_schema(collector extra)",
            True,
            "skipped: pyarrow not installed (collector extra absent)",
        )

    return _finish(report, env, args)


def _finish(report: Report, env: dict, args) -> int:
    for entry in report.checks:
        status = "ok  " if entry["ok"] else "FAIL"
        print(f"[{status}] {entry['check']}  {entry['detail']}")
    print(f"\n{len(report.checks) - report.failed}/{len(report.checks)} checks passed")
    if args.json:
        args.json.write_text(
            json.dumps(
                {"environment": env, "failed": report.failed, "checks": report.checks},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
