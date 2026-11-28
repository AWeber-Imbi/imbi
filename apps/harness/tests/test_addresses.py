import pathlib
import unittest

from imbi.harness import addresses

_ROOT = pathlib.Path(__file__).resolve().parents[3]
_COMMON = _ROOT / 'libraries/common/src/imbi/common/addresses.py'


class ParityTestCase(unittest.TestCase):
    def test_the_copy_matches_imbi_common(self) -> None:
        """The runner keeps a copy of the SSRF address rules of
        imbi-common. A change to one file must go to the other."""
        self.assertEqual(
            pathlib.Path(addresses.__file__).read_text(),
            _COMMON.read_text(),
        )
