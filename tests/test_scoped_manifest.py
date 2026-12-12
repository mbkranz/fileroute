import pytest

from fileroute.descriptor import load, resolve_selection
from fileroute.transfer import plan_pull, plan_push


def test_linked_manifest_and_selected_leaf_agree(tmp_path):
    root = tmp_path / "catalog.yaml"
    root.write_text("catalogs:\n  reports:\n    descriptor: reports.yaml\n")
    (tmp_path / "reports.yaml").write_text("""path: out
sources:
  input: {uri: 's3://input/reports/'}
targets:
  review: {uri: 'https://drive.google.com/drive/folders/abc'}
resources:
  report: {path: monthly/report.csv}
  hidden: {path: hidden.txt, sources: {}, targets: {}}
""")
    folder = tmp_path / "out/monthly"
    folder.mkdir(parents=True)
    (folder / "report.csv").touch()
    (folder / "debug.txt").touch()
    for planner in (plan_push, plan_pull):
        (entry,) = planner(root, root=tmp_path)
        assert planner(root, root=tmp_path, selector="reports.report") == (entry,)
        assert entry.route.relative == "monthly/report.csv"
    selected = resolve_selection(root, "reports.report")
    assert selected.sources["input"].owner == "reports"
    assert selected.targets["review"].relative == "monthly/report.csv"
    (folder / "report.csv").unlink()
    with pytest.raises(ValueError, match="missing"):
        plan_push(root, root=tmp_path)


def test_empty_map_cannot_be_used_to_escape_outer_scope(tmp_path):
    path = tmp_path / "catalog.yaml"
    path.write_text("""sources: {input: {uri: 's3://bucket/reports/'}}
catalogs:
  disabled:
    sources: {}
    resources:
      bad: {path: bad, sources: {input: {uri: 's3://bucket/reports-old/bad'}}}
""")
    with pytest.raises(ValueError, match="outside"):
        plan_pull(path, root=tmp_path, selector="bad")
    path.write_text(
        "path: out\ncatalogs:\n  routes:\n    targets: {out: {uri: 'https://drive.google.com/drive/folders/abc'}}"
    )
    assert load(path).catalogs["routes"].path is None
    with pytest.raises(ValueError, match="at least one"):
        plan_push(path, root=tmp_path)
