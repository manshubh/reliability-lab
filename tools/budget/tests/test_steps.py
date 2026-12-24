"""What `make up` leaves behind, whether it finished, died or had little to do."""

from pathlib import Path

from lab_budget.steps import parse, read

FRESH = """\
1766570000\tstart\tplatform/cluster/up.sh\tcreate the cluster
1766570041\tfact\tcluster\tcreated
1766570041\tend\tplatform/cluster/up.sh\tcreate the cluster\t41
1766570041\tstart\tplatform/cluster/up.sh\tstart the image caches
1766570043\tfact\timage_cache_bytes\t1028653056
1766570043\tfact\tdisk_free_bytes\t167033466880
1766570043\tend\tplatform/cluster/up.sh\tstart the image caches\t2
1766570044\tstart\tplatform/observability/up.sh\tinstall Loki
1766570080\tend\tplatform/observability/up.sh\tinstall Loki\t36
"""


def test_a_fresh_cluster() -> None:
    setup = parse(FRESH)
    assert setup["started"] == "2025-12-24T09:53:20+00:00"
    assert setup["finished"]
    assert setup["fresh_cluster"] is True
    # From the first line to the last: more than the steps, which don't cover
    # what happens between one script and the next.
    assert setup["seconds"] == 80
    assert setup["image_cache_bytes_before_pulls"] == 1028653056
    assert setup["disk_free_bytes_before_pulls"] == 167033466880
    assert setup["steps"] == [
        {"script": "platform/cluster/up.sh", "name": "create the cluster", "seconds": 41},
        {"script": "platform/cluster/up.sh", "name": "start the image caches", "seconds": 2},
        {"script": "platform/observability/up.sh", "name": "install Loki", "seconds": 36},
    ]


def test_a_run_that_died_names_the_step_it_died_in() -> None:
    first_line = FRESH.splitlines(keepends=True)[0]
    setup = parse(first_line)
    assert not setup["finished"]
    assert setup["steps"][-1]["name"] == "create the cluster"
    assert setup["steps"][-1]["seconds"] is None
    # It never got as far as knowing these.
    assert setup["fresh_cluster"] is None
    assert setup["image_cache_bytes_before_pulls"] is None


def test_a_run_that_found_a_cluster() -> None:
    assert parse(FRESH.replace("\tcreated\n", "\texisting\n"))["fresh_cluster"] is False


def test_no_record(tmp_path: Path) -> None:
    empty = tmp_path / "steps.tsv"
    assert read(empty) is None
    empty.touch()
    assert read(empty) is None
    empty.write_text(FRESH)
    assert read(empty) == parse(FRESH)
