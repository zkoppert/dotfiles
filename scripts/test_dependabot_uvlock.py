"""Behavior tests for projecting a uv lock onto one Linux package target."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import dependabot_uvlock as uvlock
import dependabot_wheels as wheels
from test_dependabot_wheels import PIP, LocalFeed, make_wheel

UV = shutil.which("uv", path=wheels.TOOL_PATH)
try:
    import packaging  # noqa: F401  pylint: disable=unused-import

    PACKAGING = True
except ImportError:
    PACKAGING = False

PROJECT = """[project]
name = "sample-app"
version = "1.0.0"
requires-python = ">=3.11"
dependencies = [
    "demo-lib==2.0",
    "compat==1.0; python_full_version < '3.12'",
    "compat==2.0; python_full_version >= '3.12'",
    "wincompat==1.0; sys_platform == 'win32'",
]

[dependency-groups]
dev = ["helper==1.0"]

[tool.pytest.ini_options]
testpaths = ["tests"]
"""

# The layout `uv lock` 0.10 wrote for PROJECT, with its local index replaced by
# PyPI and real file entries; hashes and sizes come from the wheels below.
LOCK = """version = 1
revision = 5
requires-python = ">=3.11"
resolution-markers = [
    "python_full_version >= '3.12'",
    "python_full_version < '3.12'",
]

[[package]]
name = "compat"
version = "1.0"
source = {{ registry = "https://pypi.org/simple" }}
resolution-markers = [
    "python_full_version < '3.12'",
]
sdist = {{ url = "https://files.pythonhosted.org/packages/aa/aa/compat-1.0.tar.gz", \
hash = "sha256:{zero}", size = 10, upload-time = "2026-01-01T00:00:00Z" }}
wheels = [
    {compat1},
]

[[package]]
name = "compat"
version = "2.0"
source = {{ registry = "https://pypi.org/simple" }}
resolution-markers = [
    "python_full_version >= '3.12'",
]
wheels = [
    {compat2},
]

[[package]]
name = "demo-lib"
version = "2.0"
source = {{ registry = "https://pypi.org/simple" }}
dependencies = [
    {{ name = "compat", version = "1.0", source = {{ registry = "https://pypi.org/simple" }}, \
marker = "python_full_version < '3.12'" }},
    {{ name = "compat", version = "2.0", source = {{ registry = "https://pypi.org/simple" }}, \
marker = "python_full_version >= '3.12'" }},
]
sdist = {{ url = "https://files.pythonhosted.org/packages/aa/dd/demo_lib-2.0.tar.gz", \
hash = "sha256:{zero}", size = 10, upload-time = "2026-01-01T00:00:00Z" }}
wheels = [
    {demo},
]

[[package]]
name = "helper"
version = "1.0"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [
    {helper},
]

[[package]]
name = "sample-app"
version = "1.0.0"
source = {{ virtual = "." }}
dependencies = [
    {{ name = "compat", version = "1.0", source = {{ registry = "https://pypi.org/simple" }}, \
marker = "python_full_version < '3.12'" }},
    {{ name = "compat", version = "2.0", source = {{ registry = "https://pypi.org/simple" }}, \
marker = "python_full_version >= '3.12'" }},
    {{ name = "demo-lib" }},
    {{ name = "wincompat", marker = "sys_platform == 'win32'" }},
]

[package.dev-dependencies]
dev = [
    {{ name = "helper" }},
]

[package.metadata]
requires-dist = [
    {{ name = "compat", marker = "python_full_version < '3.12'", specifier = "==1.0" }},
    {{ name = "compat", marker = "python_full_version >= '3.12'", specifier = "==2.0" }},
    {{ name = "demo-lib", specifier = "==2.0" }},
    {{ name = "wincompat", marker = "sys_platform == 'win32'", specifier = "==1.0" }},
]

[package.metadata.requires-dev]
dev = [{{ name = "helper", specifier = "==1.0" }}]

