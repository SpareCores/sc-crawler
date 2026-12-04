import re
from pathlib import Path

from sc_crawler import __version__, __version_info__


def test_changelog_matches_version():
    heading = (Path(__file__).parents[1] / "CHANGELOG.md").read_text().split("\n")[0]
    major, minor, _ = __version_info__
    assert re.fullmatch(
        rf"## (v{re.escape(__version__)} \([A-Z][a-z]+ \d{{1,2}}, \d{{4}}\)"
        rf"|v{major}\.{minor}\.x \(DEVELOPMENT\))",
        heading,
    ), f"CHANGELOG.md starts with {heading!r}, not v{__version__} or v{major}.{minor}.x"
