import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

if sys.version_info >= (3, 11):
    from scripts import release


@unittest.skipUnless(
    sys.version_info >= (3, 11), "Release tooling requires Python 3.11+"
)
class ReleaseTests(unittest.TestCase):
    def test_bumping_package_version_does_not_require_a_guide_edit(self):
        with (
            TemporaryDirectory() as directory,
            patch.object(release, "ROOT", Path(directory)),
        ):
            (release.ROOT / "pyproject.toml").write_text(
                '[project]\nversion = "1.2.3"\n'
            )
            version, (wheel, source) = release.version_and_filenames()
        self.assertEqual(version, "1.2.3")
        self.assertEqual(wheel, "frevana_agent_app_runner-1.2.3-py3-none-any.whl")
        self.assertEqual(source, "frevana_agent_app_runner-1.2.3.tar.gz")

    def test_sync_guide_copies_the_local_guide_without_contacting_pypi(self):
        with (
            TemporaryDirectory() as directory,
            patch.object(release, "WEB_GUIDE", Path(directory) / "SKILL.md"),
            patch.object(release, "pypi_files", return_value={}) as lookup,
            patch.object(sys, "argv", ["release.py", "sync-guide"]),
        ):
            release.main()
            lookup.assert_not_called()
            self.assertEqual(release.WEB_GUIDE.read_bytes(), release.GUIDE.read_bytes())
