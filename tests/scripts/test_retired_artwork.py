"""Keep retired Enphase artwork out of the integration and documentation."""

from hashlib import file_digest, sha256
from pathlib import Path

import pytest

# SHA-256 of the v5.8.8 icons (both themes shared each size), wordmarks and
# README banners, followed by the old GitHub social preview. Keep only hashes
# so this check works in a source archive without redistributing the images.
RETIRED_ARTWORK = {
    "43226a44b2520d3fdc5c2eda3a2fb3374fe6477089c076e1d76a0f811b71d6e1",
    "abbab910369b656976f78b6a672c30dca1af8e721c9ce9675af061b55a71eba2",
    "c8adfda09a2c919438fa96cc40c57ff568b79f1bb558f57280ced361050a9e76",
    "b2893397abba1d48e9a01e8399aa4b4789767030865ec410014870557f280738",
    "dac69b900ab16886637875411761a38dad60b238d4bca3453cc84e5da9a2e138",
    "85173cfde26a9a9946f8b6441d6cf6d4b5ceb39891a07cb80ec278a1a08d6249",
    "8a407e239693f14d4941df14d6ffff4e343dc2fd5cf9e86daecee1b67b3d4428",
    "9a040e7215fa3ff1a3f4f30b41489b6a5e88d4be9edcd760f71f9152937ce276",
    "6eb6366f9da099483406b31fcd505d41ca96207cbbdcd8c1c1bb09bf2db35983",
}


def _check_artwork(root: Path, retired: set[str]) -> None:
    for directory in ("custom_components/enphase_ev", "docs/images"):
        for path in (root / directory).rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as asset:
                digest = file_digest(asset, "sha256").hexdigest()
            assert digest not in retired, (
                f"Replace retired Enphase artwork in {path.relative_to(root)} "
                "with independent project artwork."
            )


def test_no_retired_artwork() -> None:
    """Reject exact copies even when the filename or extension changes."""
    _check_artwork(Path(__file__).resolve().parents[2], RETIRED_ARTWORK)


@pytest.mark.parametrize(
    "directory", ["custom_components/enphase_ev/brand", "docs/images"]
)
def test_reject_renamed_artwork(tmp_path, directory):
    path = tmp_path / directory / "renamed.jpg"
    path.parent.mkdir(parents=True)
    content = b"retired image"
    path.write_bytes(content)
    with pytest.raises(AssertionError, match="Replace retired Enphase artwork"):
        _check_artwork(tmp_path, {sha256(content).hexdigest()})
