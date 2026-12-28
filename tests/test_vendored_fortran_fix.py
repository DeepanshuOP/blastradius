"""The security fix copied into the vendored Graphify (GHSA-pcc4-rvhr-2pr8): a Fortran file can't pull in other files."""

import shutil

import pytest

pytest.importorskip("graphify")
from graphify.extractors.fortran import _cpp_preprocess, extract_fortran  # noqa: E402

SOURCE = """#define KIND 8
#include "{absolute}"
  #  include "../outside.txt"
#include <outside.txt>
module shapes
contains
subroutine area(r)
  real(KIND) :: r
end subroutine area
end module shapes
"""


@pytest.mark.parametrize("with_cpp", [True, False])
def test_no_include_reads_another_file(tmp_path, monkeypatch, with_cpp) -> None:
    if with_cpp and not shutil.which("cpp"):
        pytest.skip("no cpp on this computer")
    secret = tmp_path / "outside.txt"
    secret.write_text("integer :: secret_from_outside\n")
    (tmp_path / "project").mkdir()
    file = tmp_path / "project" / "shapes.F90"
    file.write_text(SOURCE.format(absolute=secret))
    if not with_cpp:
        monkeypatch.setattr(shutil, "which", lambda name: None)
    text = _cpp_preprocess(file).decode()
    assert "secret_from_outside" not in text and "outside.txt" not in text
    assert ("real(8)" if with_cpp else "real(KIND)") in text      # macros still work where cpp is installed
    labels = [n["label"] for n in extract_fortran(file)["nodes"]]
    assert "shapes" in labels and any("area" in label for label in labels)