[[package]]
name = "wincompat"
version = "1.0"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [
    {wincompat},
]
"""


def native(name, version, modules, machine, python="cp313", requires=()):
    tag = f"{python}-{python}-manylinux_2_17_{machine}"
    return make_wheel(name, version, modules, tag=tag, purelib=False, requires=requires)


def pure(name, version, modules=None, requires=()):
    module = name.replace("-", "_") + "/__init__.py"
    return make_wheel(name, version, modules or {module: ""}, requires=requires)


def entry(wheel):
    filename, data = wheel
    return (
        f'{{ url = "{uvlock.FILES}ab/cd/{filename}", '
        f'hash = "sha256:{hashlib.sha256(data).hexdigest()}", size = {len(data)}, '
        'upload-time = "2026-01-01T00:00:00Z" }'
    )


DEMO = {"demo_lib/__init__.py": "def new():\n    return 2\n"}
WHEELS = {
    "compat1": [pure("compat", "1.0")],
    "compat2": [pure("compat", "2.0")],
    "demo": [
        native("demo-lib", "2.0", DEMO, "aarch64", requires=("compat",)),
        native("demo-lib", "2.0", DEMO, "x86_64", requires=("compat",)),
        native("demo-lib", "2.0", DEMO, "x86_64", "cp311", requires=("compat",)),
    ],
    "helper": [pure("helper", "1.0")],
    "wincompat": [pure("wincompat", "1.0")],
}


def lock_for(files=None):
    files = {**WHEELS, **(files or {})}
    rendered = {
        key: ",\n    ".join(entry(wheel) for wheel in items)
        for key, items in files.items()
    }
    return LOCK.format(zero="0" * 64, **rendered)


def setting(**change):
    value = {
        "format": uvlock.FORMAT,
        "lock": "uv.lock",
        "python": "3.13.18",
        "machine": "x86_64",
        "glibc": "2.41",
        "groups": ["dev"],
    }
    return uvlock.parse_setting({**value, **change})


def reader(project=PROJECT, lock=None):
    files = {"pyproject.toml": project, "uv.lock": lock or lock_for()}
    return files.__getitem__


class SettingTests(unittest.TestCase):
    def test_accepts_an_explicit_linux_target(self):
        self.assertEqual(["dev"], setting()["groups"])
        self.assertEqual("pyproject.toml", uvlock.project_path(setting()))
        self.assertEqual(
            "app/pyproject.toml", uvlock.project_path(setting(lock="app/uv.lock"))
        )

    def test_rejects_incomplete_or_unsupported_targets(self):
        for change in (
            {"python": "3.13"},
            {"machine": "armv7l"},
            {"machine": "aarch64", "glibc": "2.16"},
            {"glibc": "2"},
            {"groups": ["dev", "dev"]},
            {"groups": "dev"},
            {"lock": "../uv.lock"},
            {"lock": "requirements.txt"},
            {"extra": True},
        ):
            with self.subTest(change), self.assertRaises(ValueError):
                setting(**change)


class ContinuousIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("GITHUB_ACTIONS"), "only CI must have uv")
    def test_ci_has_uv(self):
        """Without uv the uv tests only skip, so CI would stay green (see #129)."""
        self.assertIsNotNone(UV, f"uv is not on {wheels.TOOL_PATH}")


@unittest.skipUnless(PACKAGING, "packaging is a runtime dependency")
class TargetTagTests(unittest.TestCase):
    def test_tags_match_the_pinned_validation_image(self):
        # Counts and order endpoints recorded from `sys_tags()` inside the pinned
        # image's linux/amd64 and linux/arm64 variants (CPython 3.13.18, glibc 2.41).
        for machine, count in (("x86_64", 1205), ("aarch64", 799)):
            tags = uvlock.target_tags(setting(machine=machine))
            with self.subTest(machine):
                self.assertEqual(count, len(tags))
                self.assertEqual(f"cp313-cp313-manylinux_2_41_{machine}", tags[0])
                self.assertEqual("py30-none-any", tags[-1])
        self.assertIn("cp313-cp313-manylinux1_x86_64", uvlock.target_tags(setting()))
        arm = uvlock.target_tags(setting(machine="aarch64"))
        self.assertNotIn("cp313-cp313-manylinux_2_16_aarch64", arm)
        self.assertIn("cp313-cp313-manylinux2014_aarch64", arm)


@unittest.skipUnless(PACKAGING and UV, "uv and packaging project the lock")
class ProjectionTests(unittest.TestCase):
    def selected(self, **change):
        plan = uvlock.load(reader(), setting(**change))
        return {item["name"]: item["file"] for item in plan["requirements"]}, plan

    def test_selects_one_wheel_per_package_for_the_exact_target(self):
        selected, plan = self.selected()

        self.assertEqual(
            {
                "compat": "compat-2.0-py3-none-any.whl",
                "demo-lib": "demo_lib-2.0-cp313-cp313-manylinux_2_17_x86_64.whl",
                "helper": "helper-1.0-py3-none-any.whl",
            },
            selected,
        )
        self.assertEqual(wheels.blob_sha(lock_for()), plan["lock_blob"])
        self.assertEqual(wheels.blob_sha(PROJECT), plan["project_blob"])
        self.assertTrue(plan["uv"].startswith("uv "))
        # The Windows-only entry stays in the marker record for the image check.
        self.assertIn(["wincompat", "1.0", "sys_platform == 'win32'"], plan["markers"])

    def test_markers_and_groups_change_the_selection(self):
        arm, _ = self.selected(machine="aarch64")
        self.assertTrue(arm["demo-lib"].endswith("_aarch64.whl"))
        old, _ = self.selected(python="3.11.9", glibc="2.17")
        self.assertEqual("compat-1.0-py3-none-any.whl", old["compat"])
        self.assertEqual(
            "demo_lib-2.0-cp311-cp311-manylinux_2_17_x86_64.whl", old["demo-lib"]
        )
        production, _ = self.selected(groups=[])
        self.assertNotIn("helper", production)

    def test_an_older_interpreter_without_a_matching_wheel_holds(self):
        files = {"demo": [native("demo-lib", "2.0", DEMO, "x86_64")]}
        with self.assertRaises(wheels.PackageHold) as raised:
            uvlock.load(reader(lock=lock_for(files)), setting(python="3.12.4"))
        self.assertEqual("packages_unsupported", raised.exception.code)

    def test_the_wrong_architecture_has_no_wheel(self):
        files = {"demo": [native("demo-lib", "2.0", DEMO, "x86_64")]}
        with self.assertRaises(wheels.PackageHold) as raised:
            uvlock.load(reader(lock=lock_for(files)), setting(machine="aarch64"))
        self.assertEqual("packages_unsupported", raised.exception.code)

    def test_a_stale_lock_is_refused_by_uv_without_resolving(self):
        project = PROJECT.replace('"demo-lib==2.0"', '"demo-lib==2.1"')
        with self.assertRaises(wheels.PackageHold) as raised:
            uvlock.load(reader(project=project), setting())
        self.assertEqual("packages_unsupported", raised.exception.code)

    def test_untrusted_sources_are_rejected_before_uv_runs(self):
        registry = '{ registry = "https://pypi.org/simple" }'
        for label, source in (
            ("git", '{ git = "https://example.invalid/demo.git?rev=1#abc" }'),
            ("url", '{ url = "https://example.invalid/demo-2.0.tar.gz" }'),
            ("path", '{ path = "vendor/demo_lib-2.0-py3-none-any.whl" }'),
            ("directory", '{ directory = "vendor/demo" }'),
            ("editable", '{ editable = "vendor/demo" }'),
            ("index", '{ registry = "https://example.invalid/simple" }'),
        ):
            lock = lock_for().replace(
                f'name = "helper"\nversion = "1.0"\nsource = {registry}',
                f'name = "helper"\nversion = "1.0"\nsource = {source}',
            )
            with self.subTest(label), self.assertRaises(wheels.PackageHold) as raised:
                uvlock.load(reader(lock=lock), setting())
            self.assertEqual("packages_rejected", raised.exception.code)

    def test_build_or_uv_configuration_is_unsupported(self):
        for label, project in (
            ("build", PROJECT + '\n[build-system]\nrequires = ["hatchling"]\n'),
            ("uv", PROJECT + "\n[tool.uv]\npackage = true\n"),
            ("index", PROJECT + '\n[[tool.uv.index]]\nurl = "https://x.invalid"\n'),
            ("dynamic", PROJECT.replace('version = "1.0.0"', 'dynamic = ["version"]')),
        ):
            with self.subTest(label), self.assertRaises(wheels.PackageHold) as raised:
                uvlock.load(reader(project=project), setting())
            self.assertEqual("packages_unsupported", raised.exception.code)
        with self.assertRaises(wheels.PackageHold):
            uvlock.load(reader(), setting(groups=["docs"]))

    def test_workspace_and_option_sections_are_unsupported(self):
        for extra in (
            '\n[manifest]\nmembers = ["sample-app", "other"]\n',
            '\n[options]\nexclude-newer = "2026-01-01T00:00:00Z"\n',
        ):
            lock = lock_for().replace("\n[[package]]", extra + "\n[[package]]", 1)
            with self.subTest(extra), self.assertRaises(wheels.PackageHold):
                uvlock.load(reader(lock=lock), setting())

    def test_the_export_is_the_contract_uv_prints(self):
        """uv's own pylock output, not a hand-made stand-in, feeds selection."""
        version, text = uvlock.export(PROJECT, lock_for(), ["dev"])

        self.assertIn('created-by = "uv"', text)
        # compat 1.0 and 2.0, demo-lib, helper, and the Windows-only package.
        self.assertEqual(5, text.count("[[packages]]"))
        self.assertIn(version, uvlock.load(reader(), setting())["uv"])


@unittest.skipUnless(PACKAGING, "packaging selects wheels")
class SelectionTests(unittest.TestCase):
    """Choose from uv's export shape when a lock passes its own checks."""

    def export(self, marker=None, wheel=None, **package):
        url = f"{uvlock.FILES}ab/cd/helper-1.0-py3-none-any.whl"
        wheel = wheel or {"url": url, "size": 10, "hashes": {"sha256": "a" * 64}}
        item = {
            "name": "helper",
            "version": "1.0",
            "index": uvlock.REGISTRY,
            "wheels": [wheel],
            **package,
        }
        if marker:
            item["marker"] = marker
        return [item]

    def choose(self, exported):
        parsed = [
            {**item, "name": item["name"], "marker": item.get("marker")}
            for item in exported
        ]
        return uvlock.select(setting(), parsed)

    def assertHold(self, code, exported):
        with self.assertRaises(wheels.PackageHold) as raised:
            self.choose(exported)
        self.assertEqual(code, raised.exception.code)

    def test_selected_wheels_need_a_sha256_and_a_size(self):
        url = f"{uvlock.FILES}ab/cd/helper-1.0-py3-none-any.whl"
        self.assertHold(
            "packages_rejected", self.export(wheel={"url": url, "size": 10})
        )
        self.assertHold(
            "packages_rejected",
            self.export(wheel={"url": url, "hashes": {"sha256": "a" * 64}}),
        )

    def test_wheels_hosted_elsewhere_or_renamed_are_rejected(self):
        for url in (
            "https://example.invalid/helper-1.0-py3-none-any.whl",
            f"{uvlock.FILES}ab/cd/other-1.0-py3-none-any.whl",
            f"{uvlock.FILES}ab/cd/helper-1.0-1-py3-none-any.whl",
        ):
            wheel = {"url": url, "size": 10, "hashes": {"sha256": "a" * 64}}
            with self.subTest(url):
                self.assertHold("packages_rejected", self.export(wheel=wheel))

    def test_the_most_specific_compatible_wheel_wins(self):
        def wheel(tag):
            url = f"{uvlock.FILES}ab/cd/helper-1.0-{tag}.whl"
            return {"url": url, "size": 10, "hashes": {"sha256": "a" * 64}}

        listed = [wheel("py3-none-any"), wheel("cp313-cp313-manylinux_2_17_x86_64")]
        for order in (listed, listed[::-1]):
            with self.subTest([item["url"][-30:] for item in order]):
                [chosen] = self.choose(self.export(wheels=order))
                self.assertEqual(
                    "helper-1.0-cp313-cp313-manylinux_2_17_x86_64.whl", chosen["file"]
                )

    def test_the_lock_only_accepts_pypi_registry_packages(self):
        lock = {
            "version": 1,
            "revision": 5,
            "package": [
                {"name": "sample-app", "version": "1.0.0", "source": {"virtual": "."}},
                {
                    "name": "helper",
                    "version": "1.0",
                    "source": {"registry": "https://example.invalid/simple"},
                },
            ],
        }
        with self.assertRaises(wheels.PackageHold) as raised:
            uvlock.check_lock(lock, "sample-app")
        self.assertEqual("packages_rejected", raised.exception.code)
        lock["package"][1]["source"] = {"registry": uvlock.REGISTRY}
        self.assertEqual({("helper", "1.0"): 1}, uvlock.check_lock(lock, "sample-app"))

    def test_sdist_only_packages_are_unsupported(self):
        self.assertHold("packages_unsupported", self.export(wheels=[]))

    def test_overlapping_entries_are_rejected(self):
        self.assertHold("packages_rejected", self.export() + self.export())

    def test_markers_that_depend_on_the_kernel_are_refused(self):
        with self.assertRaises(wheels.PackageHold) as raised:
            uvlock.entries(
                'lock-version = "1.0"\n'
                '[[packages]]\nname = "helper"\nversion = "1.0"\n'
                "marker = \"platform_release >= '6'\"\n"
                f'index = "{uvlock.REGISTRY}"\n',
                {("helper", "1.0"): 1},
            )
        self.assertEqual("packages_unsupported", raised.exception.code)

    def test_the_selected_wheel_carries_its_own_download_target(self):
        [chosen] = self.choose(self.export())
        self.assertEqual(
            (
                *("--implementation", "cp", "--python-version", "3.13"),
                *("--abi", "none", "--platform", "any"),
            ),
            chosen["target"],
        )


@unittest.skipUnless(PACKAGING and UV and PIP, "uv, pip, and packaging are needed")
class BundleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        files = [wheel for items in WHEELS.values() for wheel in items]
        self.feed = LocalFeed(self.root / "feed", files)

    def build(self, **change):
        target = setting(**change)
        plan = uvlock.load(reader(), target)
        return uvlock.build(target, plan, self.feed.downloader())

    def test_downloads_exactly_the_selected_native_wheels(self):
        bundle = self.build()

        files = sorted(name for name, _ in bundle["files"])
        self.assertEqual(
            [
                "requirements.txt",
                "verify.py",
                "wheels/compat-2.0-py3-none-any.whl",
                "wheels/demo_lib-2.0-cp313-cp313-manylinux_2_17_x86_64.whl",
                "wheels/helper-1.0-py3-none-any.whl",
            ],
            files,
        )
        manifest = bundle["manifest"]
        for key, value in (
            ("format", uvlock.FORMAT),
            ("project_blob", wheels.blob_sha(PROJECT)),
            ("lock_blob", wheels.blob_sha(lock_for())),
            ("groups", ["dev"]),
            ("machine", "x86_64"),
            ("python", "3.13.18"),
        ):
            self.assertEqual(value, manifest[key], key)
        self.assertEqual(bundle["digest"], self.build()["digest"])
        self.assertNotEqual(bundle["digest"], self.build(groups=[])["digest"])

    def test_download_gets_the_variant_selection_chose(self):
        """pip also accepts older glibc variants, so both must agree on one file."""
        old, new = (
            make_wheel(
                "demo-lib",
                "2.0",
                DEMO,
                tag=f"cp313-cp313-manylinux_2_{glibc}_x86_64",
                purelib=False,
                requires=("compat",),
            )
            for glibc in (17, 28)
        )
        feed = LocalFeed(
            self.root / "variants",
            [old, new, *(w for k, v in WHEELS.items() if k != "demo" for w in v)],
        )
        for glibc, wanted in (("2.41", new), ("2.27", old)):
            target = setting(glibc=glibc)
            plan = uvlock.load(reader(lock=lock_for({"demo": [old, new]})), target)
            bundle = uvlock.build(target, plan, feed.downloader())
            with self.subTest(glibc):
                self.assertEqual(
                    wanted[1], dict(bundle["files"])["wheels/" + wanted[0]]
                )

    def test_a_tampered_feed_file_is_rejected(self):
        demo = WHEELS["demo"][1]
        (self.feed.root / "files" / demo[0]).write_bytes(demo[1] + b"\0")

        with self.assertRaises(wheels.PackageHold) as raised:
            self.build()
        self.assertEqual("packages_rejected", raised.exception.code)

    def test_a_missing_feed_file_leaves_the_bundle_incomplete(self):
        (self.feed.root / "files" / WHEELS["helper"][0][0]).unlink()

        with self.assertRaises(wheels.PackageHold) as raised:
            self.build()
        self.assertEqual("packages_unavailable", raised.exception.code)

    def test_wheel_metadata_must_carry_the_file_name_tags(self):
        filename, data = native("demo-lib", "2.0", DEMO, "x86_64")
        requirement = {
            "name": "demo-lib",
            "version": "2.0",
            "hashes": [hashlib.sha256(data).hexdigest()],
            "file": filename,
            "size": len(data),
            "tags": ["cp313-cp313-manylinux_2_17_x86_64"],
        }
        wheels.inspect_wheel(filename, data, requirement)
        _, mislabeled = make_wheel(
            "demo-lib", "2.0", DEMO, tag="py3-none-any", purelib=False
        )
        changed = {**requirement, "hashes": [hashlib.sha256(mislabeled).hexdigest()]}
        changed["size"] = len(mislabeled)
        with self.assertRaises(wheels.PackageHold):
            wheels.inspect_wheel(filename, mislabeled, changed)

    def test_the_image_check_refuses_a_different_target(self):
        """Run on this host, which is not the configured Linux target."""
        bundle = self.build()
        verify = dict(bundle["files"])["verify.py"]
        script = self.root / "verify.py"
        script.write_bytes(verify)
        result = subprocess.run(
            # verify.py uses pip's vendored packaging, as in the image.
            [shutil.which("python3", path=wheels.TOOL_PATH), "-I", str(script)],
            capture_output=True,
            text=True,
            env={"PYTHONPATH": str(self.root / "missing")},
            check=False,
        )
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual(
            "the image is not the configured package target", result.stderr.strip()
        )


if __name__ == "__main__":
    unittest.main()
